"""Calling Google's APIs (Gmail, Calendar, Tasks) for one owner, safely.

Every Google provider goes through `GoogleClient.execute`, which:
- loads the owner's connection from the database on every call, so a Disconnect in
  the dashboard stops all access at once, even in another process;
- decrypts the refresh token only in memory (integrations/crypto.py);
- runs Google's blocking client library in a worker thread, so the bot and the MCP
  servers keep answering while Google works;
- retries passing failures (busy, rate-limited, network) with growing waits, using
  the client library's own backoff;
- turns every failure into a plain sentence (ProviderError), or NotFoundError for
  something that doesn't exist. When Google says the sign-in is no longer valid
  (the 7-day limit in Testing, or access removed in the Google account), the
  connection is marked "expired" and the owner is asked to reconnect.

Scopes (checked in Google's documentation on 19 Dec 2026): Milestone 6 asks only for
read-only access. Writing (labels, drafts, sending, events, tasks) comes in Milestone 7.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import google_auth_httplib2
import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from core.settings import get_settings
from db.models import AuditLog, Connection
from integrations.crypto import TokenKeyError, decrypt
from integrations.errors import NotFoundError, ProviderError

logger = logging.getLogger("chiefly.google")

TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105  # an address, not a secret

GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_READ = "https://www.googleapis.com/auth/calendar.events.readonly"
TASKS_READ = "https://www.googleapis.com/auth/tasks.readonly"
READ_SCOPES = (GMAIL_READ, CALENDAR_READ, TASKS_READ)

# How each permission is described to the owner on the dashboard.
SCOPE_NAMES = {
    GMAIL_READ: "Read Gmail",
    CALENDAR_READ: "Read Calendar events",
    TASKS_READ: "Read Google Tasks",
}


def not_connected() -> str:
    return (
        "Google isn't connected yet. Tell the owner to connect it on the dashboard "
        f"({get_settings().public_url})."
    )


def reconnect() -> str:
    return (
        "The Google connection has expired or was removed. Tell the owner to reconnect "
        f"Google on the dashboard ({get_settings().public_url}); nothing is lost."
    )


def read_only(what: str) -> ProviderError:
    """The error for a change Chiefly isn't allowed to make yet (read-only scopes)."""
    return ProviderError(
        f"Chiefly can only read the owner's Google account for now, so it can't {what}. "
        "Tell the owner: making changes in Google is switched on in a later milestone."
    )


def _reason(error: HttpError) -> str:
    """Google's short reason for an error, e.g. 'insufficientPermissions'."""
    details = error.error_details if isinstance(error.error_details, list) else []
    reasons = [str(detail.get("reason", "")) for detail in details if isinstance(detail, dict)]
    return " ".join(reasons) + " " + str(error.reason or "")


def translate(error: HttpError, api: str) -> Exception:
    """A Google HTTP error as NotFoundError or a ProviderError sentence (never its content)."""
    status = int(error.resp.status)
    reason = _reason(error)
    if status in (404, 410):
        return NotFoundError("Google has no such item.")
    if status == 401:
        return ProviderError(reconnect())
    if status == 403 and ("accessNotConfigured" in reason or "SERVICE_DISABLED" in reason):
        return ProviderError(
            f"The {api} API is not switched on in the owner's Google Cloud project. Tell the "
            "owner to enable it there (see the README), then try again."
        )
    if status == 403 and ("insufficientPermissions" in reason or "SCOPE_INSUFFICIENT" in reason):
        return ProviderError(
            f"Chiefly lacks the Google permission needed for this ({api}). Tell the owner to "
            "reconnect Google on the dashboard and tick every box."
        )
    if status == 429 or status >= 500 or "rateLimitExceeded" in reason:
        return ProviderError("Google is busy right now. Try again in a minute.")
    return ProviderError(f"Google refused the request (error {status}).")


@dataclass
class _Cached:
    stamp: tuple[int, datetime]  # the connection row's id and connected_at
    credentials: Credentials


class GoogleClient:
    """Runs Google API requests for an owner. One per process is enough.

    `http_factory` is for tests: it replaces the network (and the owner's
    credentials) with a stand-in that answers like Google.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        http_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._sessions = sessions
        self._http_factory = http_factory
        # Access tokens last about an hour; keep the credentials so they are reused.
        self._cache: dict[int, _Cached] = {}

    async def _connection(self, owner_id: int) -> Connection:
        async with self._sessions() as session:
            connection = await session.scalar(
                select(Connection).where(
                    Connection.owner_id == owner_id, Connection.provider == "google"
                )
            )
        if connection is None:
            raise ProviderError(not_connected())
        if connection.status != "active":
            raise ProviderError(reconnect())
        return connection

    async def credentials(self, owner_id: int, needed: str) -> Credentials:
        """The owner's Google credentials, checked to include the `needed` scope."""
        connection = await self._connection(owner_id)
        if needed not in connection.scopes:
            raise ProviderError(
                "The Google connection is missing a permission Chiefly needs. Tell the owner to "
                "reconnect Google on the dashboard and tick every box."
            )
        stamp = (connection.id, connection.connected_at)
        cached = self._cache.get(owner_id)
        if cached is not None and cached.stamp == stamp:
            return cached.credentials
        settings = get_settings()
        if settings.google_client_id is None or settings.google_client_secret is None:
            raise ProviderError(
                "GOOGLE_CLIENT_ID or GOOGLE_CLIENT_SECRET is missing in .env. Tell the owner."
            )
        try:
            refresh_token = decrypt(connection.encrypted_refresh_token)
        except TokenKeyError as error:
            raise ProviderError(str(error)) from None
        credentials = Credentials(  # type: ignore[no-untyped-call]  # google-auth has no types here
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret.get_secret_value(),
            scopes=list(connection.scopes),
        )
        self._cache[owner_id] = _Cached(stamp, credentials)
        return credentials

    async def _mark_expired(self, owner_id: int) -> None:
        """Google no longer accepts the sign-in: record it, and ask for a reconnect."""
        self._cache.pop(owner_id, None)
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                update(Connection)
                .where(
                    Connection.owner_id == owner_id,
                    Connection.provider == "google",
                    Connection.status == "active",
                )
                .values(status="expired")
                .returning(Connection.id)
            )
            if result.first() is not None:
                session.add(
                    AuditLog(
                        owner_id=owner_id,
                        actor="system",
                        action="google_connection_expired",
                        target="connection:google",
                        details={},
                        created_at=clock.now(),
                    )
                )
        logger.warning("Owner %d: Google refused the sign-in; marked expired.", owner_id)

    async def execute(
        self,
        owner_id: int,
        api: str,
        version: str,
        scope: str,
        make_request: Callable[[Any], Any],
    ) -> Any:
        """Build the `api` client and run `make_request(service).execute()` in a thread.

        Example: execute(owner, "gmail", "v1", GMAIL_READ,
                         lambda s: s.users().labels().list(userId="me"))
        """
        settings = get_settings()
        if self._http_factory is not None:
            http = self._http_factory()
        else:
            credentials = await self.credentials(owner_id, scope)
            http = google_auth_httplib2.AuthorizedHttp(
                credentials, http=httplib2.Http(timeout=int(settings.google_timeout_seconds))
            )

        def work() -> Any:
            # A fresh client per call: Google's HTTP objects are not safe to share
            # between threads. static_discovery uses the API description shipped with
            # the library, so building one needs no network request.
            service = build(api, version, http=http, cache_discovery=False, static_discovery=True)
            return make_request(service).execute(num_retries=settings.google_retries)

        try:
            return await asyncio.to_thread(work)
        except RefreshError:
            await self._mark_expired(owner_id)
            raise ProviderError(reconnect()) from None
        except HttpError as error:
            raise translate(error, api) from None
        except (TransportError, httplib2.HttpLib2Error, OSError):
            raise ProviderError(
                "Google could not be reached (network problem). Try again in a minute."
            ) from None

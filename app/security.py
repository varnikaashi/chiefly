"""Dashboard login and the small pieces of cryptography the dashboard needs.

Login (the one-time-code login from ShopAssist):
- The owner types their email address; a 6-digit code valid for 10 minutes is made.
  In development it is printed in the dashboard's log (delivering it properly is
  proposed at Milestone 12). An unknown address gets the same answer, but no code,
  so the page never reveals who the owner is.
- At most 3 codes per address per 15 minutes, and 5 wrong guesses per code.
- Codes are stored only as a keyed hash (HMAC with SESSION_SECRET): even with a copy
  of the database, a 6-digit code can't be worked out without the key.

Sessions: the browser keeps a long random token in a cookie that scripts can't read
(HttpOnly). The database stores only its SHA-256 hash, so a database copy can't be
used to log in.

Form tokens (CSRF): every button that changes something sends a hidden token tied
to the session, so another website can't press the dashboard's buttons for you.
"""

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from core.settings import get_settings
from db.models import AuditLog, LoginCode, Owner, Session


class SetupError(RuntimeError):
    """SESSION_SECRET is missing. The message says how to fix it."""


def _key() -> bytes:
    secret = get_settings().session_secret
    if secret is None:
        raise SetupError(
            "SESSION_SECRET is not set in .env. Run: uv run python -m core.make_secrets"
        )
    return secret.get_secret_value().encode()


def _mac(purpose: str, value: str) -> str:
    """A keyed fingerprint of `value` for one purpose (codes, form tokens, cookies)."""
    return hmac.new(_key(), f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()


def mask_email(address: str) -> str:
    """'kavya.menon@example.com' -> 'k***@example.com' (for logs)."""
    name, _, domain = address.partition("@")
    return f"{name[:1]}***@{domain}" if domain else "***"


# --- Login codes ---------------------------------------------------------------------


def code_hash(email: str, code: str) -> str:
    return _mac("login-code", f"{email.lower()}:{code}")


async def request_code(session: AsyncSession, email: str) -> str | None:
    """Make a login code for the owner's address; None for an unknown address or too many."""
    settings = get_settings()
    email = email.strip().lower()
    owner = await session.scalar(select(Owner).where(Owner.email == email))
    if owner is None:
        return None
    now = clock.real_now()
    recent = await session.scalar(
        select(func.count())
        .select_from(LoginCode)
        .where(LoginCode.email == email, LoginCode.created_at > now - timedelta(minutes=15))
    )
    if (recent or 0) >= settings.login_codes_per_15_minutes:
        return None
    code = f"{secrets.randbelow(1_000_000):06d}"
    session.add(
        LoginCode(
            email=email,
            code_hash=code_hash(email, code),
            created_at=now,
            expires_at=now + timedelta(minutes=settings.login_code_minutes),
        )
    )
    return code


class CodeCheck(Enum):
    OK = "ok"
    WRONG = "wrong"  # try again
    USED_UP = "used_up"  # no valid code: expired, used, or too many wrong tries


@dataclass(frozen=True)
class CodeResult:
    check: CodeCheck
    owner: Owner | None = None


async def check_code(session: AsyncSession, email: str, code: str) -> CodeResult:
    """Check a typed code against the newest valid code for this address."""
    settings = get_settings()
    email = email.strip().lower()
    now = clock.real_now()
    row = await session.scalar(
        select(LoginCode)
        .where(LoginCode.email == email, LoginCode.used_at.is_(None), LoginCode.expires_at > now)
        .order_by(LoginCode.created_at.desc())
        .limit(1)
        .with_for_update()  # two guesses at once are counted one after the other
    )
    if row is None or row.attempts >= settings.login_code_attempts:
        return CodeResult(CodeCheck.USED_UP)
    if not hmac.compare_digest(row.code_hash, code_hash(email, code.strip())):
        row.attempts += 1
        return CodeResult(CodeCheck.WRONG)
    row.used_at = now
    owner = await session.scalar(select(Owner).where(Owner.email == email))
    if owner is None:
        return CodeResult(CodeCheck.USED_UP)
    return CodeResult(CodeCheck.OK, owner)


# --- Sessions --------------------------------------------------------------------------


def _session_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def new_session(session: AsyncSession, owner_id: int) -> str:
    """Start a dashboard session; returns the token for the cookie (stored only hashed)."""
    token = secrets.token_urlsafe(32)
    now = clock.real_now()
    session.add(
        Session(
            id=_session_id(token),
            owner_id=owner_id,
            created_at=now,
            last_seen_at=now,
            expires_at=now + timedelta(hours=get_settings().session_hours),
        )
    )
    session.add(
        AuditLog(
            owner_id=owner_id,
            actor="owner",
            action="dashboard_login",
            target=f"owner:{owner_id}",
            details={},
            created_at=clock.now(),
        )
    )
    return token


async def session_owner(session: AsyncSession, token: str | None) -> Owner | None:
    """The logged-in owner for a cookie token, or None (missing, unknown or expired)."""
    if not token:
        return None
    now = clock.real_now()
    row = await session.get(Session, _session_id(token))
    if row is None or row.expires_at <= now:
        return None
    await session.execute(update(Session).where(Session.id == row.id).values(last_seen_at=now))
    return await session.get(Owner, row.owner_id)


async def end_session(session: AsyncSession, token: str | None) -> None:
    if token:
        await session.execute(delete(Session).where(Session.id == _session_id(token)))


def form_token(session_token: str) -> str:
    """The hidden form value that proves a button press came from the dashboard."""
    return _mac("form", session_token)[:40]


def form_token_ok(session_token: str | None, sent: str | None) -> bool:
    if not session_token or not sent:
        return False
    return hmac.compare_digest(form_token(session_token), sent)


# --- Signed cookie values (the Google sign-in state) ------------------------------------


def sign(data: dict[str, Any], max_age_seconds: int) -> str:
    """Data that can be read back only unchanged and before it expires."""
    payload = {"data": data, "until": int(clock.real_now().timestamp()) + max_age_seconds}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    return f"{body}.{_mac('cookie', body)}"


def unsign(value: str | None) -> dict[str, Any] | None:
    if not value or "." not in value:
        return None
    body, mac = value.rsplit(".", 1)
    if not hmac.compare_digest(mac, _mac("cookie", body)):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(body.encode()))
    except ValueError:
        return None
    if int(payload.get("until", 0)) < clock.real_now().timestamp():
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None

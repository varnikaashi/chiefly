"""The Chiefly dashboard (FastAPI): login, Connections, Link Telegram, Connect Google.

    uv run python -m app.main          (then open http://localhost:8000)

Milestone 6 builds the login and the Connections page:
- Google: Connect (Google's own sign-in page, read-only permissions), the account,
  the date the connection stops working (7 days in Google's Testing status), and
  Disconnect (revoked with Google and deleted here).
- Telegram: whether a chat is linked, and a "Link Telegram" button that makes the
  same one-time link as `uv run python -m bot.link`.
- LinkedIn: decided at Milestone 11.
The other pages (approvals, audit log, memories, contacts, settings, job health)
come in later milestones.

The dashboard listens only on this computer (127.0.0.1) until Milestone 12 puts it
behind HTTPS. Every page except login and /health needs a logged-in session.
"""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram import Bot

from app import security
from app.security import CodeCheck, SetupError
from bot.access import LINK_VALID_MINUTES, new_link_token
from core import clock
from core.settings import get_settings
from db.models import Connection, Owner
from db.session import get_engine, get_sessionmaker, run
from integrations import google_oauth
from integrations.google_client import SCOPE_NAMES
from integrations.google_oauth import OAuthError

logger = logging.getLogger("chiefly.app")

SESSION_COOKIE = "chiefly_session"
OAUTH_COOKIE = "chiefly_google_signin"
OAUTH_COOKIE_SECONDS = 600  # the owner has 10 minutes on Google's page

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Short notes shown at the top of the Connections page, by key (never free text from a URL).
NOTES = {
    "connected": "Google is connected. Chiefly can now read your Gmail, Calendar and Tasks.",
    "disconnected": "Google is disconnected: the access was revoked with Google and deleted here.",
    "disconnected_offline": (
        "Google is disconnected here, but Google couldn't be reached to revoke it. To be sure, "
        "remove Chiefly at myaccount.google.com/permissions."
    ),
    "not_connected": "There was no Google connection to remove.",
    "cancelled": "Connecting Google was cancelled. Nothing changed.",
    "signin_expired": "That Google sign-in took too long or didn't match. Please try again.",
}


def indian_date(moment: datetime) -> str:
    local = moment.astimezone(clock.IST)
    return f"{local.day} {local:%b %Y}"


_BOT_USERNAME: dict[str, str] = {}  # filled once per process


async def bot_username() -> str | None:
    """The bot's @name, asked from Telegram once (None if no bot token is set)."""
    cache = _BOT_USERNAME
    if "name" not in cache:
        token = get_settings().telegram_bot_token
        if token is None:
            return None
        async with Bot(token.get_secret_value()) as bot:
            username = (await bot.get_me()).username
        if username is None:
            return None
        cache["name"] = username
    return cache["name"]


def create_app(sessions: async_sessionmaker[AsyncSession] | None = None) -> FastAPI:
    """The dashboard. Tests pass their own database sessions."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        if sessions is None:
            await get_engine().dispose()

    app = FastAPI(title="Chiefly dashboard", docs_url=None, redoc_url=None, lifespan=lifespan)
    db = sessions or get_sessionmaker()
    settings = get_settings()
    public = urlsplit(settings.public_url)
    secure_cookies = public.scheme == "https"

    @app.middleware("http")
    async def one_address(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Always use PUBLIC_URL's address: Google's callback and the cookies depend on it
        (a cookie set on 127.0.0.1 is not sent to localhost)."""
        if request.url.path != "/health" and request.url.netloc != public.netloc:
            target = f"{public.scheme}://{public.netloc}{request.url.path}"
            if request.url.query:
                target += f"?{request.url.query}"
            return RedirectResponse(target, status_code=307)
        return await call_next(request)

    async def current(request: Request, session: AsyncSession) -> Owner | None:
        return await security.session_owner(session, request.cookies.get(SESSION_COOKIE))

    def page(request: Request, name: str, **context: Any) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, context)

    def to_login() -> RedirectResponse:
        return RedirectResponse("/login", status_code=303)

    def setup_problem(request: Request, error: Exception) -> HTMLResponse:
        return page(request, "problem.html", message=str(error))

    # --- Health -------------------------------------------------------------------

    @app.get("/health")
    async def health() -> JSONResponse:
        try:
            async with db() as session:
                await session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)
        return JSONResponse({"status": "ok", "service": "dashboard"})

    # --- Login ----------------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> HTMLResponse:
        return page(request, "login.html")

    @app.post("/login", response_model=None)
    async def login_request(
        request: Request, email: Annotated[str, Form(max_length=254)]
    ) -> Response:
        try:
            async with db() as session, session.begin():
                code = await security.request_code(session, email)
        except SetupError as error:
            return setup_problem(request, error)
        if code is not None:
            # Development only (decided 10 Dec 2026): the code goes to this window's log.
            logger.warning(
                "Login code for %s: %s (valid %d minutes).",
                security.mask_email(email.strip().lower()),
                code,
                settings.login_code_minutes,
            )
        return RedirectResponse(
            "/login/code?" + urlencode({"email": email.strip().lower()}), status_code=303
        )

    @app.get("/login/code", response_class=HTMLResponse)
    async def code_page(request: Request, email: str = "") -> HTMLResponse:
        return page(request, "code.html", email=email)

    @app.post("/login/code", response_model=None)
    async def code_check(
        request: Request,
        email: Annotated[str, Form(max_length=254)],
        code: Annotated[str, Form(max_length=20)],
    ) -> Response:
        try:
            async with db() as session, session.begin():
                result = await security.check_code(session, email, code)
                token = None
                if result.check is CodeCheck.OK and result.owner is not None:
                    token = await security.new_session(session, result.owner.id)
        except SetupError as error:
            return setup_problem(request, error)
        if token is None:
            message = (
                "That code is not right. Try again."
                if result.check is CodeCheck.WRONG
                else "No valid code: it expired, was used, or had too many wrong tries. "
                "Ask for a new one."
            )
            return page(request, "code.html", email=email, error=message)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=settings.session_hours * 3600,
            httponly=True,
            secure=secure_cookies,
            samesite="lax",
        )
        return response

    @app.post("/logout")
    async def logout(request: Request, form: Annotated[str, Form()] = "") -> RedirectResponse:
        token = request.cookies.get(SESSION_COOKIE)
        if security.form_token_ok(token, form):
            async with db() as session, session.begin():
                await security.end_session(session, token)
        response = to_login()
        response.delete_cookie(SESSION_COOKIE)
        return response

    # --- Connections ------------------------------------------------------------------

    async def connections_page(
        request: Request, owner: Owner, session: AsyncSession, **extra: Any
    ) -> HTMLResponse:
        google = await session.scalar(
            select(Connection).where(
                Connection.owner_id == owner.id, Connection.provider == "google"
            )
        )
        google_info = None
        if google is not None:
            now = clock.real_now()
            expired = google.status != "active" or (
                google.expires_at is not None and google.expires_at <= now
            )
            days_left = (
                (google.expires_at - now).days if google.expires_at and not expired else None
            )
            google_info = {
                "account": google.account_email or "your Google account",
                "permissions": [SCOPE_NAMES.get(scope, scope) for scope in google.scopes],
                "connected_on": indian_date(google.connected_at),
                "expires_on": indian_date(google.expires_at) if google.expires_at else None,
                "days_left": days_left,
                "expired": expired,
            }
        token = request.cookies.get(SESSION_COOKIE) or ""
        return page(
            request,
            "connections.html",
            owner=owner,
            form=security.form_token(token),
            mode=settings.provider_mode,
            google=google_info,
            telegram_linked=owner.telegram_chat_id is not None,
            note=NOTES.get(request.query_params.get("note", "")),
            **extra,
        )

    @app.get("/", response_model=None)
    async def home(request: Request) -> Response:
        try:
            async with db() as session, session.begin():
                owner = await current(request, session)
                if owner is None:
                    return to_login()
                return await connections_page(request, owner, session)
        except SetupError as error:
            return setup_problem(request, error)

    @app.post("/telegram/link", response_model=None)
    async def link_telegram(request: Request, form: Annotated[str, Form()] = "") -> Response:
        async with db() as session, session.begin():
            owner = await current(request, session)
            if owner is None or not security.form_token_ok(
                request.cookies.get(SESSION_COOKIE), form
            ):
                return to_login()
            try:
                username = await bot_username()
            except Exception:
                username = None
            if username is None:
                return await connections_page(
                    request,
                    owner,
                    session,
                    link_error="Telegram couldn't be reached, or TELEGRAM_BOT_TOKEN is not set.",
                )
            link_token = await new_link_token(session, owner.id)
            return await connections_page(
                request,
                owner,
                session,
                telegram_link=f"https://t.me/{username}?start={link_token}",
                link_minutes=LINK_VALID_MINUTES,
            )

    # --- Google -----------------------------------------------------------------------

    @app.get("/google/connect", response_model=None)
    async def google_connect(request: Request) -> Response:
        async with db() as session, session.begin():
            owner = await current(request, session)
        if owner is None:
            return to_login()
        try:
            started = google_oauth.start()
        except (OAuthError, SetupError) as error:
            return setup_problem(request, error)
        response = RedirectResponse(started.url, status_code=303)
        response.set_cookie(
            OAUTH_COOKIE,
            security.sign(
                {"state": started.state, "verifier": started.code_verifier, "owner": owner.id},
                OAUTH_COOKIE_SECONDS,
            ),
            max_age=OAUTH_COOKIE_SECONDS,
            httponly=True,
            secure=secure_cookies,
            samesite="lax",  # sent when Google brings the owner back (a top-level GET)
        )
        return response

    @app.get("/google/callback", response_model=None)
    async def google_callback(
        request: Request, state: str = "", code: str = "", error: str = ""
    ) -> Response:
        async with db() as session, session.begin():
            owner = await current(request, session)
        if owner is None:
            return to_login()
        saved = security.unsign(request.cookies.get(OAUTH_COOKIE))

        def back(note: str) -> RedirectResponse:
            response = RedirectResponse(f"/?note={note}", status_code=303)
            response.delete_cookie(OAUTH_COOKIE)
            return response

        if error:  # e.g. access_denied: the owner pressed Cancel on Google's page
            return back("cancelled")
        if (
            saved is None
            or saved.get("owner") != owner.id
            or saved.get("state") != state
            or not code
        ):
            return back("signin_expired")
        try:
            granted = await google_oauth.finish(code, state, str(saved["verifier"]))
            async with db() as session, session.begin():
                await google_oauth.save(session, owner.id, granted)
        except OAuthError as problem:
            response = setup_problem(request, problem)
            response.delete_cookie(OAUTH_COOKIE)
            return response
        logger.info("Owner %d connected Google.", owner.id)
        return back("connected")

    @app.post("/google/disconnect", response_model=None)
    async def google_disconnect(request: Request, form: Annotated[str, Form()] = "") -> Response:
        async with db() as session, session.begin():
            owner = await current(request, session)
            if owner is None or not security.form_token_ok(
                request.cookies.get(SESSION_COOKIE), form
            ):
                return to_login()
            revoked = await google_oauth.disconnect(session, owner.id)
        if revoked is None:
            note = "not_connected"
        else:
            note = "disconnected" if revoked else "disconnected_offline"
        return RedirectResponse(f"/?note={note}", status_code=303)

    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Request URLs can hold Google's one-time code or a Telegram link: keep them out.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = get_settings()
    print(f"Chiefly dashboard: {settings.public_url}  (Ctrl+C stops it)", flush=True)
    config = uvicorn.Config(
        create_app(), host=settings.app_host, port=settings.app_port, log_level="warning"
    )
    run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()

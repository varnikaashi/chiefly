"""Tests for the dashboard: login codes, sessions, Link Telegram, Connect and Disconnect Google.

Google's sign-in page itself can't be visited in a test, so the code exchange and the
revoke are replaced by stand-ins; everything around them (state checks, encryption,
what is stored, form tokens) runs for real against the test database.
"""

import re
from collections.abc import AsyncIterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.main as dashboard
from core import clock, make_secrets
from core.settings import get_settings
from db.models import AuditLog, Connection, LoginCode, Session, TelegramLinkToken
from db.seed import OWNER_EMAIL, seed
from integrations import crypto, google_oauth
from integrations.google_client import READ_SCOPES
from integrations.google_oauth import Granted, OAuthError
from tests.mcp_helpers import bound_sessions

BASE = "http://localhost:8000"


@pytest.fixture(autouse=True)
def dashboard_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "public_url", BASE)
    monkeypatch.setattr(settings, "session_secret", SecretStr("test-session-secret"))
    monkeypatch.setattr(settings, "google_client_id", "client-id.apps.googleusercontent.com")
    monkeypatch.setattr(settings, "google_client_secret", SecretStr("client-secret"))
    monkeypatch.setattr(settings, "token_encryption_key", SecretStr(crypto.new_key()))


@pytest.fixture
async def web(db: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    await seed(db)
    app = dashboard.create_app(bound_sessions(await db.connection()))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        yield client


def logged_code(caplog: pytest.LogCaptureFixture) -> str:
    codes = re.findall(r"Login code for \S+: (\d{6})", caplog.text)
    assert codes, "no login code in the log"
    return str(codes[-1])


async def log_in(web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="chiefly.app")
    await web.post("/login", data={"email": OWNER_EMAIL})
    answer = await web.post("/login/code", data={"email": OWNER_EMAIL, "code": logged_code(caplog)})
    assert answer.status_code == 303 and answer.headers["location"] == "/"


async def form_token(web: httpx.AsyncClient) -> str:
    page = (await web.get("/")).text
    match = re.search(r'name="form" value="([^"]+)"', page)
    assert match
    return match.group(1)


# --- Login ---------------------------------------------------------------------------------


async def test_pages_need_a_login(web: httpx.AsyncClient) -> None:
    for path in ("/", "/google/connect", "/google/callback?state=x&code=y"):
        answer = await web.get(path)
        assert answer.status_code == 303 and answer.headers["location"] == "/login", path


async def test_log_in_with_the_code_from_the_log(
    web: httpx.AsyncClient, db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    await log_in(web, caplog)
    page = await web.get("/")
    assert page.status_code == 200
    assert "Chiefly · Connections" in page.text
    assert "Not connected." in page.text
    # The address is masked in the log; the code is stored only as a keyed hash.
    assert OWNER_EMAIL not in caplog.text and "k***@example.com" in caplog.text
    stored = await db.scalar(select(LoginCode.code_hash))
    assert stored is not None and logged_code(caplog) not in stored
    # The session cookie's value is not what the database stores.
    cookie = web.cookies.get(dashboard.SESSION_COOKIE)
    assert cookie and await db.get(Session, cookie) is None


async def test_unknown_address_gets_the_same_page_but_no_code(
    web: httpx.AsyncClient, db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="chiefly.app")
    answer = await web.post("/login", data={"email": "stranger@example.com"})
    assert answer.status_code == 303 and answer.headers["location"].startswith("/login/code")
    assert "Login code" not in caplog.text
    assert await db.scalar(select(func.count()).select_from(LoginCode)) == 0


async def test_five_wrong_codes_use_the_code_up(
    web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="chiefly.app")
    await web.post("/login", data={"email": OWNER_EMAIL})
    right = logged_code(caplog)
    wrong = "000000" if right != "000000" else "111111"
    for _ in range(5):
        answer = await web.post("/login/code", data={"email": OWNER_EMAIL, "code": wrong})
        assert "not right" in answer.text
    answer = await web.post("/login/code", data={"email": OWNER_EMAIL, "code": right})
    assert "No valid code" in answer.text  # even the right code no longer works


async def test_at_most_three_codes_per_15_minutes(
    web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="chiefly.app")
    for _ in range(4):
        await web.post("/login", data={"email": OWNER_EMAIL})
    assert len(re.findall(r"Login code for", caplog.text)) == 3


async def test_expired_code_is_refused(
    web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="chiefly.app")
    await web.post("/login", data={"email": OWNER_EMAIL})
    later = clock.real_now() + timedelta(minutes=11)
    with clock.frozen_at(later):
        answer = await web.post(
            "/login/code", data={"email": OWNER_EMAIL, "code": logged_code(caplog)}
        )
    assert "No valid code" in answer.text


async def test_log_out_ends_the_session(
    web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await log_in(web, caplog)
    token = await form_token(web)
    await web.post("/logout", data={"form": token})
    assert (await web.get("/")).headers["location"] == "/login"


async def test_the_dashboard_always_uses_one_address(web: httpx.AsyncClient) -> None:
    """Cookies set on 127.0.0.1 aren't sent to localhost, so everything moves to PUBLIC_URL."""
    answer = await web.get("http://127.0.0.1:8000/login?x=1")
    assert answer.status_code == 307
    assert answer.headers["location"] == f"{BASE}/login?x=1"


# --- Telegram ------------------------------------------------------------------------------


async def test_link_telegram_button_makes_a_one_time_link(
    web: httpx.AsyncClient,
    db: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def username() -> str:
        return "test_chiefly_bot"

    monkeypatch.setattr(dashboard, "bot_username", username)
    await log_in(web, caplog)
    page = await web.post("/telegram/link", data={"form": await form_token(web)})
    match = re.search(r"https://t\.me/test_chiefly_bot\?start=([\w-]+)", page.text)
    assert match, page.text
    assert "valid 10 minutes" in page.text
    stored = await db.scalar(select(TelegramLinkToken.token_hash))
    assert stored is not None and match.group(1) not in stored  # only the hash is kept


async def test_buttons_need_the_form_token(
    web: httpx.AsyncClient, db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """Another website can't press the dashboard's buttons for the owner."""
    await log_in(web, caplog)
    await web.post("/telegram/link", data={"form": "forged"})
    assert await db.scalar(select(func.count()).select_from(TelegramLinkToken)) == 0


# --- Google ---------------------------------------------------------------------------------


async def test_connect_sends_the_owner_to_google_asking_only_to_read(
    web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await log_in(web, caplog)
    answer = await web.get("/google/connect")
    assert answer.status_code == 303
    url = urlsplit(answer.headers["location"])
    assert url.netloc == "accounts.google.com"
    query = parse_qs(url.query)
    assert set(query["scope"][0].split()) == set(READ_SCOPES)  # read-only, nothing else
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]  # PKCE
    assert query["redirect_uri"] == [f"{BASE}/google/callback"]
    assert dashboard.OAUTH_COOKIE in answer.cookies


async def connect_google(
    web: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, granted: Granted
) -> httpx.Response:
    seen: dict[str, str] = {}

    async def finish(code: str, state: str, code_verifier: str) -> Granted:
        seen.update(code=code, verifier=code_verifier)
        return granted

    monkeypatch.setattr(google_oauth, "finish", finish)
    start = await web.get("/google/connect")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    answer = await web.get(f"/google/callback?state={state}&code=one-time-code")
    assert seen["code"] == "one-time-code" and len(seen["verifier"]) >= 43
    return answer


GRANTED = Granted(
    refresh_token="1//secret-refresh-token",
    scopes=list(READ_SCOPES),
    account_email="chiefly.test@gmail.com",
)


async def test_connect_stores_the_token_encrypted_with_its_7_day_expiry(
    web: httpx.AsyncClient,
    db: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await log_in(web, caplog)
    answer = await connect_google(web, monkeypatch, GRANTED)
    assert answer.headers["location"] == "/?note=connected"
    connection = await db.scalar(select(Connection))
    assert connection is not None
    assert "secret-refresh-token" not in connection.encrypted_refresh_token
    assert crypto.decrypt(connection.encrypted_refresh_token) == GRANTED.refresh_token
    assert connection.status == "active"
    assert connection.expires_at is not None
    days = (connection.expires_at - connection.connected_at).total_seconds() / 86400
    assert days == pytest.approx(7)
    page = (await web.get("/?note=connected")).text
    assert "chiefly.test@gmail.com" in page
    assert "Read Gmail" in page and "Read Google Tasks" in page
    assert "Stops working on" in page
    assert "secret-refresh-token" not in caplog.text
    entry = await db.scalar(select(AuditLog).where(AuditLog.action == "google_connected"))
    assert entry is not None and "secret" not in str(entry.details)


async def test_reconnecting_replaces_the_connection(
    web: httpx.AsyncClient,
    db: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await log_in(web, caplog)
    await connect_google(web, monkeypatch, GRANTED)
    newer = Granted("1//newer-token", list(READ_SCOPES), "chiefly.test@gmail.com")
    await connect_google(web, monkeypatch, newer)
    rows = (await db.scalars(select(Connection))).all()
    assert len(rows) == 1 and crypto.decrypt(rows[0].encrypted_refresh_token) == "1//newer-token"


async def test_a_forged_or_late_callback_is_refused(
    web: httpx.AsyncClient, db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    await log_in(web, caplog)
    await web.get("/google/connect")
    answer = await web.get("/google/callback?state=not-the-real-state&code=stolen")
    assert answer.headers["location"] == "/?note=signin_expired"
    assert await db.scalar(select(func.count()).select_from(Connection)) == 0


async def test_cancel_on_googles_page_changes_nothing(
    web: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await log_in(web, caplog)
    await web.get("/google/connect")
    answer = await web.get("/google/callback?error=access_denied&state=x")
    assert answer.headers["location"] == "/?note=cancelled"


async def test_disconnect_revokes_with_google_and_deletes_the_token(
    web: httpx.AsyncClient,
    db: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await log_in(web, caplog)
    await connect_google(web, monkeypatch, GRANTED)
    revoked: list[str] = []

    async def revoke(token: str) -> bool:
        revoked.append(token)
        return True

    monkeypatch.setattr(google_oauth, "revoke", revoke)
    await web.post("/google/disconnect", data={"form": "forged"})
    assert await db.scalar(select(func.count()).select_from(Connection)) == 1  # refused
    answer = await web.post("/google/disconnect", data={"form": await form_token(web)})
    assert answer.headers["location"] == "/?note=disconnected"
    assert revoked == [GRANTED.refresh_token]
    assert await db.scalar(select(func.count()).select_from(Connection)) == 0
    assert "Not connected." in (await web.get("/")).text


async def test_unticked_permissions_connect_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    revoked: list[str] = []

    def exchange(code: str, state: str, verifier: str) -> dict[str, Any]:
        return {
            "access_token": "access",
            "refresh_token": "refresh",
            "scope": READ_SCOPES[0],  # only Gmail ticked
        }

    async def revoke(token: str) -> bool:
        revoked.append(token)
        return True

    monkeypatch.setattr(google_oauth, "_exchange", exchange)
    monkeypatch.setattr(google_oauth, "revoke", revoke)
    with pytest.raises(OAuthError, match="tick every box"):
        await google_oauth.finish("code", "state", "v" * 43)
    assert revoked == ["refresh"]  # the half-made access was given back at once


# --- Secrets, encryption and the clock -----------------------------------------------------


def test_tokens_are_encrypted_and_need_the_right_key() -> None:
    key = crypto.new_key()
    secret = crypto.encrypt("1//refresh", key=key)
    assert "refresh" not in secret
    assert crypto.decrypt(secret, key=key) == "1//refresh"
    with pytest.raises(crypto.TokenKeyError):
        crypto.decrypt(secret, key=crypto.new_key())


def test_make_secrets_fills_only_empty_lines(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("DATABASE_URL=x\nSESSION_SECRET=\nTOKEN_ENCRYPTION_KEY=keep-me\n")
    make_secrets.main(env)
    text = env.read_text()
    assert "TOKEN_ENCRYPTION_KEY=keep-me" in text  # never replaced: stored tokens need it
    session_line = next(line for line in text.splitlines() if line.startswith("SESSION_SECRET="))
    assert len(session_line) > len("SESSION_SECRET=") + 40
    env.write_text("DATABASE_URL=x\n")
    make_secrets.main(env)
    names = [line.split("=")[0] for line in env.read_text().splitlines()]
    assert names == ["DATABASE_URL", "SESSION_SECRET", "TOKEN_ENCRYPTION_KEY"]
    crypto.encrypt("works", key=env.read_text().splitlines()[2].split("=", 1)[1])


def test_real_gmail_ignores_the_pinned_development_date(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "fixed_today", date(2026, 12, 3))
    monkeypatch.setattr(settings, "provider_mode", "fake")
    assert clock.today() == date(2026, 12, 3)
    monkeypatch.setattr(settings, "provider_mode", "google")
    assert clock._fixed_today() is None  # real email: the real date

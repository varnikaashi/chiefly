"""Tests for the Google providers (Gmail, Calendar, Tasks) and the Google client, offline.

Google's own client library is used for real; only the network is replaced by
FakeGoogle (tests/google_fakes.py), which answers like Google's API.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from core.settings import get_settings
from db.models import AuditLog, Connection
from db.seed import seed
from integrations import crypto
from integrations.errors import NotFoundError, ProviderError, SendError
from integrations.google_calendar import GoogleCalendar, parse_event
from integrations.google_client import READ_SCOPES, GoogleClient, translate
from integrations.google_mail import GoogleMail, html_to_text, parse_message, search_query
from integrations.google_tasks import GoogleTasks, parse_task
from servers.calendar.server import find_free_slots
from servers.mail.server import build_server as mail_server
from tests.google_fakes import FakeGoogle, gmail_message
from tests.mcp_helpers import Caller, bound_sessions

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=clock.IST)
MS = int(NOW.timestamp() * 1000)
DAY_MS = 86_400_000
LABELS = {
    "labels": [
        {"id": "INBOX", "name": "INBOX"},
        {"id": "SENT", "name": "SENT"},
        {"id": "Label_7", "name": "Private"},
    ]
}


@pytest.fixture(autouse=True)
def frozen() -> Any:
    with clock.frozen_at(NOW):
        yield


def client_for(google: FakeGoogle, sessions: Any = None) -> GoogleClient:
    return GoogleClient(sessions, http_factory=google.http)


def mailbox() -> FakeGoogle:
    """A Gmail with three received emails: normal, private-labelled, and too old."""
    normal = gmail_message(
        "m1",
        "t1",
        sender='"Rahul Verma" <Rahul@Example.com>',
        to="Me <test.owner@example.com>",
        subject="Slides for Friday",
        body="Hi, can you share the slides by Friday?",
        epoch_ms=MS - DAY_MS,
        labels=["INBOX"],
        attachment="draft.pdf",
    )
    private = gmail_message(
        "m2",
        "t2",
        sender="doctor@example.com",
        to="test.owner@example.com",
        subject="Report",
        body="Private stuff",
        epoch_ms=MS - 2 * DAY_MS,
        labels=["INBOX", "Label_7"],
    )
    old = gmail_message(
        "m3",
        "t3",
        sender="old@example.com",
        to="test.owner@example.com",
        subject="Ancient",
        body="Long ago",
        epoch_ms=MS - 40 * DAY_MS,
        labels=["INBOX"],
    )
    reply = gmail_message(
        "m4",
        "t1",
        sender="Me <test.owner@example.com>",
        to="rahul@example.com",
        subject="Re: Slides for Friday",
        body="<p>Sure, <b>tonight</b>.</p><script>alert(1)</script>",
        epoch_ms=MS - DAY_MS + 60_000,
        labels=["SENT"],
        html=True,
    )
    draft = {**reply, "id": "m5", "labelIds": ["DRAFT"]}
    return (
        FakeGoogle()
        .on("GET", r"/labels$", LABELS)
        .on("GET", r"/messages$", {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]})
        .on("GET", r"/messages/m1$", normal)
        .on("GET", r"/messages/m2$", private)
        .on("GET", r"/messages/m3$", old)
        .on("GET", r"/threads/t1$", {"id": "t1", "messages": [reply, normal, draft]})
    )


# --- Gmail: reading its message format ---------------------------------------------------


def test_a_gmail_message_becomes_an_email() -> None:
    raw = gmail_message(
        "m1",
        "t1",
        sender='"Rahul Verma" <Rahul@Example.com>',
        to="A <a@example.com>, b@example.com",
        subject="Hello",
        body="Body text",
        epoch_ms=MS,
        labels=["INBOX", "Label_7"],
        attachment="notes.pdf",
    )
    email = parse_message(raw, {"Label_7": "Private", "INBOX": "INBOX"})
    assert email.from_name == "Rahul Verma"
    assert email.from_address == "rahul@example.com"
    assert email.to == ("a@example.com", "b@example.com")
    assert email.body == "Body text"
    assert email.attachments == ("notes.pdf",)  # by name only; never downloaded
    assert email.labels == ("INBOX", "Private")
    assert email.when == NOW
    assert not email.from_owner


def test_html_only_email_becomes_plain_text() -> None:
    text = html_to_text("<p>Hello&nbsp;<b>there</b></p><script>steal()</script><br>Bye")
    assert text == "Hello\xa0there\n\nBye"
    assert "steal" not in text


def test_search_words_cannot_act_as_gmail_commands() -> None:
    since = NOW - timedelta(days=30)
    query = search_query(since, 'slides older_than:1y in:trash -draft "x" OR (label:Private)')
    assert query.startswith(f"after:{int(since.timestamp())} -from:me -in:chats")
    words = query.split()[3:]
    # Every word is quoted, so Gmail reads it as text, never as a search command.
    assert all(word.startswith('"') and word.endswith('"') for word in words)
    assert '"slides"' in words and '"draft"' in words and "-draft" not in query


# --- Gmail: the provider ---------------------------------------------------------------


async def test_search_keeps_only_recent_non_private_received_email() -> None:
    google = mailbox()
    mail = GoogleMail(client_for(google))
    since = NOW - timedelta(days=30)
    found = await mail.search(1, since=since, query="slides", exclude_labels=["private"], limit=20)
    # m2 has the Private label (R12) and m3 is older than 30 days: both dropped here,
    # even though the fake Gmail returned them.
    assert [email.message_id for email in found] == ["m1"]
    sent_query = google.queries("/messages")[0]["q"][0]
    assert sent_query.startswith(f"after:{int(since.timestamp())}")
    assert '"slides"' in sent_query


async def test_search_by_unknown_label_finds_nothing_without_asking_gmail() -> None:
    google = mailbox()
    found = await GoogleMail(client_for(google)).search(
        1, since=NOW - timedelta(days=30), label="No such label"
    )
    assert found == []
    assert google.queries("/messages") == []


async def test_a_thread_has_received_and_sent_email_but_no_drafts() -> None:
    thread = await GoogleMail(client_for(mailbox())).get_thread(1, "t1")
    assert [email.message_id for email in thread] == ["m1", "m4"]  # oldest first
    reply = thread[1]
    assert reply.from_owner
    assert reply.body == "Sure, tonight."


async def test_missing_email_or_thread_is_not_found() -> None:
    mail = GoogleMail(client_for(mailbox()))
    with pytest.raises(NotFoundError):
        await mail.get_thread(1, "t9")
    with pytest.raises(NotFoundError):
        await mail.get_message(1, "m9")


async def test_gmail_changes_are_refused_with_read_only_access() -> None:
    mail = GoogleMail(client_for(mailbox()))
    with pytest.raises(ProviderError, match="can only read"):
        await mail.add_label(1, "m1", "Chiefly/FYI")
    with pytest.raises(ProviderError, match="can only read"):
        await mail.create_draft(1, thread_id="t1", to=["a@example.com"], subject="s", body="b")
    with pytest.raises(SendError) as refused:
        await mail.send(
            1, message_id="<x@chiefly.invalid>", thread_id=None, to=["a@example.com"], cc=[],
            subject="s", body="b",
        )  # fmt: skip
    assert refused.value.retryable is False


async def test_find_sent_searches_by_message_id() -> None:
    google = FakeGoogle().on("GET", r"/messages$", {"messages": [{"id": "g42"}]})
    found = await GoogleMail(client_for(google)).find_sent(1, "<chiefly-1-2-abc@chiefly.invalid>")
    assert found == "g42"
    assert google.queries("/messages")[0]["q"] == ["rfc822msgid:chiefly-1-2-abc@chiefly.invalid"]


# --- Calendar ---------------------------------------------------------------------------


def test_calendar_events_are_mapped() -> None:
    meeting = parse_event(
        {
            "id": "e1",
            "summary": "Review",
            "start": {"dateTime": "2026-12-20T15:00:00+05:30"},
            "end": {"dateTime": "2026-12-20T16:00:00+05:30"},
            "attendees": [
                {"email": "me@example.com", "self": True},
                {"email": "Rahul@Example.com"},
                {"email": "room@resource.example.com", "resource": True},
            ],
            "recurringEventId": "r1",
        }
    )
    assert meeting is not None
    assert meeting.guests == ("rahul@example.com",)  # not the owner, not the room
    assert meeting.busy and not meeting.private and meeting.recurring_event_id == "r1"

    birthday = parse_event(
        {
            "id": "e2",
            "summary": "Asha's birthday",
            "start": {"date": "2026-12-21"},
            "end": {"date": "2026-12-22"},
            "transparency": "transparent",
        }
    )
    assert birthday is not None
    assert birthday.start == datetime(2026, 12, 21, tzinfo=clock.IST)  # all day, India time
    assert not birthday.busy  # marked "free": doesn't hide free slots

    declined = parse_event(
        {
            "id": "e3",
            "summary": "Optional talk",
            "start": {"dateTime": "2026-12-20T11:00:00+05:30"},
            "end": {"dateTime": "2026-12-20T12:00:00+05:30"},
            "attendees": [{"email": "me@example.com", "self": True, "responseStatus": "declined"}],
            "visibility": "private",
        }
    )
    assert declined is not None and not declined.busy and declined.private

    focus = parse_event(
        {
            "id": "e4",
            "summary": "Deep work",
            "eventType": "focusTime",
            "start": {"dateTime": "2026-12-20T09:00:00+05:30"},
            "end": {"dateTime": "2026-12-20T10:00:00+05:30"},
        }
    )
    assert focus is not None and focus.blocks_meetings
    assert parse_event({"id": "e5", "status": "cancelled"}) is None


async def test_calendar_reads_every_page() -> None:
    def event(n: int) -> dict[str, Any]:
        return {
            "id": f"e{n}",
            "summary": f"Event {n}",
            "start": {"dateTime": f"2026-12-2{n}T10:00:00+05:30"},
            "end": {"dateTime": f"2026-12-2{n}T11:00:00+05:30"},
        }

    google = FakeGoogle()
    google.on("GET", r"/events$", {"items": [event(2)]}, query="pageToken=p2")
    google.on("GET", r"/events$", {"items": [event(1)], "nextPageToken": "p2"})
    calendar = GoogleCalendar(client_for(google))
    events = await calendar.list_events(
        1, datetime(2026, 12, 20, tzinfo=clock.IST), datetime(2026, 12, 27, tzinfo=clock.IST)
    )
    assert [e.event_id for e in events] == ["e1", "e2"]
    assert google.queries("/events")[1]["pageToken"] == ["p2"]
    assert google.queries("/events")[0]["singleEvents"] == ["true"]


async def test_calendar_changes_are_refused_with_read_only_access() -> None:
    calendar = GoogleCalendar(client_for(FakeGoogle()))
    with pytest.raises(ProviderError, match="can only read"):
        await calendar.create_private_block(
            1, title="Focus", start=NOW, end=NOW + timedelta(hours=1)
        )
    with pytest.raises(SendError):
        await calendar.create_event(
            1, event_id="abc", title="Meet", description=None, start=NOW,
            end=NOW + timedelta(hours=1), guests=("a@example.com",),
        )  # fmt: skip


async def test_free_events_do_not_hide_free_slots(db: AsyncSession) -> None:
    owner = await seed(db)
    google = FakeGoogle().on(
        "GET",
        r"/events$",
        {
            "items": [
                {  # a "free" all-day event (a birthday) must not block the day
                    "id": "b1",
                    "summary": "Birthday",
                    "start": {"date": "2026-12-21"},
                    "end": {"date": "2026-12-22"},
                    "transparency": "transparent",
                },
                {
                    "id": "m1",
                    "summary": "Busy morning",
                    "start": {"dateTime": "2026-12-21T10:00:00+05:30"},
                    "end": {"dateTime": "2026-12-21T12:00:00+05:30"},
                },
            ]
        },
    )
    slots = await find_free_slots(
        db, GoogleCalendar(client_for(google)), owner.id, 60, date(2026, 12, 21),
        date(2026, 12, 21), None, None,
    )  # fmt: skip
    assert slots.slots[0].start == "2026-12-21T12:00:00+05:30"


# --- Tasks ------------------------------------------------------------------------------


def test_tasks_are_mapped() -> None:
    task = parse_task(
        {"id": "k1", "title": "Pay fees", "due": "2026-12-24T00:00:00.000Z", "notes": "Online"}
    )
    assert task is not None and task.due == date(2026, 12, 24) and not task.completed
    done = parse_task({"id": "k2", "title": "Done", "completed": "2026-12-18T09:00:00.000Z"})
    assert done is not None and done.completed_at == datetime(2026, 12, 18, 9, tzinfo=UTC)
    assert parse_task({"id": "k3", "title": "Gone", "deleted": True}) is None


async def test_tasks_soonest_first_and_read_only() -> None:
    google = FakeGoogle().on(
        "GET",
        r"/lists/%40default/tasks$|/lists/@default/tasks$",
        {
            "items": [
                {"id": "a", "title": "No date"},
                {"id": "b", "title": "Later", "due": "2026-12-30T00:00:00.000Z"},
                {"id": "c", "title": "Sooner", "due": "2026-12-20T00:00:00.000Z"},
            ]
        },
    )
    tasks = GoogleTasks(client_for(google))
    assert [t.task_id for t in await tasks.list_tasks(1)] == ["c", "b", "a"]
    assert google.queries("/tasks")[0]["showCompleted"] == ["false"]
    with pytest.raises(ProviderError, match="can only read"):
        await tasks.create_task(1, title="New")
    with pytest.raises(ProviderError, match="can only read"):
        await tasks.complete_task(1, "c")


# --- The Google client: errors, connection, encryption ------------------------------------


def http_error(status: int, reason: str) -> HttpError:
    body = b'{"error": {"code": %d, "message": "x", "errors": [{"reason": "%s"}]}}' % (
        status,
        reason.encode(),
    )
    return HttpError(httplib2.Response({"status": status}), body)


def test_google_errors_become_plain_sentences() -> None:
    assert isinstance(translate(http_error(404, "notFound"), "gmail"), NotFoundError)
    assert "permission" in str(translate(http_error(403, "insufficientPermissions"), "gmail"))
    assert "not switched on" in str(translate(http_error(403, "accessNotConfigured"), "tasks"))
    assert "busy" in str(translate(http_error(429, "rateLimitExceeded"), "gmail"))
    assert "busy" in str(translate(http_error(503, "backendError"), "gmail"))


@pytest.fixture
def google_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "google_client_id", "client-id")
    monkeypatch.setattr(settings, "google_client_secret", SecretStr("client-secret"))
    monkeypatch.setattr(settings, "token_encryption_key", SecretStr(crypto.new_key()))


async def connect(db: AsyncSession, owner_id: int, **changes: Any) -> Connection:
    values: dict[str, Any] = {
        "owner_id": owner_id,
        "provider": "google",
        "scopes": list(READ_SCOPES),
        "encrypted_refresh_token": crypto.encrypt("refresh-123"),
        "expires_at": NOW + timedelta(days=7),
        "status": "active",
        **changes,
    }
    connection = Connection(**values)
    db.add(connection)
    await db.flush()
    return connection


async def test_not_connected_gives_a_sentence_about_the_dashboard(
    db: AsyncSession, google_settings: None
) -> None:
    owner = await seed(db)
    client = GoogleClient(bound_sessions(await db.connection()))
    with pytest.raises(ProviderError, match="isn't connected"):
        await client.credentials(owner.id, READ_SCOPES[0])


async def test_expired_or_partial_connection_asks_for_a_reconnect(
    db: AsyncSession, google_settings: None
) -> None:
    owner = await seed(db)
    sessions = bound_sessions(await db.connection())
    connection = await connect(db, owner.id, status="expired")
    with pytest.raises(ProviderError, match="reconnect"):
        await GoogleClient(sessions).credentials(owner.id, READ_SCOPES[0])
    connection.status = "active"
    connection.scopes = [READ_SCOPES[0]]  # Calendar and Tasks boxes left unticked
    await db.flush()
    with pytest.raises(ProviderError, match="missing a permission"):
        await GoogleClient(sessions).credentials(owner.id, READ_SCOPES[1])


async def test_credentials_use_the_decrypted_token(db: AsyncSession, google_settings: None) -> None:
    owner = await seed(db)
    stored = await connect(db, owner.id)
    assert "refresh-123" not in stored.encrypted_refresh_token  # encrypted in the database
    credentials = await GoogleClient(bound_sessions(await db.connection())).credentials(
        owner.id, READ_SCOPES[0]
    )
    assert credentials.refresh_token == "refresh-123"
    assert credentials.client_id == "client-id"


async def test_a_refused_sign_in_marks_the_connection_expired(
    db: AsyncSession, google_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google's 7-day limit (or access removed in the Google account): ask to reconnect."""
    owner = await seed(db)
    await connect(db, owner.id)

    def refused(self: Credentials, request: Any) -> None:
        raise RefreshError("invalid_grant: Token has been expired or revoked.")  # type: ignore[no-untyped-call]

    monkeypatch.setattr(Credentials, "refresh", refused)
    mail = GoogleMail(GoogleClient(bound_sessions(await db.connection())))
    with pytest.raises(ProviderError, match="reconnect"):
        await mail.search(owner.id, since=NOW - timedelta(days=30))
    connection = await db.scalar(select(Connection).where(Connection.owner_id == owner.id))
    assert connection is not None
    await db.refresh(connection)
    assert connection.status == "expired"
    entry = await db.scalar(select(AuditLog).where(AuditLog.action == "google_connection_expired"))
    assert entry is not None


async def test_the_model_reads_google_problems_as_a_sentence(db: AsyncSession) -> None:
    """A tool on the Google provider, with Google not connected: one clear sentence."""
    owner = await seed(db)
    sessions = bound_sessions(await db.connection())
    caller = Caller(server=mail_server(sessions, GoogleMail(GoogleClient(sessions))), db=db,
                    owner=owner.id)  # fmt: skip
    message = await caller.error("search_emails", query="slides", days_back=7)
    assert message.startswith("Google isn't connected yet.")
    assert "dashboard" in message

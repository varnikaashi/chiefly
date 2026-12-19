"""Tests for the fake mail, calendar and tasks providers (integrations/fake_*.py).

The providers run on the seed data with the clock frozen at 3 Dec 2026, noon in
India. Besides "it works", the tests check the two promises every provider
makes: one owner never sees another owner's data, and there is no way to
delete, move or send anything through these interfaces.
"""

import inspect as pyinspect
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from core.settings import get_settings
from db.models import FakeLabel, FakeMessage, FakeSent, FakeTask, Owner
from db.seed import OWNER_EMAIL, PRIVATE_LABEL, seed
from integrations import calendar, mail, providers, tasks
from integrations.errors import NotFoundError
from integrations.fake_calendar import FakeCalendar
from integrations.fake_mail import FakeMail
from integrations.fake_tasks import FakeTasks
from integrations.google_calendar import GoogleCalendar
from integrations.google_mail import GoogleMail
from integrations.google_tasks import GoogleTasks

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


@dataclass
class World:
    """The seeded database plus one provider of each kind, and a second, empty owner."""

    db: AsyncSession
    owner: int
    stranger: int
    mail: FakeMail
    calendar: FakeCalendar
    tasks: FakeTasks


@pytest.fixture
async def world(db: AsyncSession) -> World:
    owner = await seed(db)
    stranger = Owner(name="Someone Else", email="someone.else@example.com")
    db.add(stranger)
    await db.flush()
    # The providers open their own sessions; bind them to the test's transaction so
    # everything they write is rolled back at the end of the test too.
    connection = await db.connection()
    sessions = async_sessionmaker(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    return World(
        db=db,
        owner=owner.id,
        stranger=stranger.id,
        mail=FakeMail(sessions),
        calendar=FakeCalendar(sessions),
        tasks=FakeTasks(sessions),
    )


def days_back(days: int) -> datetime:
    return clock.now() - timedelta(days=days)


# --- Nothing can be deleted, moved or sent ------------------------------------------------

FORBIDDEN_WORDS = ("delete", "remove", "trash", "archive", "move", "update_event", "send",
                   "forward", "invite", "post")  # fmt: skip
EXECUTOR_ONLY = ("send", "find_sent")  # create_event has no forbidden word in its name


@pytest.mark.parametrize(
    "interface",
    [
        mail.MailProvider,
        calendar.CalendarProvider,
        tasks.TasksProvider,
        FakeMail,
        FakeCalendar,
        FakeTasks,
        GoogleMail,
        GoogleCalendar,
        GoogleTasks,
    ],
)
def test_no_method_can_delete_move_or_send(interface: type) -> None:
    """Rules R1 and R8 by construction: the methods simply do not exist.

    The only exceptions are the executor's own methods (Milestone 5): `send` and
    `find_sent` on mail, `create_event` on the calendar. tests/test_executor.py
    checks that nothing but the executor calls them.
    """
    methods = [name for name, _ in pyinspect.getmembers(interface, pyinspect.isfunction)]
    assert methods, "expected some methods"
    bad = [
        name
        for name in methods
        if any(word in name for word in FORBIDDEN_WORDS) and name not in EXECUTOR_ONLY
    ]
    assert bad == []


# --- Mail -----------------------------------------------------------------------------------


async def test_search_returns_newest_first_within_the_window(world: World) -> None:
    since = days_back(30)
    results = await world.mail.search(world.owner, since=since, limit=20)
    assert len(results) == 20
    assert all(message.when >= since for message in results)
    assert [m.when for m in results] == sorted((m.when for m in results), reverse=True)


async def test_search_never_returns_older_emails(world: World) -> None:
    results = await world.mail.search(world.owner, since=days_back(30), limit=500)
    total = await world.db.scalar(select(func.count()).select_from(FakeMessage))
    assert total is not None and len(results) < total  # the seed has emails older than 30 days


async def test_search_by_words_in_any_order_and_case(world: World) -> None:
    results = await world.mail.search(world.owner, since=days_back(45), query="CHHUTTI kab")
    assert [m.subject for m in results] == ["Chhutti kab se hai?"]


async def test_search_can_skip_private_labels(world: World) -> None:
    since = days_back(45)
    everything = await world.mail.search(world.owner, since=since, limit=500)
    without_private = await world.mail.search(
        world.owner, since=since, exclude_labels=[PRIVATE_LABEL], limit=500
    )
    only_private = await world.mail.search(world.owner, since=since, label=PRIVATE_LABEL)
    assert len(only_private) == 6
    assert all(PRIVATE_LABEL in m.labels for m in only_private)
    assert not any(PRIVATE_LABEL in m.labels for m in without_private)
    assert len(everything) == len(without_private) + len(only_private)


async def test_get_message_includes_attachment_names(world: World) -> None:
    message_id = await world.db.scalar(
        select(FakeMessage.message_id).where(FakeMessage.subject == "Invoice for October")
    )
    assert message_id is not None
    message = await world.mail.get_message(world.owner, message_id)
    assert message.attachments == ("invoice_oct.pdf",)
    assert message.to == (OWNER_EMAIL,)


async def test_thread_mixes_received_and_sent_in_time_order(world: World) -> None:
    thread_id = await world.db.scalar(
        select(FakeMessage.thread_id).where(FakeMessage.scenario == "thread/earlier").limit(1)
    )
    assert thread_id is not None
    thread = await world.mail.get_thread(world.owner, thread_id)
    assert [m.from_owner for m in thread] == [False, True, False]
    assert [m.when for m in thread] == sorted(m.when for m in thread)
    assert thread[1].from_address == OWNER_EMAIL


async def test_label_twice_is_harmless(world: World) -> None:
    message = (await world.mail.search(world.owner, since=days_back(30), limit=1))[0]
    assert await world.mail.add_label(world.owner, message.message_id, "Chiefly/FYI") is True
    assert await world.mail.add_label(world.owner, message.message_id, "Chiefly/FYI") is False
    labelled = await world.mail.get_message(world.owner, message.message_id)
    assert "Chiefly/FYI" in labelled.labels
    rows = await world.db.scalar(
        select(func.count()).select_from(FakeLabel).where(FakeLabel.label == "Chiefly/FYI")
    )
    assert rows == 1


async def test_draft_is_saved_and_nothing_is_sent(world: World) -> None:
    sent_before = await world.db.scalar(select(func.count()).select_from(FakeSent))
    draft = await world.mail.create_draft(
        world.owner,
        thread_id=None,
        to=["Rahul.Verma@Example.com"],
        subject="Notes",
        body="Here are the notes.",
    )
    assert draft.to == ("rahul.verma@example.com",)
    assert await world.mail.get_draft(world.owner, draft.draft_id) == draft
    assert await world.db.scalar(select(func.count()).select_from(FakeSent)) == sent_before


async def test_sent_folder_lists_the_owners_emails_newest_first(world: World) -> None:
    sent = await world.mail.list_sent(world.owner, limit=50)
    assert len(sent) == 50
    assert all(m.from_owner and m.from_address == OWNER_EMAIL for m in sent)
    assert [m.when for m in sent] == sorted((m.when for m in sent), reverse=True)


async def test_another_owner_sees_no_mail(world: World) -> None:
    message = (await world.mail.search(world.owner, since=days_back(30), limit=1))[0]
    draft = await world.mail.create_draft(
        world.owner, thread_id=None, to=["a@example.com"], subject="s", body="b"
    )
    assert await world.mail.search(world.stranger, since=days_back(45)) == []
    assert await world.mail.list_sent(world.stranger) == []
    with pytest.raises(NotFoundError):
        await world.mail.get_message(world.stranger, message.message_id)
    with pytest.raises(NotFoundError):
        await world.mail.get_thread(world.stranger, message.thread_id)
    with pytest.raises(NotFoundError):
        await world.mail.add_label(world.stranger, message.message_id, "Chiefly/FYI")
    with pytest.raises(NotFoundError):
        await world.mail.get_draft(world.stranger, draft.draft_id)


async def test_unknown_ids_are_not_found(world: World) -> None:
    with pytest.raises(NotFoundError):
        await world.mail.get_message(world.owner, "msg-9999")
    with pytest.raises(NotFoundError):
        await world.mail.get_thread(world.owner, "thr-9999")


# --- Calendar ---------------------------------------------------------------------------------


async def test_list_events_returns_overlapping_events_in_order(world: World) -> None:
    start = TODAY_NOON
    events = await world.calendar.list_events(world.owner, start, start + timedelta(days=7))
    assert events
    assert all(e.end > start and e.start < start + timedelta(days=7) for e in events)
    assert [e.start for e in events] == sorted(e.start for e in events)


async def test_no_meetings_block_is_visible_to_the_calendar(world: World) -> None:
    start = TODAY_NOON - timedelta(days=14)
    events = await world.calendar.list_events(world.owner, start, start + timedelta(days=35))
    blocks = [e for e in events if e.blocks_meetings]
    assert len(blocks) == 4
    assert len({e.recurring_event_id for e in blocks}) == 1


async def test_private_block_has_no_guests_and_is_marked_as_chiefly(world: World) -> None:
    start = TODAY_NOON + timedelta(days=1)
    block = await world.calendar.create_private_block(
        world.owner, title="Focus time", start=start, end=start + timedelta(hours=2)
    )
    assert block.guests == ()
    assert block.private and block.created_by_chiefly
    assert await world.calendar.get_event(world.owner, block.event_id) == block


async def test_private_block_must_end_after_it_starts(world: World) -> None:
    with pytest.raises(ValueError, match="end after it starts"):
        await world.calendar.create_private_block(
            world.owner, title="x", start=TODAY_NOON, end=TODAY_NOON
        )


async def test_another_owner_sees_no_events(world: World) -> None:
    start = TODAY_NOON - timedelta(days=14)
    mine = await world.calendar.list_events(world.owner, start, start + timedelta(days=35))
    assert await world.calendar.list_events(world.stranger, start, start + timedelta(days=35)) == []
    with pytest.raises(NotFoundError):
        await world.calendar.get_event(world.stranger, mine[0].event_id)


# --- Tasks ---------------------------------------------------------------------------------------


async def test_open_tasks_are_listed_soonest_first(world: World) -> None:
    open_tasks = await world.tasks.list_tasks(world.owner)
    assert len(open_tasks) == 8
    assert not any(t.completed for t in open_tasks)
    due = [t.due for t in open_tasks if t.due is not None]
    assert due == sorted(due)
    assert open_tasks[-1].due is None  # tasks without a due date come last
    assert len(await world.tasks.list_tasks(world.owner, include_completed=True)) == 10


async def test_create_and_complete_a_task(world: World) -> None:
    task = await world.tasks.create_task(
        world.owner, title="Submit the form", due=date(2026, 12, 15), notes="From email"
    )
    assert not task.completed
    done = await world.tasks.complete_task(world.owner, task.task_id)
    assert done.completed and done.completed_at == clock.now()
    # Completing twice changes nothing.
    again = await world.tasks.complete_task(world.owner, task.task_id)
    assert again.completed_at == done.completed_at


async def test_another_owner_cannot_see_or_complete_tasks(world: World) -> None:
    task_id = await world.db.scalar(select(FakeTask.task_id).limit(1))
    assert task_id is not None
    assert await world.tasks.list_tasks(world.stranger, include_completed=True) == []
    with pytest.raises(NotFoundError):
        await world.tasks.complete_task(world.stranger, task_id)


# --- Choosing the provider from config ----------------------------------------------


def test_fake_mode_gives_the_fake_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "provider_mode", "fake")
    sessions = async_sessionmaker()
    assert isinstance(providers.get_mail_provider(sessions), FakeMail)
    assert isinstance(providers.get_calendar_provider(sessions), FakeCalendar)
    assert isinstance(providers.get_tasks_provider(sessions), FakeTasks)


def test_google_mode_gives_the_google_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "provider_mode", "google")
    sessions = async_sessionmaker()
    assert isinstance(providers.get_mail_provider(sessions), GoogleMail)
    assert isinstance(providers.get_calendar_provider(sessions), GoogleCalendar)
    assert isinstance(providers.get_tasks_provider(sessions), GoogleTasks)

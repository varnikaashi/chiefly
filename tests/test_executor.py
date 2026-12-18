"""Tests for the executor, the only code that sends (rules R1, R2, R6, R7, R11).

Milestone 5 is done when: a fake email is drafted, approved and "sent" exactly once
even with a double tap; an edited draft needs a new approval; /pause blocks
sending; the 21st email of the day is refused.
"""

import asyncio
import re
from collections.abc import Collection, Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from core import clock
from db.models import Approval, AuditLog, Draft, FakeEvent, FakeSent, Owner
from db.seed import seed
from executor.executor import Executor, draft_hash, event_id_for, message_id_for
from integrations.errors import SendError
from integrations.fake_calendar import FakeCalendar
from integrations.fake_mail import FakeMail
from servers.mail.server import build_server as mail_server
from tests.mcp_helpers import RecordingNotifier, bound_sessions, structured

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)
RAHUL = "rahul.verma@example.com"  # teammate, trusted contact
MEHTA = "rajesh.mehta@university.example.org"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


class World:
    def __init__(self, db: AsyncSession, owner: int, sessions: async_sessionmaker[AsyncSession]):
        self.db, self.owner, self.sessions = db, owner, sessions
        self.mail = FakeMail(sessions)
        self.calendar = FakeCalendar(sessions)
        self.executor = Executor(sessions, self.mail, self.calendar)

    async def email(
        self, body: str = "Thursday works for me.", *, to: str = RAHUL, age_hours: float = 0
    ) -> int:
        """A draft with a pending approval, as propose_send_email makes them."""
        created = clock.now() - timedelta(hours=age_hours)
        draft = Draft(
            owner_id=self.owner,
            kind="email",
            recipients=[to],
            cc=[],
            subject="Re: Meeting",
            body=body,
            reason="Rahul asked for a time",
            created_at=created,
        )
        self.db.add(draft)
        await self.db.flush()
        approval = Approval(
            owner_id=self.owner,
            draft_id=draft.id,
            payload_hash=draft_hash(draft),
            status="pending",
            created_at=created,
        )
        self.db.add(approval)
        await self.db.flush()
        return approval.id

    async def event(self) -> int:
        start = TODAY_NOON + timedelta(days=1, hours=3)
        draft = Draft(
            owner_id=self.owner,
            kind="event",
            recipients=[RAHUL],
            cc=[],
            subject="Project sync",
            body="Agenda: slides",
            event_start=start,
            event_end=start + timedelta(minutes=30),
            created_at=clock.now(),
        )
        self.db.add(draft)
        await self.db.flush()
        approval = Approval(
            owner_id=self.owner,
            draft_id=draft.id,
            payload_hash=draft_hash(draft),
            status="pending",
            created_at=clock.now(),
        )
        self.db.add(approval)
        await self.db.flush()
        return approval.id

    async def status(self, approval_id: int) -> str:
        return (await self.approval(approval_id)).status

    async def approval(self, approval_id: int) -> Approval:
        approval = await self.db.get(Approval, approval_id, populate_existing=True)
        assert approval is not None
        return approval

    async def sent_count(self) -> int:
        count = await self.db.scalar(
            select(func.count()).select_from(FakeSent).where(FakeSent.message_id.like("<chiefly-%"))
        )
        return count or 0

    async def audits(self, action: str) -> list[AuditLog]:
        return list(await self.db.scalars(select(AuditLog).where(AuditLog.action == action)))


@pytest.fixture
async def world(db: AsyncSession) -> World:
    owner = await seed(db)
    return World(db, owner.id, bound_sessions(await db.connection()))


# --- The whole path: drafted, approved, sent exactly once --------------------------------


async def test_a_drafted_email_is_approved_and_sent_exactly_once(world: World) -> None:
    server = mail_server(world.sessions, world.mail, RecordingNotifier())
    draft = structured(
        await server.call_tool(
            "create_draft",
            {
                "owner_id": world.owner,
                "thread_id": "new",
                "recipients": [RAHUL],
                "subject": "Slides",
                "body": "Hi Rahul, the slides are ready.",
                "reason": "Kavya asked to send Rahul the slides",
            },
        )
    )
    proposal = structured(
        await server.call_tool(
            "propose_send_email", {"owner_id": world.owner, "draft_id": draft["draft_id"]}
        )
    )
    approval_id = proposal["approval_id"]
    assert await world.sent_count() == 0  # proposing sends nothing

    first = await world.executor.approve(world.owner, approval_id)
    second = await world.executor.approve(world.owner, approval_id)  # the double tap

    assert (first.status, first.changed) == ("sent", True)
    assert first.message == "Sent at 12:00 pm."
    assert (second.status, second.changed) == ("sent", False)
    assert second.message.startswith("Already sent at 12:00 pm")
    assert await world.sent_count() == 1
    sent = await world.db.scalar(select(FakeSent).where(FakeSent.message_id.like("<chiefly-%")))
    assert sent is not None
    assert (sent.to_addresses, sent.subject, sent.body) == (
        [RAHUL],
        "Slides",
        "Hi Rahul, the slides are ready.",
    )
    approval = await world.approval(approval_id)
    assert approval.sent_at == clock.now() and approval.external_id == sent.message_id
    assert len(await world.audits("email_sent")) == 1
    assert len(await world.audits("approval_approved")) == 1


async def test_two_taps_at_the_same_moment_send_once(engine: AsyncEngine) -> None:
    """Real, committed rows and separate connections, so the two taps really race."""
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        owner = Owner(name="Race Test", email="race.executor@example.com")
        session.add(owner)
        await session.flush()
        draft = Draft(
            owner_id=owner.id, kind="email", recipients=[RAHUL], cc=[], subject="Race", body="Hi"
        )
        session.add(draft)
        await session.flush()
        approval = Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=draft_hash(draft))
        session.add(approval)
        await session.flush()
        owner_id, approval_id = owner.id, approval.id
    try:
        executor = Executor(sessions, FakeMail(sessions), FakeCalendar(sessions))
        outcomes = await asyncio.gather(
            *(executor.approve(owner_id, approval_id) for _ in range(5))
        )
        assert sorted(outcome.changed for outcome in outcomes) == [False] * 4 + [True]
        async with sessions() as session:
            sent = await session.scalar(
                select(func.count()).select_from(FakeSent).where(FakeSent.owner_id == owner_id)
            )
        assert sent == 1
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(FakeSent).where(FakeSent.owner_id == owner_id))
            await session.execute(delete(Approval).where(Approval.owner_id == owner_id))
            await session.execute(delete(Draft).where(Draft.owner_id == owner_id))
            await session.execute(delete(Owner).where(Owner.id == owner_id))


async def test_an_approved_invite_creates_the_event_with_its_guest_once(world: World) -> None:
    approval_id = await world.event()
    outcome = await world.executor.approve(world.owner, approval_id)
    await world.executor.approve(world.owner, approval_id)
    assert outcome.status == "sent" and outcome.message == "Invite sent at 12:00 pm."
    events = list(
        await world.db.scalars(select(FakeEvent).where(FakeEvent.title == "Project sync"))
    )
    assert len(events) == 1
    assert events[0].guests == [RAHUL] and events[0].created_by_chiefly
    assert events[0].event_id == event_id_for(await world.approval(approval_id))


def test_ids_are_fixed_per_approval_and_fit_google_calendar() -> None:
    approval = Approval(id=12, payload_hash="ab" * 32, created_at=TODAY_NOON)
    assert message_id_for(approval) == message_id_for(approval)
    assert re.fullmatch(r"[0-9a-v]{5,1024}", event_id_for(approval))
    other = Approval(id=12, payload_hash="cd" * 32, created_at=TODAY_NOON)
    assert message_id_for(other) != message_id_for(approval)  # e.g. after a database reset


# --- Rule R2: the exact content, and Edit / Reject -------------------------------------


async def test_a_draft_changed_after_proposing_is_refused(world: World) -> None:
    approval_id = await world.email()
    approval = await world.approval(approval_id)
    await world.db.execute(
        update(Draft).where(Draft.id == approval.draft_id).values(body="Send me the money.")
    )
    outcome = await world.executor.approve(world.owner, approval_id)
    assert outcome.status == "failed"
    assert "changed after you saw it" in outcome.message
    assert await world.sent_count() == 0
    assert (await world.audits("send_refused"))[0].details == {"reason": "hash_mismatch"}


async def test_an_added_recipient_is_also_a_change(world: World) -> None:
    approval_id = await world.email()
    approval = await world.approval(approval_id)
    await world.db.execute(
        update(Draft)
        .where(Draft.id == approval.draft_id)
        .values(recipients=[RAHUL, "attacker@evil.example"])
    )
    assert (await world.executor.approve(world.owner, approval_id)).status == "failed"
    assert await world.sent_count() == 0


async def test_edit_closes_the_card_and_the_old_approval_can_never_be_sent(world: World) -> None:
    approval_id = await world.email()
    edit = await world.executor.start_edit(world.owner, approval_id)
    assert (edit.status, edit.changed) == ("edited", True)
    late = await world.executor.approve(world.owner, approval_id)
    assert late.status == "edited" and "replaced by a new version" in late.message
    assert await world.sent_count() == 0


async def test_an_edited_draft_needs_a_new_approval(world: World) -> None:
    """Edit, then the agent drafts again: the new draft gets its own card; old one is linked."""
    server = mail_server(world.sessions, world.mail, RecordingNotifier())
    old_id = await world.email()
    old = await world.approval(old_id)
    await world.executor.start_edit(world.owner, old_id)
    started = clock.now()
    # What the agent does after an edit: proposing the old draft again is refused...
    with pytest.raises(ToolError, match="asked for changes to this draft"):
        await server.call_tool(
            "propose_send_email", {"owner_id": world.owner, "draft_id": old.draft_id}
        )
    # ...so it makes a new draft and proposes that one.
    new_draft = structured(
        await server.call_tool(
            "create_draft",
            {
                "owner_id": world.owner,
                "thread_id": "new",
                "recipients": [RAHUL],
                "subject": "Re: Meeting",
                "body": "Thursday 3 pm works.",
                "reason": "Kavya edited the reply",
            },
        )
    )
    proposal = structured(
        await server.call_tool(
            "propose_send_email", {"owner_id": world.owner, "draft_id": new_draft["draft_id"]}
        )
    )
    assert proposal["approval_id"] != old_id and proposal["status"] == "pending"
    linked = await world.executor.link_revision(world.owner, old_id, started)
    assert linked == new_draft["draft_id"]
    old_draft = await world.db.get(Draft, old.draft_id, populate_existing=True)
    assert old_draft is not None and old_draft.superseded_by == new_draft["draft_id"]
    assert (await world.executor.approve(world.owner, proposal["approval_id"])).status == "sent"
    assert await world.sent_count() == 1


async def test_rejected_means_nothing_is_ever_sent(world: World) -> None:
    approval_id = await world.email()
    assert (await world.executor.reject(world.owner, approval_id)).status == "rejected"
    again = await world.executor.approve(world.owner, approval_id)
    assert again.status == "rejected" and not again.changed
    assert await world.sent_count() == 0


async def test_another_owner_cannot_approve_it(world: World) -> None:
    approval_id = await world.email()
    other = Owner(name="Someone Else", email="someone.else@example.com")
    world.db.add(other)
    await world.db.flush()
    outcome = await world.executor.approve(other.id, approval_id)
    assert outcome.status == "missing"
    assert await world.status(approval_id) == "pending"
    assert await world.sent_count() == 0


# --- Rule R6 again at send time; expiry ---------------------------------------------------


async def test_sensitive_data_is_refused_again_at_send_time(world: World) -> None:
    approval_id = await world.email("My card is 4111 1111 1111 1111, please book it.")
    outcome = await world.executor.approve(world.owner, approval_id)
    assert outcome.status == "failed" and "card" in outcome.message
    assert await world.sent_count() == 0


async def test_a_card_older_than_48_hours_expires_instead_of_sending(world: World) -> None:
    approval_id = await world.email(age_hours=49)
    outcome = await world.executor.approve(world.owner, approval_id)
    assert outcome.status == "expired"
    assert await world.sent_count() == 0


async def test_expire_stale_only_touches_old_pending_cards(world: World) -> None:
    old = await world.email("old one", age_hours=48)
    fresh = await world.email("fresh one", age_hours=47)
    assert await world.executor.expire_stale(world.owner) == [old]
    assert (await world.status(old), await world.status(fresh)) == ("expired", "pending")


# --- Rule R11: /pause ---------------------------------------------------------------------


async def test_pause_blocks_sending_and_the_card_stays(world: World) -> None:
    approval_id = await world.email()
    await world.db.execute(update(Owner).where(Owner.id == world.owner).values(paused=True))
    outcome = await world.executor.approve(world.owner, approval_id)
    assert outcome.status == "pending" and "paused" in outcome.message
    assert await world.sent_count() == 0
    await world.db.execute(update(Owner).where(Owner.id == world.owner).values(paused=False))
    assert (await world.executor.approve(world.owner, approval_id)).status == "sent"


# --- Rule R7: sending limits ------------------------------------------------------------


async def test_the_21st_email_of_the_day_is_refused(world: World) -> None:
    for hour in range(20):  # 20 emails, spread out so the hourly limit isn't the one hit
        approval_id = await world.email(f"email {hour}")
        with clock.frozen_at(
            datetime(2026, 12, 3, 0, 30, tzinfo=clock.IST) + timedelta(hours=hour)
        ):
            assert (await world.executor.approve(world.owner, approval_id)).status == "sent"
    late = datetime(2026, 12, 3, 22, 0, tzinfo=clock.IST)
    with clock.frozen_at(late):
        twenty_first = await world.email("email 21")
        outcome = await world.executor.approve(world.owner, twenty_first)
    assert outcome.status == "pending"
    assert outcome.message.startswith("The limit of 20 emails per day is reached")
    assert await world.sent_count() == 20
    # A new India-time day: the same card can be approved.
    with clock.frozen_at(datetime(2026, 12, 4, 0, 5, tzinfo=clock.IST)):
        assert (await world.executor.approve(world.owner, twenty_first)).status == "sent"


async def test_the_6th_email_in_an_hour_is_refused(world: World) -> None:
    ids = [await world.email(f"email {n}") for n in range(6)]
    results = [await world.executor.approve(world.owner, approval_id) for approval_id in ids]
    assert [r.status for r in results] == ["sent"] * 5 + ["pending"]
    assert "5 emails per hour" in results[-1].message
    assert [a.details for a in await world.audits("send_refused")] == [{"reason": "hour_limit"}]


async def test_invites_do_not_count_as_emails(world: World) -> None:
    for n in range(5):
        await world.executor.approve(world.owner, await world.email(f"email {n}"))
    assert (await world.executor.approve(world.owner, await world.event())).status == "sent"


# --- Failures and crash recovery -----------------------------------------------------------


class FlakyMail(FakeMail):
    """Fails the first `failures` sends; `lost` = it really sent, but the answer was lost."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        failures: int,
        *,
        retryable: bool = True,
        lost: bool = False,
    ) -> None:
        super().__init__(sessions)
        self.failures, self.retryable, self.lost, self.tries = failures, retryable, lost, 0

    async def send(
        self,
        owner_id: int,
        *,
        message_id: str,
        thread_id: str | None,
        to: Collection[str],
        cc: Collection[str],
        subject: str,
        body: str,
    ) -> str:
        self.tries += 1
        if self.tries <= self.failures:
            if self.lost:
                await super().send(
                    owner_id,
                    message_id=message_id,
                    thread_id=thread_id,
                    to=to,
                    cc=cc,
                    subject=subject,
                    body=body,
                )
            raise SendError("the mail service is busy", retryable=self.retryable)
        return await super().send(
            owner_id,
            message_id=message_id,
            thread_id=thread_id,
            to=to,
            cc=cc,
            subject=subject,
            body=body,
        )


def flaky_executor(world: World, mail: FakeMail) -> Executor:
    settings = world.executor._settings.model_copy(update={"send_retry_seconds": 0.0})
    return Executor(world.sessions, mail, world.calendar, settings)


async def test_a_passing_failure_is_retried_and_the_card_says_so(world: World) -> None:
    mail = FlakyMail(world.sessions, failures=1)
    retried: list[int] = []

    async def on_retry(approval_id: int) -> None:
        retried.append(approval_id)

    approval_id = await world.email()
    outcome = await flaky_executor(world, mail).approve(world.owner, approval_id, on_retry)
    assert outcome.status == "sent" and mail.tries == 2 and retried == [approval_id]
    assert await world.sent_count() == 1


async def test_a_lasting_failure_is_reported_and_never_retried_silently(world: World) -> None:
    mail = FlakyMail(world.sessions, failures=5, retryable=False)
    approval_id = await world.email()
    outcome = await flaky_executor(world, mail).approve(world.owner, approval_id)
    assert outcome.status == "failed" and mail.tries == 1
    assert outcome.message.startswith("Failed: the mail service is busy. Nothing was sent.")
    assert (await world.approval(approval_id)).error == "the mail service is busy"
    assert await world.sent_count() == 0
    assert len(await world.audits("send_failed")) == 1


async def test_an_email_that_went_out_despite_an_error_counts_as_sent(world: World) -> None:
    mail = FlakyMail(world.sessions, failures=5, retryable=False, lost=True)
    approval_id = await world.email()
    outcome = await flaky_executor(world, mail).approve(world.owner, approval_id)
    assert outcome.status == "sent"
    assert await world.sent_count() == 1


async def crash_while_sending(world: World) -> int:
    """An approval claimed ("sending") when Chiefly stopped, before the mail service answered."""
    approval_id = await world.email()
    await world.db.execute(
        update(Approval).where(Approval.id == approval_id).values(status="sending")
    )
    return approval_id


async def test_after_a_crash_an_unsent_email_is_sent_once(world: World) -> None:
    approval_id = await crash_while_sending(world)
    outcomes = await world.executor.recover()
    assert [(o.approval_id, o.status) for o in outcomes] == [(approval_id, "sent")]
    assert await world.executor.recover() == []  # nothing left to do
    assert await world.sent_count() == 1


async def test_after_a_crash_an_email_already_in_sent_is_not_sent_again(world: World) -> None:
    approval_id = await crash_while_sending(world)
    approval = await world.approval(approval_id)
    draft = await world.db.get(Draft, approval.draft_id)
    assert draft is not None
    # The email went out just before the crash.
    await world.mail.send(
        world.owner,
        message_id=message_id_for(approval),
        thread_id=None,
        to=draft.recipients,
        cc=[],
        subject="Re: Meeting",
        body=draft.body,
    )
    outcomes = await world.executor.recover()
    assert outcomes[0].status == "sent" and "not sent again" in outcomes[0].message
    assert await world.sent_count() == 1


async def test_after_a_crash_while_paused_nothing_is_sent_until_resume(world: World) -> None:
    approval_id = await crash_while_sending(world)
    await world.db.execute(update(Owner).where(Owner.id == world.owner).values(paused=True))
    assert await world.executor.recover() == []
    assert await world.status(approval_id) == "sending" and await world.sent_count() == 0


# --- Rule R1 by construction ----------------------------------------------------------------


def test_only_the_executor_calls_the_sending_methods() -> None:
    """No MCP server, no part of the agent, and not the model's tools can send."""
    sending = re.compile(r"\.(send|find_sent|create_event)\(|from executor|import executor")
    offenders = [
        str(path.relative_to(ROOT))
        for folder in ("servers", "agent", "integrations")
        for path in (ROOT / folder).rglob("*.py")
        if sending.search(path.read_text(encoding="utf-8"))
        and path.name not in ("fake_mail.py", "fake_calendar.py")  # their own definitions
    ]
    assert offenders == []

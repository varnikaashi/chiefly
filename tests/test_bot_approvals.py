"""Tests for approval cards in Telegram: the card, the buttons, /pause, /resume, /pending."""

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.loop import AgentReply
from bot.cards import EDIT_PROMPT, REASON_PROMPT, load_card, render, unsent_cards
from bot.handlers import Bot
from bot.text import TELEGRAM_MAX_CHARS, visible_length
from core import clock
from db.models import Approval, AuditLog, Draft, FakeSent, Owner
from db.seed import seed
from executor.executor import Executor, draft_hash
from integrations.fake_calendar import FakeCalendar
from integrations.fake_mail import FakeMail
from tests.mcp_helpers import bound_sessions

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)
OWNER_CHAT = 111_222_333
STRANGER_CHAT = 999_888_777
RAHUL = "rahul.verma@example.com"


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


class Harness:
    def __init__(self, db: AsyncSession, owner: int) -> None:
        self.db, self.owner = db, owner
        self.asked: list[str] = []
        self.remembered: list[str] = []
        self.bot: Bot

    async def email(
        self,
        *,
        body: str = "Thursday works.",
        age_hours: float = 0,
        new: list[str] | None = None,
        forward: bool = False,
        to: list[str] | None = None,
    ) -> int:
        created = clock.now() - timedelta(hours=age_hours)
        draft = Draft(
            owner_id=self.owner,
            kind="email",
            recipients=to or [RAHUL],
            cc=[],
            subject="Re: <Meeting>",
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
            new_recipients=new or [],
            forward=forward,
            created_at=created,
        )
        self.db.add(approval)
        await self.db.flush()
        return approval.id

    async def approval(self, approval_id: int) -> Approval:
        approval = await self.db.get(Approval, approval_id, populate_existing=True)
        assert approval is not None
        return approval

    async def sent(self) -> int:
        return (
            await self.db.scalar(
                select(func.count())
                .select_from(FakeSent)
                .where(FakeSent.message_id.like("<chiefly-%"))
            )
            or 0
        )

    async def audits(self, action: str) -> list[AuditLog]:
        return list(await self.db.scalars(select(AuditLog).where(AuditLog.action == action)))


@pytest.fixture
async def h(db: AsyncSession) -> Harness:
    owner = await seed(db)
    owner.telegram_chat_id = OWNER_CHAT
    await db.flush()
    harness = Harness(db, owner.id)
    sessions = bound_sessions(await db.connection())
    executor = Executor(sessions, FakeMail(sessions), FakeCalendar(sessions))

    async def agent(owner_id: int, text: str) -> AgentReply:
        harness.asked.append(text)
        if "I tapped Edit" in text:  # what the real agent does: a new draft and approval
            draft = Draft(
                owner_id=owner_id,
                kind="email",
                recipients=[RAHUL],
                cc=[],
                subject="Re: Meeting",
                body="Thursday 3 pm works.",
                created_at=clock.now(),
            )
            db.add(draft)
            await db.flush()
            db.add(
                Approval(
                    owner_id=owner_id,
                    draft_id=draft.id,
                    payload_hash=draft_hash(draft),
                    created_at=clock.now(),
                )
            )
            await db.flush()
            return AgentReply("Done: the new card is waiting.", "answered")
        return AgentReply("ok", "answered")

    async def remember(owner_id: int, text: str) -> tuple[bool, str]:
        harness.remembered.append(text)
        return True, "Saved."

    harness.bot = Bot(sessions, agent, executor, remember)
    return harness


# --- The card -----------------------------------------------------------------------------


async def test_card_shows_exactly_what_will_be_sent(h: Harness) -> None:
    approval_id = await h.email(
        new=["new.person@example.org"], forward=True, to=[RAHUL, "new.person@example.org"]
    )
    card = await load_card(h.db, approval_id, 48)
    assert card is not None and card.chat_id == OWNER_CHAT and card.buttons
    assert f"📧 <b>Email for your approval</b> (#{approval_id})" in card.text
    assert "new.person@example.org 🔴 <b>NEW RECIPIENT</b>" in card.text  # rule R3
    assert f"{RAHUL} 🔴" not in card.text  # a saved contact is not flagged
    assert "↪️ <b>FORWARD</b>" in card.text  # rule R4
    assert "<b>Subject:</b> Re: &lt;Meeting&gt;" in card.text  # outside text is escaped
    assert "<b>Why:</b> Rahul asked for a time" in card.text
    assert card.text.endswith("Thursday works.")  # the full body, no state line yet
    assert card.before == []


async def test_a_long_body_comes_in_full_just_before_the_card(h: Harness) -> None:
    body = "\n".join(f"Paragraph {n}: " + "words " * 60 for n in range(40))  # ~15,000 chars
    card = await load_card(h.db, await h.email(body=body), 48)
    assert card is not None
    assert "\n".join(card.before) == body  # every word is shown
    assert all(len(part) <= TELEGRAM_MAX_CHARS for part in card.before)
    assert visible_length(card.text) <= TELEGRAM_MAX_CHARS
    assert f"in the {len(card.before)} message(s) just above this card" in card.text


@pytest.mark.parametrize(
    ("status", "line"),
    [
        ("sent", "✅ <b>Sent at 12:00 pm</b>"),
        ("rejected", "❌ <b>Rejected.</b> Nothing was sent."),
        ("edited", "✏️ <b>Replaced by a new version.</b>"),
        ("expired", "⌛ <b>Expired</b> (no answer within 48 hours)."),
        ("failed", "⚠️ <b>Failed: boom.</b> Nothing was sent."),
    ],
)
def test_a_decided_card_shows_its_state_and_loses_its_buttons(status: str, line: str) -> None:
    approval = Approval(
        id=1, status=status, new_recipients=[], forward=False, sent_at=TODAY_NOON, error="boom"
    )
    draft = Draft(kind="email", recipients=[RAHUL], cc=[], subject="Hi", body="Hello")
    card = render(approval, draft, OWNER_CHAT, 48)
    assert line in card.text and not card.buttons


async def test_unsent_cards_are_the_queue(h: Harness) -> None:
    first, second = await h.email(), await h.email(body="other")
    assert await unsent_cards(h.db) == [first, second]
    (await h.approval(first)).telegram_message_id = 42
    await h.db.flush()
    assert await unsent_cards(h.db) == [second]


# --- Buttons --------------------------------------------------------------------------------


async def test_approve_sends_once_even_when_tapped_twice(h: Harness) -> None:
    approval_id = await h.email()
    first = await h.bot.tap(OWNER_CHAT, f"approve:{approval_id}")
    second = await h.bot.tap(OWNER_CHAT, f"approve:{approval_id}")
    assert first is not None and first.toast == "Sent at 12:00 pm." and first.text is None
    assert first.refresh == [approval_id]
    assert second is not None and second.text is not None
    assert second.text.startswith("Already sent at 12:00 pm")
    assert await h.sent() == 1


async def test_only_the_linked_chat_can_press_buttons(h: Harness) -> None:
    approval_id = await h.email()
    assert await h.bot.tap(STRANGER_CHAT, f"approve:{approval_id}") is None
    assert (await h.approval(approval_id)).status == "pending"
    assert await h.sent() == 0
    entries = await h.audits("telegram_ignored")
    assert [e.details["kind"] for e in entries] == ["button"]


async def test_a_made_up_button_does_nothing(h: Harness) -> None:
    approval_id = await h.email()
    reply = await h.bot.tap(OWNER_CHAT, f"approve:{approval_id};drop table")
    assert reply is not None and reply.toast == "That button no longer works."
    assert (await h.approval(approval_id)).status == "pending"


async def test_reject_then_the_reason_is_remembered(h: Harness) -> None:
    approval_id = await h.email()
    reply = await h.bot.tap(OWNER_CHAT, f"reject:{approval_id}")
    assert reply is not None and reply.prompt == REASON_PROMPT.format(id=approval_id)
    assert (await h.approval(approval_id)).status == "rejected"
    answer = await h.bot.reply_to(OWNER_CHAT, reply.prompt, "Too formal for Rahul")
    assert answer is not None and answer.text == "Thanks, I'll keep that in mind for future drafts."
    assert h.remembered == ["When I rejected a drafted email, my reason was: Too formal for Rahul"]
    assert await h.sent() == 0


async def test_edit_makes_a_new_card_and_the_old_one_is_dead(h: Harness) -> None:
    old_id = await h.email()
    reply = await h.bot.tap(OWNER_CHAT, f"edit:{old_id}")
    assert reply is not None and reply.prompt == EDIT_PROMPT.format(id=old_id)
    assert (await h.approval(old_id)).status == "edited"

    answer = await h.bot.reply_to(OWNER_CHAT, reply.prompt, "say 3 pm")
    assert answer is not None and answer.text == "Done: the new card is waiting."
    request = h.asked[-1]
    assert f"I tapped Edit on approval #{old_id}" in request
    assert "My changes: say 3 pm" in request
    assert '<untrusted_data source="draft">Thursday works.</untrusted_data>' in request
    old = await h.approval(old_id)
    old_draft = await h.db.get(Draft, old.draft_id, populate_existing=True)
    assert old_draft is not None and old_draft.superseded_by is not None
    new = await h.db.scalar(select(Approval).where(Approval.draft_id == old_draft.superseded_by))
    assert new is not None and new.status == "pending"
    assert new.id in await unsent_cards(h.db)  # its card goes out next

    late = await h.bot.tap(OWNER_CHAT, f"approve:{old_id}")
    assert late is not None and late.text is not None and "replaced" in late.text
    assert await h.sent() == 0
    # Replying to the same question again does not make yet another draft.
    again = await h.bot.reply_to(OWNER_CHAT, reply.prompt, "say 4 pm")
    assert again is not None and again.text is not None and "already dealt with" in again.text


async def test_a_reply_to_any_other_message_is_normal_chat(h: Harness) -> None:
    answer = await h.bot.reply_to(OWNER_CHAT, "Here are your tasks...", "and tomorrow?")
    assert answer is not None and answer.text == "ok" and h.asked == ["and tomorrow?"]


# --- /pause, /resume, /pending ---------------------------------------------------------------


async def test_pause_blocks_sending_until_resume(h: Harness) -> None:
    approval_id = await h.email()
    paused = await h.bot.command(OWNER_CHAT, "pause")
    assert paused is not None and paused.text is not None and paused.text.startswith("Paused.")
    owner = await h.db.get(Owner, h.owner, populate_existing=True)
    assert owner is not None and owner.paused

    tap = await h.bot.tap(OWNER_CHAT, f"approve:{approval_id}")
    assert tap is not None and tap.text is not None and "paused" in tap.text
    assert await h.sent() == 0 and (await h.approval(approval_id)).status == "pending"

    resumed = await h.bot.command(OWNER_CHAT, "resume")
    assert resumed is not None and resumed.text is not None
    assert resumed.text.startswith("Resumed.") and "1 approval(s) are waiting" in resumed.text
    await h.bot.tap(OWNER_CHAT, f"approve:{approval_id}")
    assert await h.sent() == 1
    assert [len(await h.audits(a)) for a in ("paused", "resumed")] == [1, 1]


async def test_pending_lists_waiting_cards_and_expires_old_ones(h: Harness) -> None:
    old = await h.email(age_hours=50)
    fresh = await h.email(body="fresh")
    reply = await h.bot.command(OWNER_CHAT, "pending")
    assert reply is not None and reply.text is not None
    assert reply.cards == [fresh]
    assert reply.text.startswith("1 waiting for your approval:")
    assert f"• #{fresh} email to {RAHUL}: Re: <Meeting>" in reply.text
    assert "1 older card(s) expired after 48 hours" in reply.text
    assert (await h.approval(old)).status == "expired"


async def test_pending_with_nothing_waiting(h: Harness) -> None:
    reply = await h.bot.command(OWNER_CHAT, "pending")
    assert reply is not None and reply.text == "Nothing is waiting for your approval."


async def test_strangers_cannot_pause(h: Harness) -> None:
    assert await h.bot.command(STRANGER_CHAT, "pause") is None
    owner = await h.db.get(Owner, h.owner, populate_existing=True)
    assert owner is not None and not owner.paused


async def test_apostrophes_and_quotes_stay_readable(h: Harness) -> None:
    card = await load_card(h.db, await h.email(body='I\'ll say "yes" & <maybe>'), 48)
    assert card is not None
    assert card.text.endswith('I\'ll say "yes" &amp; &lt;maybe&gt;')


async def test_if_the_model_fails_after_making_the_new_card_the_owner_is_told(
    h: Harness,
) -> None:
    old_id = await h.email()
    await h.bot.tap(OWNER_CHAT, f"edit:{old_id}")
    real_agent = h.bot._agent

    async def busy_after_drafting(owner_id: int, text: str) -> AgentReply:
        await real_agent(owner_id, text)  # makes the new draft and approval
        return AgentReply("I couldn't finish that; try again in a few minutes.", "error")

    h.bot._agent = busy_after_drafting
    answer = await h.bot.reply_to(OWNER_CHAT, EDIT_PROMPT.format(id=old_id), "shorter")
    assert answer is not None and answer.text == "Your revised version is ready: its card is below."

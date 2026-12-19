"""What the bot does with each Telegram update, kept apart from the Telegram library.

Each method takes plain values (chat ID, text, button data) and returns what to
send, or None to stay silent, so the rules can be tested without Telegram:
- a chat that isn't linked gets no reply, and the attempt is audit-logged;
- "/start <token>" links the chat if the token is valid (else silence);
- text from the linked chat goes to the agent loop;
- only the linked chat can press Approve, Edit or Reject (other chats: silence, logged);
- /pause, /resume and /pending control sending (rule R11).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.loop import AgentReply
from bot.access import ignored, link_chat, owner_for_chat
from bot.cards import (
    APPROVE,
    BUTTON_DATA,
    EDIT,
    EDIT_PROMPT,
    EDIT_PROMPT_ID,
    REASON_PROMPT,
    REASON_PROMPT_ID,
)
from bot.text import TELEGRAM_MAX_CHARS, split_for_telegram
from core import clock
from db.models import Approval, AuditLog, Draft, Owner
from executor.executor import Executor, RetryHook
from servers.common import readable_time, wrap_untrusted

__all__ = ["TELEGRAM_MAX_CHARS", "Bot", "Reply", "split_for_telegram"]

# The agent, as the bot sees it: (owner_id, text) -> reply.
AgentHandler = Callable[[int, str], Awaitable[AgentReply]]
# Saving a preference memory: (owner_id, text) -> (saved?, a sentence for the owner).
Remember = Callable[[int, str], Awaitable[tuple[bool, str]]]

NOT_YET = {
    "forget": "a later milestone",
    "followups": "Milestone 8",
    "brief": "Milestone 8",
}
PENDING_LISTED_MAX = 10
TOAST_MAX = 190  # Telegram shows at most 200 characters on a button tap


@dataclass
class Reply:
    """What to send back. Every part is optional."""

    text: str | None = None  # a chat message
    cards: list[int] = field(default_factory=list)  # approval cards to send (again)
    refresh: list[int] = field(default_factory=list)  # existing cards to redraw
    prompt: str | None = None  # a question for the owner to answer with "reply"
    toast: str | None = None  # the short note shown on a button tap


def _toast(text: str) -> str:
    return text if len(text) <= TOAST_MAX else text[: TOAST_MAX - 3] + "..."


def _audit(owner_id: int, action: str) -> AuditLog:
    return AuditLog(
        owner_id=owner_id,
        actor="owner",
        action=action,
        target=None,
        details={"channel": "telegram"},
        created_at=clock.now(),
    )


class Bot:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        agent: AgentHandler,
        executor: Executor | None = None,
        remember: Remember | None = None,
    ) -> None:
        self._sessions = sessions
        self._agent = agent
        self._executor = executor
        self._remember = remember
        # Set by bot.main so the card can show "Retrying..." while the executor retries.
        self.on_retry: RetryHook | None = None

    async def _owner_id(self, chat_id: int, kind: str) -> int | None:
        """The linked owner's ID, or None after logging the ignored update."""
        async with self._sessions() as session, session.begin():
            owner = await owner_for_chat(session, chat_id)
            if owner is None:
                session.add(ignored(chat_id, kind))
                return None
            return owner.id

    def _need_executor(self) -> Executor:
        if self._executor is None:
            raise RuntimeError("The bot was started without the executor.")
        return self._executor

    # --- Linking and chat ---------------------------------------------------------

    async def start(self, chat_id: int, token: str | None) -> str | None:
        if token:
            async with self._sessions() as session, session.begin():
                owner = await link_chat(session, token, chat_id)
                if owner is not None:
                    first = owner.name.split()[0]
                    return (
                        f"Hi {first}! This chat is now linked to Chiefly. Ask me about your "
                        "email, calendar, tasks or contacts, in English or Hinglish. I never "
                        "send anything without your approval."
                    )
                # Wrong, used or expired token: silence, unless this is already the owner.
        owner_id = await self._owner_id(chat_id, "start")
        if owner_id is None:
            return None
        return "Hi! This chat is already linked. What can I do for you?"

    async def text(self, chat_id: int, text: str) -> str | None:
        owner_id = await self._owner_id(chat_id, "message")
        if owner_id is None:
            return None
        return (await self._agent(owner_id, text)).text

    async def other(self, chat_id: int) -> str | None:
        """Photos, voice notes, stickers...: Chiefly reads text only."""
        owner_id = await self._owner_id(chat_id, "other")
        if owner_id is None:
            return None
        return "I can only read text messages for now."

    # --- Commands -----------------------------------------------------------------

    async def command(self, chat_id: int, name: str) -> Reply | None:
        owner_id = await self._owner_id(chat_id, f"command:{name[:30]}")
        if owner_id is None:
            return None
        if name == "pause":
            return await self._pause(owner_id, paused=True)
        if name == "resume":
            return await self._pause(owner_id, paused=False)
        if name == "pending":
            return await self._pending(owner_id)
        if name in NOT_YET:
            return Reply(f"/{name} arrives in {NOT_YET[name]}. For now, just write to me.")
        return Reply("I don't know that command. Just write to me in plain words.")

    async def _pause(self, owner_id: int, *, paused: bool) -> Reply:
        """Rule R11: the switch the agent loop, the executor and (later) the jobs all check."""
        async with self._sessions() as session, session.begin():
            owner = await session.get(Owner, owner_id, with_for_update=True)
            assert owner is not None  # noqa: S101  # the chat is linked to this owner
            was = owner.paused
            owner.paused = paused
            if was != paused:
                session.add(_audit(owner_id, "paused" if paused else "resumed"))
            waiting = len(await self._pending_ids(session, owner_id))
        if paused:
            if was:
                return Reply("Chiefly is already paused. Send /resume to start again.")
            return Reply(
                "Paused. Nothing will be sent and nothing will run until you send /resume. "
                "Approval cards stay, but Approve won't send while I'm paused."
            )
        if not was:
            return Reply("Chiefly isn't paused; everything is running.")
        reply = Reply("Resumed. I'm back to work.")
        if self._executor is not None:
            # Anything a crash left half-sent while paused is finished now (never twice).
            recovered = await self._executor.recover()
            reply.refresh = [outcome.approval_id for outcome in recovered]
        if waiting:
            reply.text = f"{reply.text} {waiting} approval(s) are waiting: /pending shows them."
        return reply

    @staticmethod
    async def _pending_ids(session: AsyncSession, owner_id: int) -> list[int]:
        return list(
            await session.scalars(
                select(Approval.id)
                .where(Approval.owner_id == owner_id, Approval.status == "pending")
                .order_by(Approval.id)
            )
        )

    async def _pending(self, owner_id: int) -> Reply:
        expired = await self._need_executor().expire_stale(owner_id)
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(Approval, Draft)
                    .join(Draft, Draft.id == Approval.draft_id)
                    .where(Approval.owner_id == owner_id, Approval.status == "pending")
                    .order_by(Approval.id)
                    .limit(PENDING_LISTED_MAX)
                )
            ).all()
        notes = []
        if expired:
            notes.append(f"{len(expired)} older card(s) expired after 48 hours; nothing was sent.")
        if not rows:
            return Reply(" ".join([*notes, "Nothing is waiting for your approval."]))
        lines = [f"{len(rows)} waiting for your approval:"]
        for approval, draft in rows:
            if draft.kind == "event" and draft.event_start is not None:
                what = f"invite: {draft.subject}, {readable_time(draft.event_start)}"
            else:
                what = f"email to {', '.join(draft.recipients)}: {draft.subject}"
            lines.append(f"• #{approval.id} {what}")
        lines.append("Their cards follow.")
        lines += notes
        return Reply("\n".join(lines), cards=[approval.id for approval, _ in rows])

    # --- Buttons ------------------------------------------------------------------

    async def tap(self, chat_id: int, data: str) -> Reply | None:
        """Approve, Edit or Reject on a card. Only the linked chat; only its own approvals."""
        owner_id = await self._owner_id(chat_id, "button")
        if owner_id is None:
            return None
        match = BUTTON_DATA.match(data)
        if match is None:
            return Reply(toast="That button no longer works.")
        action, approval_id = match.group(1), int(match.group(2))
        executor = self._need_executor()
        if action == APPROVE:
            outcome = await executor.approve(owner_id, approval_id, self.on_retry)
            if outcome.status == "sent" and outcome.changed:
                return Reply(toast=_toast(outcome.message), refresh=[approval_id])
            # Refused, failed or a repeat tap: say why in the chat, where it stays visible.
            return Reply(text=outcome.message, toast=_toast(outcome.message), refresh=[approval_id])
        if action == EDIT:
            outcome = await executor.start_edit(owner_id, approval_id)
            if not outcome.changed:
                return Reply(text=outcome.message, toast=_toast(outcome.message))
            return Reply(
                toast="Tell me what to change.",
                refresh=[approval_id],
                prompt=EDIT_PROMPT.format(id=approval_id),
            )
        outcome = await executor.reject(owner_id, approval_id)
        if not outcome.changed:
            return Reply(text=outcome.message, toast=_toast(outcome.message))
        return Reply(
            toast="Rejected. Nothing was sent.",
            refresh=[approval_id],
            prompt=REASON_PROMPT.format(id=approval_id),
        )

    # --- Answers to Chiefly's questions (Telegram "reply") --------------------------

    async def reply_to(self, chat_id: int, question: str, text: str) -> Reply | None:
        """The owner replied to one of Chiefly's own messages.

        A reply to "What should change in approval #N?" revises that draft; a reply
        to "Why did you reject approval #N?" is remembered. Anything else is chat.
        """
        edit = EDIT_PROMPT_ID.match(question)
        reason = REASON_PROMPT_ID.match(question)
        if edit is None and reason is None:
            answer = await self.text(chat_id, text)
            return None if answer is None else Reply(answer)
        owner_id = await self._owner_id(chat_id, "reply")
        if owner_id is None:
            return None
        if edit is not None:
            return await self._revise(owner_id, int(edit.group(1)), text)
        assert reason is not None  # noqa: S101
        return await self._save_reason(owner_id, int(reason.group(1)), text)

    async def _approval(self, owner_id: int, approval_id: int) -> tuple[Approval, Draft] | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(Approval, Draft)
                    .join(Draft, Draft.id == Approval.draft_id)
                    .where(Approval.id == approval_id, Approval.owner_id == owner_id)
                )
            ).first()
        return None if row is None else (row[0], row[1])

    async def _revise(self, owner_id: int, approval_id: int, changes: str) -> Reply:
        found = await self._approval(owner_id, approval_id)
        if found is None:
            return Reply("I can't find that approval.")
        approval, draft = found
        if approval.status != "edited" or draft.superseded_by is not None:
            return Reply(
                "That card was already dealt with. Tell me in a normal message what you'd like."
            )
        started = clock.now()
        reply = await self._agent(owner_id, revision_request(approval, draft, changes))
        new_draft = await self._need_executor().link_revision(owner_id, approval_id, started)
        if new_draft is not None and reply.outcome != "answered":
            # The new card was made, then something failed (e.g. a busy AI model).
            return Reply("Your revised version is ready: its card is below.")
        text = reply.text
        if new_draft is None and reply.outcome == "answered":
            text += "\n\n(No new card was made. Tell me what to send and I'll draft it again.)"
        return Reply(text)

    async def _save_reason(self, owner_id: int, approval_id: int, reason: str) -> Reply:
        found = await self._approval(owner_id, approval_id)
        if found is None or found[0].status != "rejected":
            return Reply("I can't find a rejected card with that number.")
        if self._remember is None:
            return Reply("Noted.")
        kind = "meeting invite" if found[1].kind == "event" else "email"
        saved, message = await self._remember(
            owner_id, f"When I rejected a drafted {kind}, my reason was: {reason.strip()}"
        )
        if saved:
            return Reply("Thanks, I'll keep that in mind for future drafts.")
        return Reply(f"I couldn't save that: {message}")


def revision_request(approval: Approval, draft: Draft, changes: str) -> str:
    """What the agent is told when the owner edits a card (their words, plus the draft)."""
    if draft.kind == "event":
        start = draft.event_start.isoformat() if draft.event_start else "?"
        end = draft.event_end.isoformat() if draft.event_end else "?"
        details = (
            f"a meeting invite. Title: {draft.subject}. Start: {start}. End: {end}. "
            f"Guests: {', '.join(draft.recipients)}."
        )
        how = "Call propose_event again with the changed details."
    else:
        details = (
            f"an email. Thread ID: {draft.thread_id or 'new'}. To: {', '.join(draft.recipients)}. "
            f"Cc: {', '.join(draft.cc) or 'nobody'}. Subject: {draft.subject}."
        )
        how = (
            "Make a NEW draft with create_draft (same thread and recipients unless I asked "
            "otherwise), then call propose_send_email with the new draft's ID."
        )
    return (
        f"I tapped Edit on approval #{approval.id} (draft #{draft.id}). That card is closed "
        f"and draft #{draft.id} must not be proposed again.\n"
        f"The draft was {details}\n"
        f"Its text: {wrap_untrusted('draft', draft.body)}\n"
        f"My changes: {changes.strip()}\n"
        f"{how} Then tell me in one line that the new version is waiting for my approval "
        "(never say it was sent)."
    )

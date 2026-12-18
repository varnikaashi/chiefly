"""The executor: the ONLY code that sends an email or invites a guest (rule R1).

It acts only on an approval the owner approved by tapping Approve on its card, and
only on exactly the content they saw (rule R2).

Approve, step by step:
 1. One transaction, with the owner and the approval locked (so a double tap or a
    retry waits, then sees the approval is no longer pending, and sends nothing):
    - the approval must still be pending and younger than 48 hours;
    - Chiefly must not be paused (rule R11): the approval then stays pending;
    - the content's fingerprint is computed again and must match (rule R2);
    - the sensitive-data scan runs again (rule R6);
    - the sending limits must allow one more email (rule R7): otherwise it stays pending;
    then pending -> approved -> sending, with a conditional update.
 2. The mail or calendar service is called, with a message (or event) ID fixed for
    this approval. A passing failure is tried again a couple of times; the card
    shows "Retrying...".
 3. sending -> sent, with the service's ID, in one transaction with the audit entry.
    If it failed, the service is first asked whether the email went out anyway;
    if not, the approval is "failed" with a plain reason, and nothing is retried
    silently.

Crash safety: if Chiefly stops between steps 1 and 3, the approval stays "sending".
On start-up `recover` asks the service whether that message ID (or event ID) exists:
if yes it is marked sent, if no it is sent now. Nothing is ever sent twice.

The executor is not an MCP server and the model cannot reach it.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from core.payload import payload_hash
from core.send_limits import send_limit_reached
from core.sensitive import describe, find_sensitive
from core.settings import Settings, get_settings
from db.models import Approval, AuditLog, Draft, Owner
from integrations.calendar import CalendarProvider
from integrations.errors import NotFoundError, SendError
from integrations.mail import MailProvider

logger = logging.getLogger("chiefly.executor")

# Called before each extra try, so the card can say "Retrying...".
RetryHook = Callable[[int], Awaitable[None]]


@dataclass(frozen=True)
class Outcome:
    """What happened to one approval, for the card and the chat."""

    approval_id: int
    status: str  # the approval's status afterwards ("missing" if there is no such approval)
    message: str  # one plain sentence for the owner
    changed: bool  # False when nothing happened (a repeat tap, a refusal)


def message_id_for(approval: Approval) -> str:
    """The email's Message-ID, the same every time for this approval.

    The fingerprint and creation time make it unique even if the database is reset
    and approval numbers start again. (Checked against Gmail in Milestone 7.)
    """
    stamp = int(approval.created_at.timestamp())
    return f"<chiefly-{approval.id}-{stamp}-{approval.payload_hash[:16]}@chiefly.invalid>"


def event_id_for(approval: Approval) -> str:
    """The event's ID, the same every time for this approval.

    Only digits and the letters a to v, as Google Calendar requires for event IDs.
    """
    return f"{approval.id:08d}{int(approval.created_at.timestamp()):x}{approval.payload_hash[:20]}"


def draft_hash(draft: Draft) -> str:
    """The fingerprint of the draft as it is now (compared with the one approved)."""
    return payload_hash(
        kind=draft.kind,
        recipients=draft.recipients,
        cc=draft.cc,
        subject=draft.subject,
        body=draft.body,
        thread_id=draft.thread_id,
        event_start=draft.event_start,
        event_end=draft.event_end,
    )


def entry(owner_id: int, actor: str, action: str, approval_id: int, **details: object) -> AuditLog:
    return AuditLog(
        owner_id=owner_id,
        actor=actor,
        action=action,
        target=f"approval:{approval_id}",
        details=details,
        created_at=clock.now(),
    )


def short_time(moment: datetime) -> str:
    """'10:42 am' in India time."""
    local = moment.astimezone(clock.IST)
    return f"{local:%I:%M}".lstrip("0") + (" am" if local.hour < 12 else " pm")


ALREADY = {
    "approved": "This is already being sent.",
    "sending": "This is already being sent.",
    "edited": "This card was replaced by a new version, so it can't be approved.",
    "rejected": "You rejected this one, so nothing was sent.",
    "expired": "This card expired, so nothing was sent. Ask me to draft it again if you like.",
    "failed": "Sending this one failed earlier. Ask me to propose it again if you like.",
}


def already(approval: Approval) -> Outcome:
    if approval.status == "sent" and approval.sent_at is not None:
        text = f"Already sent at {short_time(approval.sent_at)}. Nothing was sent twice."
    else:
        text = ALREADY.get(approval.status, "This approval can't be changed now.")
    return Outcome(approval.id, approval.status, text, changed=False)


class Executor:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        mail: MailProvider,
        calendar: CalendarProvider,
        settings: Settings | None = None,
    ) -> None:
        self._sessions = sessions
        self._mail = mail
        self._calendar = calendar
        self._settings = settings or get_settings()

    # --- Approve -----------------------------------------------------------------

    async def approve(
        self, owner_id: int, approval_id: int, on_retry: RetryHook | None = None
    ) -> Outcome:
        async with self._sessions() as session, session.begin():
            outcome = await self._claim(session, owner_id, approval_id)
        if outcome is not None:
            return outcome
        return await self._deliver(owner_id, approval_id, on_retry)

    async def _claim(
        self, session: AsyncSession, owner_id: int, approval_id: int
    ) -> Outcome | None:
        """Step 1. None means: claimed, now "sending". Otherwise why nothing will be sent."""
        # Lock the owner first: approvals of one owner are claimed one at a time, so
        # the sending limits are counted correctly even for two quick taps.
        owner = await session.scalar(select(Owner).where(Owner.id == owner_id).with_for_update())
        approval = await session.scalar(
            select(Approval)
            .where(Approval.id == approval_id, Approval.owner_id == owner_id)
            .with_for_update()
        )
        if owner is None or approval is None:
            return Outcome(approval_id, "missing", "I can't find that approval.", changed=False)
        if approval.status != "pending":
            return already(approval)
        draft = await session.get(Draft, approval.draft_id)
        assert draft is not None  # noqa: S101  # enforced by a foreign key
        now = clock.now()

        if now - approval.created_at >= timedelta(hours=self._settings.approval_expiry_hours):
            await self._finish(session, approval, "expired", now)
            session.add(entry(owner_id, "executor", "approval_expired", approval.id))
            return Outcome(
                approval.id,
                "expired",
                f"This card is older than {self._settings.approval_expiry_hours} hours, so it "
                "expired and nothing was sent. Ask me to draft it again if you like.",
                changed=True,
            )
        if owner.paused:  # rule R11: stays pending
            session.add(entry(owner_id, "executor", "send_refused", approval.id, reason="paused"))
            return Outcome(
                approval.id,
                "pending",
                "Chiefly is paused, so nothing was sent. Send /resume, then tap Approve again.",
                changed=False,
            )
        if draft_hash(draft) != approval.payload_hash:  # rule R2
            changed = "the content changed after it was proposed"
            await self._finish(session, approval, "failed", now, changed)
            session.add(
                entry(owner_id, "executor", "send_refused", approval.id, reason="hash_mismatch")
            )
            return Outcome(
                approval.id,
                "failed",
                "The draft changed after you saw it, so nothing was sent. Ask me for a new card.",
                changed=True,
            )
        kinds = find_sensitive(f"{draft.subject or ''}\n{draft.body}")
        if kinds:  # rule R6, checked again
            await self._finish(session, approval, "failed", now, f"it contains {describe(kinds)}")
            session.add(
                entry(owner_id, "executor", "send_refused", approval.id, reason="sensitive")
            )
            return Outcome(
                approval.id,
                "failed",
                f"It contains {describe(kinds)}, so nothing was sent.",
                changed=True,
            )
        if draft.kind == "post":
            return Outcome(
                approval.id,
                "pending",
                "LinkedIn posting isn't built yet, so nothing was posted.",
                changed=False,
            )
        if draft.kind == "email":
            reached = await send_limit_reached(session, owner_id, self._settings)  # rule R7
            if reached is not None:
                period, limit = reached
                session.add(
                    entry(
                        owner_id, "executor", "send_refused", approval.id, reason=f"{period}_limit"
                    )
                )
                when = "tomorrow" if period == "day" else "in an hour"
                return Outcome(
                    approval.id,
                    "pending",
                    f"The limit of {limit} emails per {period} is reached, so nothing was sent. "
                    f"The card stays here: tap Approve again {when}.",
                    changed=False,
                )

        # pending -> approved -> sending. The WHERE on status is the final guard
        # against sending twice (the row lock above already makes taps wait).
        claimed = await session.execute(
            update(Approval)
            .where(Approval.id == approval.id, Approval.status == "pending")
            .values(status="approved", decided_at=now)
            .returning(Approval.id)
        )
        if claimed.first() is None:
            return already(approval)
        await session.execute(
            update(Approval)
            .where(Approval.id == approval.id, Approval.status == "approved")
            .values(status="sending")
        )
        session.add(entry(owner_id, "owner", "approval_approved", approval.id, kind=draft.kind))
        return None

    async def _deliver(
        self, owner_id: int, approval_id: int, on_retry: RetryHook | None
    ) -> Outcome:
        """Steps 2 and 3, for an approval that is "sending"."""
        async with self._sessions() as session:
            approval = await session.get(Approval, approval_id)
            assert approval is not None  # noqa: S101
            draft = await session.get(Draft, approval.draft_id)
            assert draft is not None  # noqa: S101
        attempts = 1 + self._settings.send_retries
        wait = self._settings.send_retry_seconds
        external: str | None = None
        problem = "the service gave an error"
        for attempt in range(1, attempts + 1):
            try:
                external = await self._send(owner_id, approval, draft)
                break
            except SendError as error:
                problem = str(error)
                logger.warning(
                    "Approval #%d: try %d of %d failed (%s).",
                    approval_id,
                    attempt,
                    attempts,
                    "passing" if error.retryable else "lasting",
                )
                if not error.retryable or attempt == attempts:
                    break
            except Exception as error:  # an unexpected bug: never retried blindly
                problem = f"an unexpected error ({type(error).__name__})"
                logger.exception("Approval #%d: sending failed.", approval_id)
                break
            if on_retry is not None:
                await on_retry(approval_id)
            await asyncio.sleep(wait)
            wait *= 2
        if external is None:
            # Did it go out anyway (e.g. the answer was lost on the way back)?
            external = await self._find(owner_id, approval, draft)
        if external is None:
            return await self._fail(owner_id, approval_id, problem)
        return await self._sent(owner_id, approval_id, external, draft.kind)

    async def _send(self, owner_id: int, approval: Approval, draft: Draft) -> str:
        if draft.kind == "email":
            return await self._mail.send(
                owner_id,
                message_id=message_id_for(approval),
                thread_id=draft.thread_id,
                to=draft.recipients,
                cc=draft.cc,
                subject=draft.subject or "",
                body=draft.body,
            )
        assert draft.event_start is not None and draft.event_end is not None  # noqa: S101
        event = await self._calendar.create_event(
            owner_id,
            event_id=event_id_for(approval),
            title=draft.subject or "Meeting",
            description=draft.body or None,
            start=draft.event_start,
            end=draft.event_end,
            guests=tuple(draft.recipients),
        )
        return event.event_id

    async def _find(self, owner_id: int, approval: Approval, draft: Draft) -> str | None:
        """The service's ID if this approval's email or event already exists."""
        try:
            if draft.kind == "email":
                return await self._mail.find_sent(owner_id, message_id_for(approval))
            event = await self._calendar.get_event(owner_id, event_id_for(approval))
            return event.event_id
        except NotFoundError:
            return None

    async def _sent(self, owner_id: int, approval_id: int, external: str, kind: str) -> Outcome:
        now = clock.now()
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(Approval)
                .where(Approval.id == approval_id, Approval.status == "sending")
                .values(status="sent", sent_at=now, external_id=external[:200], error=None)
            )
            session.add(entry(owner_id, "executor", f"{kind}_sent", approval_id))
        done = "Sent" if kind == "email" else "Invite sent"
        return Outcome(approval_id, "sent", f"{done} at {short_time(now)}.", changed=True)

    async def _fail(self, owner_id: int, approval_id: int, problem: str) -> Outcome:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(Approval)
                .where(Approval.id == approval_id, Approval.status == "sending")
                .values(status="failed", error=problem[:300])
            )
            session.add(entry(owner_id, "executor", "send_failed", approval_id))
        return Outcome(
            approval_id,
            "failed",
            f"Failed: {problem}. Nothing was sent. Ask me to propose it again when you like.",
            changed=True,
        )

    # --- Reject and Edit -----------------------------------------------------------

    async def reject(self, owner_id: int, approval_id: int) -> Outcome:
        return await self._decide(owner_id, approval_id, "rejected", "Rejected. Nothing was sent.")

    async def start_edit(self, owner_id: int, approval_id: int) -> Outcome:
        """The old card stops working at once; the revised draft gets a new approval."""
        return await self._decide(
            owner_id,
            approval_id,
            "edited",
            "This card is closed. The new version will come as a new card.",
        )

    async def _decide(self, owner_id: int, approval_id: int, status: str, text: str) -> Outcome:
        now = clock.now()
        async with self._sessions() as session, session.begin():
            approval = await session.scalar(
                select(Approval)
                .where(Approval.id == approval_id, Approval.owner_id == owner_id)
                .with_for_update()
            )
            if approval is None:
                return Outcome(approval_id, "missing", "I can't find that approval.", False)
            if approval.status != "pending":
                return already(approval)
            await self._finish(session, approval, status, now)
            session.add(entry(owner_id, "owner", f"approval_{status}", approval_id))
        return Outcome(approval_id, status, text, changed=True)

    async def link_revision(self, owner_id: int, approval_id: int, since: datetime) -> int | None:
        """After an edit: point the old draft at the newest draft made since `since`.

        Returns the new draft's ID, or None if the model made no new draft.
        """
        async with self._sessions() as session, session.begin():
            approval = await session.scalar(
                select(Approval).where(Approval.id == approval_id, Approval.owner_id == owner_id)
            )
            if approval is None:
                return None
            old = await session.get(Draft, approval.draft_id, with_for_update=True)
            if old is None or old.superseded_by is not None:
                return None
            newest = await session.scalar(
                select(Draft)
                .where(
                    Draft.owner_id == owner_id,
                    Draft.kind == old.kind,
                    Draft.id > old.id,
                    Draft.created_at >= since,
                )
                .order_by(Draft.id.desc())
                .limit(1)
            )
            if newest is None:
                return None
            old.superseded_by = newest.id
            session.add(
                entry(owner_id, "agent", "draft_revised", approval_id, new_draft_id=newest.id)
            )
            return newest.id

    # --- Expiry and crash recovery -------------------------------------------------

    async def expire_stale(self, owner_id: int) -> list[int]:
        """Pending approvals older than 48 hours become "expired" (IDs returned)."""
        cutoff = clock.now() - timedelta(hours=self._settings.approval_expiry_hours)
        async with self._sessions() as session, session.begin():
            rows = await session.execute(
                update(Approval)
                .where(
                    Approval.owner_id == owner_id,
                    Approval.status == "pending",
                    Approval.created_at <= cutoff,
                )
                .values(status="expired", decided_at=clock.now())
                .returning(Approval.id)
            )
            expired = [row[0] for row in rows]
            for approval_id in expired:
                session.add(entry(owner_id, "executor", "approval_expired", approval_id))
        return expired

    async def recover(self) -> list[Outcome]:
        """On start-up: finish every approval left "sending" by a crash, never twice."""
        async with self._sessions() as session:
            stuck = (
                await session.execute(
                    select(Approval, Owner.paused)
                    .join(Owner, Owner.id == Approval.owner_id)
                    .where(Approval.status == "sending")
                    .order_by(Approval.id)
                )
            ).all()
        outcomes = []
        for approval, paused in stuck:
            async with self._sessions() as session:
                draft = await session.get(Draft, approval.draft_id)
            assert draft is not None  # noqa: S101
            found = await self._find(approval.owner_id, approval, draft)
            if found is not None:
                outcome = await self._sent(approval.owner_id, approval.id, found, draft.kind)
                outcomes.append(
                    Outcome(
                        approval.id,
                        "sent",
                        "Chiefly stopped while sending this; it had already gone out, "
                        "so it was not sent again.",
                        outcome.changed,
                    )
                )
            elif paused:
                continue  # sent after /resume
            else:
                outcomes.append(await self._deliver(approval.owner_id, approval.id, None))
        return outcomes

    @staticmethod
    async def _finish(
        session: AsyncSession, approval: Approval, status: str, now: datetime, error: str = ""
    ) -> None:
        approval.status = status
        approval.decided_at = now
        if error:
            approval.error = error
        await session.flush()

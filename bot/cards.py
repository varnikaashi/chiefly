"""Approval cards: what the owner sees before anything leaves Chiefly.

A card shows exactly what will be sent: To (new addresses marked NEW RECIPIENT,
rule R3), FORWARD when the thread goes to someone new (rule R4), the subject and
the full body (or the event's details), and in one line why Chiefly drafted it.
While the approval is pending it has three buttons: Approve, Edit, Reject.

The card is built from the database every time, so it always shows the
approval's real state ("Sent at 10:42 am", "Rejected", "Expired"...).

Telegram has no colours, so "in red" is a red circle before NEW RECIPIENT.
A message holds at most 4,096 characters: a long body is sent in plain messages
just before the card, and the card says so, so the owner still sees every word.
"""

import html
import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.text import TELEGRAM_MAX_CHARS, split_for_telegram, visible_length
from core import clock
from db.models import Approval, Draft, Owner
from executor.executor import short_time
from servers.common import readable_time

# Characters kept free in a card for the state line and the body's label.
CARD_MARGIN = 300

APPROVE, EDIT, REJECT = "approve", "edit", "reject"


def escape(text: str) -> str:
    """Make outside text safe for Telegram HTML (only <, > and & matter outside attributes)."""
    return html.escape(text, quote=False)


BUTTON_DATA = re.compile(r"^(approve|edit|reject):(\d{1,12})$")

# Questions the owner answers with Telegram's "reply"; the approval number in them
# tells Chiefly which card the answer is about.
EDIT_PROMPT = (
    "✏️ What should change in approval #{id}? Reply to this message: say what to change "
    '("make it shorter", "say Friday instead") or type the new text.'
)
REASON_PROMPT = (
    "Why did you reject approval #{id}? This is optional: reply to this message and I'll "
    "remember it for future drafts."
)
EDIT_PROMPT_ID = re.compile(r"^✏️ What should change in approval #(\d+)\?")
REASON_PROMPT_ID = re.compile(r"^Why did you reject approval #(\d+)\?")


@dataclass(frozen=True)
class Card:
    approval_id: int
    chat_id: int | None  # the owner's linked chat (None if not linked)
    message_id: int | None  # the card's Telegram message, once sent
    text: str  # Telegram HTML
    before: list[str]  # plain messages to send just before the card (a long body)
    buttons: bool  # Approve / Edit / Reject


def button_data(action: str, approval_id: int) -> str:
    return f"{action}:{approval_id}"


def _addresses(addresses: list[str], new: set[str]) -> str:
    return ", ".join(
        escape(address) + (" 🔴 <b>NEW RECIPIENT</b>" if address in new else "")
        for address in addresses
    )


def _when(draft: Draft) -> str:
    assert draft.event_start is not None and draft.event_end is not None  # noqa: S101
    return f"{readable_time(draft.event_start)} to {short_time(draft.event_end)}"


def footer(approval: Approval, expiry_hours: int) -> str | None:
    """The approval's state, once it is no longer waiting for the owner."""
    match approval.status:
        case "sent":
            sent = short_time(approval.sent_at or clock.now())
            return f"✅ <b>Sent at {sent}</b>"
        case "approved" | "sending":
            return "⏳ <b>Sending...</b>"
        case "failed":
            reason = escape(approval.error or "unknown error")
            return f"⚠️ <b>Failed: {reason}.</b> Nothing was sent."
        case "rejected":
            return "❌ <b>Rejected.</b> Nothing was sent."
        case "edited":
            return "✏️ <b>Replaced by a new version.</b> This card can no longer be approved."
        case "expired":
            return f"⌛ <b>Expired</b> (no answer within {expiry_hours} hours). Nothing was sent."
    return None


def render(
    approval: Approval,
    draft: Draft,
    chat_id: int | None,
    expiry_hours: int,
    status_line: str | None = None,
) -> Card:
    """The card for this approval. `status_line` replaces the state line (e.g. "Retrying...")."""
    new = set(approval.new_recipients)
    if draft.kind == "event":
        lines = [
            f"📅 <b>Meeting invite for your approval</b> (#{approval.id})",
            f"<b>Title:</b> {escape(draft.subject or '')}",
            f"<b>When:</b> {escape(_when(draft))}",
            f"<b>Guests:</b> {_addresses(draft.recipients, new)}",
        ]
        body_label = "Note"
    else:
        lines = [
            f"📧 <b>Email for your approval</b> (#{approval.id})",
            f"<b>To:</b> {_addresses(draft.recipients, new)}",
        ]
        if draft.cc:
            lines.append(f"<b>Cc:</b> {_addresses(draft.cc, new)}")
        if approval.forward:
            lines.append("↪️ <b>FORWARD</b>: this passes the thread on to someone new.")
        lines.append(f"<b>Subject:</b> {escape(draft.subject or '')}")
        body_label = "Body"
    if draft.reason:
        lines.append(f"<b>Why:</b> {escape(draft.reason)}")

    before: list[str] = []
    room = TELEGRAM_MAX_CHARS - CARD_MARGIN - visible_length("\n".join(lines))
    if len(draft.body) <= room:
        if draft.body:
            lines += ["", escape(draft.body)]
    else:
        before = split_for_telegram(draft.body)
        lines += [
            "",
            f"<b>{body_label}:</b> the full text ({len(draft.body):,} characters) is in the "
            f"{len(before)} message(s) just above this card.",
        ]
    state = status_line or footer(approval, expiry_hours)
    if state is not None:
        lines += ["", state]
    return Card(
        approval_id=approval.id,
        chat_id=chat_id,
        message_id=approval.telegram_message_id,
        text="\n".join(lines),
        before=before,
        buttons=approval.status == "pending" and status_line is None,
    )


async def load_card(
    session: AsyncSession,
    approval_id: int,
    expiry_hours: int,
    status_line: str | None = None,
) -> Card | None:
    row = (
        await session.execute(
            select(Approval, Draft, Owner.telegram_chat_id)
            .join(Draft, Draft.id == Approval.draft_id)
            .join(Owner, Owner.id == Approval.owner_id)
            .where(Approval.id == approval_id)
        )
    ).first()
    if row is None:
        return None
    approval, draft, chat_id = row
    return render(approval, draft, chat_id, expiry_hours, status_line)


async def unsent_cards(session: AsyncSession) -> list[int]:
    """Pending approvals whose card has not reached Telegram yet (oldest first).

    The approvals table is the queue: a card that could not be sent (Telegram
    unreachable, bot stopped) is simply sent on the next sweep.
    """
    return list(
        await session.scalars(
            select(Approval.id)
            .join(Owner, Owner.id == Approval.owner_id)
            .where(
                Approval.status == "pending",
                Approval.telegram_message_id.is_(None),
                Owner.telegram_chat_id.is_not(None),
            )
            .order_by(Approval.id)
        )
    )

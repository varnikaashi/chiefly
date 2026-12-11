"""The notifier: how a new approval reaches the owner.

`propose_send_email` and `propose_event` hand every new approval to a notifier.
Until Milestone 5 the only notifier writes one line to the server log; from
Milestone 5 a Telegram notifier sends the approval card with its buttons.

The log line never contains addresses, subjects or bodies (Section 15: those
are masked before anything reaches logs), only counts and flags.
"""

import logging
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger("chiefly.notifier")


@dataclass(frozen=True)
class ApprovalNotice:
    """What the owner must be told about a new approval (the card is built from the database)."""

    approval_id: int
    owner_id: int
    kind: str  # email or event
    recipient_count: int
    new_recipient_count: int  # rule R3: shown as "NEW RECIPIENT" on the card
    forward: bool  # rule R4: shown as "FORWARD" on the card


class Notifier(Protocol):
    async def approval_created(self, notice: ApprovalNotice) -> None: ...


class LogNotifier:
    """Milestones 2 to 4: write a line to the log instead of messaging the owner."""

    async def approval_created(self, notice: ApprovalNotice) -> None:
        logger.info(
            "Approval #%d is waiting for owner %d: %s to %d recipient(s), %d new%s.",
            notice.approval_id,
            notice.owner_id,
            notice.kind,
            notice.recipient_count,
            notice.new_recipient_count,
            ", FORWARD" if notice.forward else "",
        )


def get_notifier() -> Notifier:
    return LogNotifier()

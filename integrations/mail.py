"""The mail interface: everything Chiefly may do with a mailbox, and nothing more.

Implemented by FakeMail (integrations/fake_mail.py) and, from Milestone 6,
GoogleMail. The MCP servers only ever talk to this interface.

What is deliberately missing:
- No delete, archive, filter or settings methods: Chiefly never does those.
- Sending exists (`send`), but only the executor (executor/executor.py) calls it,
  and only for an approved, unchanged draft. No MCP server and no part of the agent
  calls it: tests/test_executor.py checks that no such code mentions it.

The rules (30-day limit, private labels, Chiefly-only labels) are enforced by
the Mail MCP server in Milestone 2; this layer only fetches and stores data,
but offers the parameters the rules need (`since`, `exclude_labels`).
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class EmailMessage:
    """One email, received by the owner or sent by them."""

    message_id: str
    thread_id: str
    from_name: str
    from_address: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    when: datetime  # when it was received (or, for the owner's own emails, sent)
    attachments: tuple[str, ...] = ()  # file names only; Chiefly never opens attachments
    labels: tuple[str, ...] = ()
    from_owner: bool = False  # True for emails the owner sent


@dataclass(frozen=True)
class MailDraft:
    """A draft saved in the mailbox (nothing is sent)."""

    draft_id: str
    thread_id: str | None  # None for a brand-new email
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    created_at: datetime


class MailProvider(Protocol):
    async def search(
        self,
        owner_id: int,
        *,
        since: datetime,
        query: str | None = None,
        label: str | None = None,
        exclude_labels: Collection[str] = (),
        limit: int = 20,
    ) -> list[EmailMessage]:
        """Received emails since `since`, newest first.

        `query`: plain words; every word must appear in the sender, subject or body.
        `label`: only emails with this label. `exclude_labels`: skip emails with any of these.
        """
        ...

    async def get_message(self, owner_id: int, message_id: str) -> EmailMessage:
        """One received email. Raises NotFoundError."""
        ...

    async def get_thread(self, owner_id: int, thread_id: str) -> list[EmailMessage]:
        """Every email in a thread (received and sent), oldest first. Raises NotFoundError."""
        ...

    async def add_label(self, owner_id: int, message_id: str, label: str) -> bool:
        """Put a label on a received email. False if it already had it. Raises NotFoundError."""
        ...

    async def create_draft(
        self,
        owner_id: int,
        *,
        thread_id: str | None,
        to: Collection[str],
        cc: Collection[str] = (),
        subject: str,
        body: str,
    ) -> MailDraft:
        """Save a draft. Nothing is sent."""
        ...

    async def get_draft(self, owner_id: int, draft_id: str) -> MailDraft:
        """One saved draft. Raises NotFoundError."""
        ...

    async def list_sent(self, owner_id: int, *, limit: int = 50) -> list[EmailMessage]:
        """Emails the owner sent, newest first (used to learn their writing style)."""
        ...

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
        """EXECUTOR ONLY. Send an email and return the provider's ID for it.

        `message_id` is fixed per approval, so sending the same approval twice can be
        detected (see `find_sent`). Raises SendError.
        """
        ...

    async def find_sent(self, owner_id: int, message_id: str) -> str | None:
        """The provider's ID of a sent email with this message ID, or None.

        Used after a crash: was the email sent before Chiefly stopped?
        """
        ...

"""Approval checks: remember the recipient-check result and the mailbox draft ID.

Milestone 2 adds three columns:
- drafts.provider_draft_id: the matching draft in the mailbox (FakeMail now,
  Gmail later), so the executor can tidy it up after sending.
- approvals.new_recipients: addresses that were neither in the thread nor a
  trusted saved contact when the approval was made (rule R3). The approval
  card shows them as "NEW RECIPIENT".
- approvals.forward: True if the email passes a thread on to someone new
  (rule R4). The card shows "FORWARD".

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("drafts", sa.Column("provider_draft_id", sa.String(length=100), nullable=True))
    op.add_column(
        "approvals",
        sa.Column(
            "new_recipients",
            postgresql.ARRAY(sa.String(length=254)),
            server_default="{}",
            nullable=False,
        ),
    )
    op.add_column(
        "approvals", sa.Column("forward", sa.Boolean(), server_default="false", nullable=False)
    )


def downgrade() -> None:
    op.drop_column("approvals", "forward")
    op.drop_column("approvals", "new_recipients")
    op.drop_column("drafts", "provider_draft_id")

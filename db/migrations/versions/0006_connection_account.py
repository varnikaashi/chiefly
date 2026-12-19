"""Which Google account a connection belongs to.

Milestone 6 adds `connections.account_email`, shown on the dashboard ("Connected as
...") so the owner can see at a glance that the right account is connected. It is
read from Gmail when the owner connects; it is never used to send anything.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("connections", sa.Column("account_email", sa.String(length=254), nullable=True))


def downgrade() -> None:
    op.drop_column("connections", "account_email")

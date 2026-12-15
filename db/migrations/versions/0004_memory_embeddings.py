"""Memory embeddings: memories can be searched by meaning.

Milestone 3 adds to `memories`:
- embedding: a pgvector vector. It has no fixed size, so the size comes from
  config (EMBEDDING_DIMENSIONS, 1024 for voyage-4) and can change without a
  migration. With a few hundred memories per owner an exact search is fast, so
  no vector index is needed (an index would need a fixed size).
- embedding_model: which model and size made the vector, e.g. "voyage-4/1024".
  Both are empty or both are filled (check constraint).
- a unique index on (owner_id, kind, md5(text)): the same memory is kept once.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("memories", sa.Column("embedding", Vector(), nullable=True))
    op.add_column("memories", sa.Column("embedding_model", sa.String(length=100), nullable=True))
    op.create_check_constraint(
        op.f("ck_memories_embedding_has_model"),
        "memories",
        "(embedding IS NULL) = (embedding_model IS NULL)",
    )
    op.create_index(
        "uq_memories_owner_id_kind_text",
        "memories",
        ["owner_id", "kind", sa.text("md5(text)")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_memories_owner_id_kind_text", table_name="memories")
    op.drop_constraint(op.f("ck_memories_embedding_has_model"), "memories", type_="check")
    op.drop_column("memories", "embedding_model")
    op.drop_column("memories", "embedding")

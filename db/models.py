"""SQLAlchemy table definitions for ShopAssist (docs/BUILD_PROMPT.md Section 7).

Conventions used in every table:
- Money is whole rupees in integer columns ending in `_inr`.
- Every timestamp is timezone-aware (`timestamptz` in Postgres).
- Allowed values (statuses, roles, languages) are enforced with CHECK
  constraints, so bad data is refused by the database itself, not only by
  Python code.

The real schema is created by the Alembic migrations in db/migrations/; a test
checks that these models and the migrations stay identical.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Predictable constraint names make migrations readable and reviewable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

ORDER_STATUSES = ("processing", "shipped", "delivered", "cancelled")
REFUND_STATUSES = ("completed", "pending_approval", "rejected")
CONVERSATION_STATUSES = ("active", "waiting_approval", "closed")
CONVERSATION_LANGUAGES = ("en", "hi", "hinglish")
MESSAGE_ROLES = ("customer", "agent", "tool")
APPROVAL_STATUSES = ("pending", "approved", "rejected", "expired")
TICKET_STATUSES = ("open", "closed")
AUDIT_ACTORS = ("agent", "staff", "system")
POLICY_LANGUAGES = ("en", "hi")

# Order IDs look like ORD-1001; the same pattern is used by the tools later.
ORDER_ID_PATTERN = r"^ORD-[0-9]+$"


def one_of(column: str, values: tuple[str, ...]) -> str:
    """SQL for a CHECK that `column` is one of `values`."""
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


def timestamp(nullable: bool = False, default_now: bool = False) -> Mapped[Any]:
    """A timezone-aware timestamp column, optionally defaulting to the database's now()."""
    return mapped_column(
        DateTime(timezone=True),
        nullable=nullable,
        server_default=func.now() if default_now else None,
    )


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Customer(Base):
    """Someone who can log in to the chat."""

    __tablename__ = "customers"
    __table_args__ = (
        # Emails are stored lower-case so "Priya@Example.com" and
        # "priya@example.com" can never be two different customers.
        CheckConstraint("email = lower(email)", name="email_lowercase"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(254), unique=True)
    phone: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Staff(Base):
    """A store staff member who can use the admin dashboard."""

    __tablename__ = "staff"
    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))  # argon2 hash, never the password
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Order(Base):
    """An order placed in the store."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(f"id ~ '{ORDER_ID_PATTERN}'", name="id_format"),
        CheckConstraint(one_of("status", ORDER_STATUSES), name="status_valid"),
        CheckConstraint("total_inr > 0", name="total_positive"),
        # Dates must agree with the status, so the refund and cancel rules can trust them.
        CheckConstraint(
            "status NOT IN ('shipped', 'delivered') OR shipped_at IS NOT NULL",
            name="shipped_has_date",
        ),
        CheckConstraint(
            "status <> 'delivered' OR delivered_at IS NOT NULL", name="delivered_has_date"
        ),
    )

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    status: Mapped[str] = mapped_column(String(20))
    total_inr: Mapped[int] = mapped_column(Integer)
    placed_at: Mapped[datetime] = timestamp()
    shipped_at: Mapped[datetime | None] = timestamp(nullable=True)
    delivered_at: Mapped[datetime | None] = timestamp(nullable=True)
    address: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)


class Conversation(Base):
    """One chat between a customer and the agent."""

    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint(one_of("status", CONVERSATION_STATUSES), name="status_valid"),
        CheckConstraint(
            f"language IS NULL OR {one_of('language', CONVERSATION_LANGUAGES)}",
            name="language_valid",
        ),
    )

    # A random UUID, because conversation IDs appear in URLs and should not be guessable.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    # SET NULL: when a session is removed (logout), its conversations stay readable by staff.
    session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    language: Mapped[str | None] = mapped_column(String(10))  # filled in by the cheap model
    started_at: Mapped[datetime] = timestamp(default_now=True)
    ended_at: Mapped[datetime | None] = timestamp(nullable=True)
    config_version: Mapped[str] = mapped_column(String(64))  # e.g. "v1-main"


class Approval(Base):
    """A refund above ₹5,000 waiting for a staff decision."""

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(one_of("status", APPROVAL_STATUSES), name="status_valid"),
        CheckConstraint("amount_inr > 0", name="amount_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    # SET NULL: the approval (a money record) outlives the 90-day conversation retention.
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL")
    )
    amount_inr: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), server_default="pending", index=True)
    # Not listed in the spec's key fields, but needed to expire approvals after 3 days.
    created_at: Mapped[datetime] = timestamp(default_now=True)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("staff.id"))
    decided_at: Mapped[datetime | None] = timestamp(nullable=True)
    note: Mapped[str | None] = mapped_column(Text)


class Refund(Base):
    """A refund for an order. At most one per order (unique order_id)."""

    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint(one_of("status", REFUND_STATUSES), name="status_valid"),
        CheckConstraint("amount_inr > 0", name="amount_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    # unique=True is rule R9's safety net: even if code is retried after a
    # crash, the database refuses a second refund row for the same order.
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), unique=True)
    amount_inr: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = timestamp(default_now=True)
    approval_id: Mapped[int | None] = mapped_column(ForeignKey("approvals.id"))


class LoginCode(Base):
    """A one-time login code. Only its hash is stored."""

    __tablename__ = "login_codes"
    __table_args__ = (CheckConstraint("attempts >= 0", name="attempts_not_negative"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    code_hash: Mapped[str] = mapped_column(String(200))
    # Not listed in the spec's key fields, but needed for the login rate limit
    # ("3 code requests per email per 15 minutes").
    created_at: Mapped[datetime] = timestamp(default_now=True)
    expires_at: Mapped[datetime] = timestamp()
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    used_at: Mapped[datetime | None] = timestamp(nullable=True)


class Session(Base):
    """A logged-in customer's session (the cookie value identifies the row)."""

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    created_at: Mapped[datetime] = timestamp(default_now=True)
    expires_at: Mapped[datetime] = timestamp()
    last_seen_at: Mapped[datetime] = timestamp(default_now=True)


class Message(Base):
    """One turn in a conversation: a customer message, agent reply or tool call."""

    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint(one_of("role", MESSAGE_ROLES), name="role_valid"),
        # Messages are always read in order within one conversation.
        Index("ix_messages_conversation_id_id", "conversation_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # CASCADE: deleting an old conversation (90-day retention) deletes its messages.
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str | None] = mapped_column(Text)
    tool_name: Mapped[str | None] = mapped_column(String(64))
    tool_args: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    tool_result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Ticket(Base):
    """A hand-off to a human colleague."""

    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint(one_of("status", TICKET_STATUSES), name="status_valid"),
        # Used to enforce "at most 3 tickets per customer per day".
        Index("ix_tickets_customer_id_created_at", "customer_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL")
    )
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), server_default="open")
    created_at: Mapped[datetime] = timestamp(default_now=True)


class AuditLog(Base):
    """Append-only record of every change to money or orders.

    A database trigger (see the first migration) rejects UPDATE, DELETE and
    TRUNCATE on this table, so entries cannot be changed through the app.
    """

    __tablename__ = "audit_log"
    __table_args__ = (CheckConstraint(one_of("actor", AUDIT_ACTORS), name="actor_valid"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    actor: Mapped[str] = mapped_column(String(10))
    action: Mapped[str] = mapped_column(String(50))
    # Plain text, not a foreign key: the audit log must never block or follow deletions elsewhere.
    order_id: Mapped[str | None] = mapped_column(String(16), index=True)
    amount_inr: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = timestamp(default_now=True)


class PolicyChunk(Base):
    """One numbered section of a policy document, used by policy search.

    The `embedding` (pgvector) column is added in Milestone 8, once the
    embedding model (and so the vector size) has been chosen.
    """

    __tablename__ = "policy_chunks"
    __table_args__ = (
        CheckConstraint(one_of("language", POLICY_LANGUAGES), name="language_valid"),
        UniqueConstraint("document", "section", "language", name="uq_policy_chunks_section"),
        Index("ix_policy_chunks_search_text", "search_text", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    document: Mapped[str] = mapped_column(String(100))  # e.g. "Refunds"
    section: Mapped[str] = mapped_column(String(20))  # e.g. "2.1"
    title: Mapped[str] = mapped_column(String(200))  # e.g. "Refund window"
    text: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(5))
    # Kept up to date by Postgres itself from title + text. The 'simple'
    # configuration does no English-only stemming, so it also works for Hindi.
    # (Milestone 8 may revisit this choice.)
    search_text: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple'::regconfig, title || ' ' || text)", persisted=True),
    )

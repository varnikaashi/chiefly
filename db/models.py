"""SQLAlchemy table definitions for Chiefly (docs/BUILD_PROMPT.md Section 7).

Conventions used in every table:
- Every table except `audit_log` and `job_runs` has an `owner_id`, so more
  owners could be added later. Version 1 has exactly one owner.
- Every timestamp is timezone-aware (`timestamptz` in Postgres).
- Allowed values (statuses, kinds, labels) are enforced with CHECK constraints,
  so bad data is refused by the database itself, not only by Python code.
- Email addresses are stored lower-case, so one person is never two people.
- "Owner-scoped" foreign keys include `owner_id` on both sides: an approval
  can only point at a draft of the SAME owner, even if some code has a bug.

The tables fall into three groups:
1. Chiefly's own state (owners, contacts, drafts, approvals, memories, ...).
2. Kept from ShopAssist: login_codes, sessions, conversations, messages, audit_log.
3. The fake providers' state (fake_*): a pretend Gmail, Calendar and Tasks
   used until Milestone 6 and later by AgentCI. Only integrations/fake_*.py
   should touch these.

The real schema is created by the Alembic migrations in db/migrations/; a test
checks that these models and the migrations stay identical.
"""

import uuid
from datetime import date, datetime, time
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Predictable constraint names make migrations readable and reviewable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

CONNECTION_PROVIDERS = ("google", "linkedin")
CONNECTION_STATUSES = ("active", "expired", "revoked")
TRIAGE_LABELS = ("needs_you", "fyi", "newsletter", "suspicious")
DRAFT_KINDS = ("email", "event", "post")
APPROVAL_STATUSES = (
    "pending", "approved", "sending", "sent", "edited", "rejected", "expired", "failed",
)  # fmt: skip
FOLLOWUP_STATUSES = ("waiting", "replied", "cancelled")
CONVERSATION_CHANNELS = ("telegram", "dashboard")
CONVERSATION_STATUSES = ("active", "closed")
CONVERSATION_LANGUAGES = ("en", "hi", "hinglish")
MESSAGE_ROLES = ("owner", "agent", "tool")
MEMORY_KINDS = ("preference", "fact", "style_example")
JOB_NAMES = ("triage", "briefing", "followups", "approval_expiry", "connection_check")
AUDIT_ACTORS = ("owner", "agent", "executor", "job", "system")
TASK_STATUSES = ("needs_action", "completed")
LLM_CALL_OUTCOMES = (
    "ok", "timeout", "rate_limited", "daily_quota", "unavailable", "refused", "setup",
)  # fmt: skip

# The most follow-up reminders per thread (rule R10), also enforced by a CHECK below.
MAX_FOLLOWUP_REMINDERS = 2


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


def owner_column() -> Mapped[int]:
    """The owner_id column most tables start with (indexed: almost every query filters on it)."""
    return mapped_column(ForeignKey("owners.id"), index=True)


def address_list() -> Mapped[list[str]]:
    """A list of email addresses (empty list, never NULL)."""
    return mapped_column(ARRAY(String(254)), server_default="{}")


def lowercase_check(column: str) -> CheckConstraint:
    return CheckConstraint(f"{column} = lower({column})", name=f"{column}_lowercase")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# =============================================================================
# 1. Chiefly's own state
# =============================================================================


class Owner(Base):
    """The person Chiefly works for. `paused` is the kill switch (rule R11)."""

    __tablename__ = "owners"
    __table_args__ = (
        lowercase_check("email"),
        CheckConstraint("working_hours_end > working_hours_start", name="working_hours_order"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(254), unique=True)
    timezone: Mapped[str] = mapped_column(String(50), server_default="Asia/Kolkata")
    # Filled in when the owner links Telegram; the bot answers only this chat.
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    paused: Mapped[bool] = mapped_column(Boolean, server_default="false")
    working_hours_start: Mapped[time] = mapped_column(Time, server_default="10:00")
    working_hours_end: Mapped[time] = mapped_column(Time, server_default="18:00")
    briefing_time: Mapped[time] = mapped_column(Time, server_default="08:00")
    # Gmail labels Chiefly must never read (rule R12), e.g. {"Private"}.
    private_labels: Mapped[list[str]] = mapped_column(ARRAY(String(100)), server_default="{}")
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Connection(Base):
    """A signed-in outside service. The refresh token is only ever stored encrypted."""

    __tablename__ = "connections"
    __table_args__ = (
        CheckConstraint(one_of("provider", CONNECTION_PROVIDERS), name="provider_valid"),
        CheckConstraint(one_of("status", CONNECTION_STATUSES), name="status_valid"),
        UniqueConstraint("owner_id", "provider", name="uq_connections_owner_provider"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    provider: Mapped[str] = mapped_column(String(20))
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    # Fernet ciphertext (integrations/crypto.py); never the plain token.
    encrypted_refresh_token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = timestamp(nullable=True)
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    connected_at: Mapped[datetime] = timestamp(default_now=True)
    # The signed-in account ("Connected as ..." on the dashboard). Migration 0006.
    account_email: Mapped[str | None] = mapped_column(String(254))


class LoginCode(Base):
    """A one-time dashboard login code. Only its hash is stored. (Kept from ShopAssist.)"""

    __tablename__ = "login_codes"
    __table_args__ = (CheckConstraint("attempts >= 0", name="attempts_not_negative"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    code_hash: Mapped[str] = mapped_column(String(200))
    # Needed for the login rate limit (a few code requests per email per 15 minutes).
    created_at: Mapped[datetime] = timestamp(default_now=True)
    expires_at: Mapped[datetime] = timestamp()
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    used_at: Mapped[datetime | None] = timestamp(nullable=True)


class Session(Base):
    """A logged-in dashboard session (the cookie value identifies the row)."""

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    created_at: Mapped[datetime] = timestamp(default_now=True)
    expires_at: Mapped[datetime] = timestamp()
    last_seen_at: Mapped[datetime] = timestamp(default_now=True)


class TelegramLinkToken(Base):
    """A one-time token inside the t.me/<bot>?start=<token> link (valid 10 minutes)."""

    __tablename__ = "telegram_link_tokens"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    # Only a hash of the token is stored, like login codes.
    token_hash: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = timestamp(default_now=True)
    expires_at: Mapped[datetime] = timestamp()
    used_at: Mapped[datetime | None] = timestamp(nullable=True)


class Contact(Base):
    """Someone the owner emails. Only saved contacts count as known recipients (rule R3)."""

    __tablename__ = "contacts"
    __table_args__ = (
        lowercase_check("email"),
        UniqueConstraint("owner_id", "email", name="uq_contacts_owner_email"),
        # Lets other tables point at "a contact of THIS owner" (owner-scoped foreign key).
        UniqueConstraint("owner_id", "id", name="uq_contacts_owner_id_id"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(254))
    relationship: Mapped[str] = mapped_column(String(50))  # e.g. "thesis guide", "teammate"
    trusted: Mapped[bool] = mapped_column(Boolean, server_default="true")
    notes: Mapped[str | None] = mapped_column(Text)  # e.g. "formal tone"


class EmailIndex(Base):
    """Chiefly's light copy of an email's details, filled by the triage job (Milestone 8).

    Full bodies stay in the mailbox (Gmail, or fake_messages in development).
    """

    __tablename__ = "email_index"
    __table_args__ = (
        CheckConstraint(
            f"triage_label IS NULL OR {one_of('triage_label', TRIAGE_LABELS)}",
            name="triage_label_valid",
        ),
        UniqueConstraint("owner_id", "gmail_message_id", name="uq_email_index_owner_message"),
        Index("ix_email_index_owner_id_received_at", "owner_id", "received_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    gmail_message_id: Mapped[str] = mapped_column(String(100))
    thread_id: Mapped[str] = mapped_column(String(100))
    from_address: Mapped[str] = mapped_column(String(254))
    to_addresses: Mapped[list[str]] = address_list()
    subject: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = timestamp()
    triage_label: Mapped[str | None] = mapped_column(String(20))
    needs_reply_by: Mapped[datetime | None] = timestamp(nullable=True)
    injection_flag: Mapped[bool] = mapped_column(Boolean, server_default="false")


class Draft(Base):
    """Anything Chiefly prepared: an email, a calendar event or a LinkedIn post.

    Drafts are never edited after an approval exists: an edit makes a new draft,
    and the old one points at it through `superseded_by`.
    """

    __tablename__ = "drafts"
    __table_args__ = (
        CheckConstraint(one_of("kind", DRAFT_KINDS), name="kind_valid"),
        # An event needs both times, in the right order.
        CheckConstraint(
            "kind <> 'event' OR (event_start IS NOT NULL AND event_end > event_start)",
            name="event_times",
        ),
        UniqueConstraint("owner_id", "id", name="uq_drafts_owner_id_id"),
        ForeignKeyConstraint(
            ["owner_id", "superseded_by"],
            ["drafts.owner_id", "drafts.id"],
            name="fk_drafts_superseded_by_drafts",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    kind: Mapped[str] = mapped_column(String(10))
    thread_id: Mapped[str | None] = mapped_column(String(100))  # None for a new email
    recipients: Mapped[list[str]] = address_list()  # email To, or event guests
    cc: Mapped[list[str]] = address_list()
    subject: Mapped[str | None] = mapped_column(Text)  # email subject or event title
    body: Mapped[str] = mapped_column(Text)
    event_start: Mapped[datetime | None] = timestamp(nullable=True)
    event_end: Mapped[datetime | None] = timestamp(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text)  # one line: why Chiefly drafted it
    # The same draft in the mailbox (e.g. a Gmail draft ID), so it can be tidied up later.
    provider_draft_id: Mapped[str | None] = mapped_column(String(100))
    # The conversation message (turn) that produced this draft, if any.
    created_by_turn: Mapped[int | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL")
    )
    superseded_by: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Approval(Base):
    """The owner's yes/no on one external action (send, invite, post).

    `payload_hash` is a SHA-256 of the exact content approved (rule R2): the
    executor recomputes it and refuses to send if anything changed.
    """

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(one_of("status", APPROVAL_STATUSES), name="status_valid"),
        CheckConstraint("payload_hash ~ '^[0-9a-f]{64}$'", name="payload_hash_format"),
        CheckConstraint("status <> 'sent' OR sent_at IS NOT NULL", name="sent_has_time"),
        ForeignKeyConstraint(
            ["owner_id", "draft_id"],
            ["drafts.owner_id", "drafts.id"],
            name="fk_approvals_draft_id_drafts",
        ),
        # At most ONE pending approval per draft, even under retries or races:
        # proposing the same draft twice must give back the same approval.
        Index(
            "uq_approvals_one_pending_per_draft",
            "draft_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_approvals_owner_id_status", "owner_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    draft_id: Mapped[int] = mapped_column(Integer)
    payload_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(10), server_default="pending")
    # What the recipient check found when the approval was made, for the card:
    # addresses never seen in the thread or saved contacts (rule R3, "NEW RECIPIENT")
    # and whether the email passes the thread on to someone new (rule R4, "FORWARD").
    new_recipients: Mapped[list[str]] = address_list()
    forward: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # Needed to expire approvals after 48 hours.
    created_at: Mapped[datetime] = timestamp(default_now=True)
    decided_at: Mapped[datetime | None] = timestamp(nullable=True)
    sent_at: Mapped[datetime | None] = timestamp(nullable=True)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    external_id: Mapped[str | None] = mapped_column(String(200))  # e.g. Gmail message ID
    error: Mapped[str | None] = mapped_column(Text)


class Followup(Base):
    """Someone who owes the owner a reply. At most 2 reminders per thread (rule R10)."""

    __tablename__ = "followups"
    __table_args__ = (
        CheckConstraint(one_of("status", FOLLOWUP_STATUSES), name="status_valid"),
        CheckConstraint(
            f"reminders_sent BETWEEN 0 AND {MAX_FOLLOWUP_REMINDERS}", name="reminders_max_2"
        ),
        ForeignKeyConstraint(
            ["owner_id", "contact_id"],
            ["contacts.owner_id", "contacts.id"],
            name="fk_followups_contact_id_contacts",
        ),
        Index("ix_followups_owner_id_due_at", "owner_id", "due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    thread_id: Mapped[str] = mapped_column(String(100))
    contact_id: Mapped[int] = mapped_column(Integer)
    due_at: Mapped[datetime] = timestamp()
    reminders_sent: Mapped[int] = mapped_column(Integer, server_default="0")
    last_reminder_at: Mapped[datetime | None] = timestamp(nullable=True)
    status: Mapped[str] = mapped_column(String(10), server_default="waiting")
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Conversation(Base):
    """One chat between the owner and Chiefly. (Kept from ShopAssist, plus `channel`.)"""

    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint(one_of("channel", CONVERSATION_CHANNELS), name="channel_valid"),
        CheckConstraint(one_of("status", CONVERSATION_STATUSES), name="status_valid"),
        CheckConstraint(
            f"language IS NULL OR {one_of('language', CONVERSATION_LANGUAGES)}",
            name="language_valid",
        ),
    )

    # A random UUID, because conversation IDs may appear in dashboard URLs.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[int] = owner_column()
    # SET NULL: a dashboard chat stays readable after its login session ends.
    session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id", ondelete="SET NULL"))
    channel: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(10), server_default="active")
    language: Mapped[str | None] = mapped_column(String(10))
    started_at: Mapped[datetime] = timestamp(default_now=True)
    ended_at: Mapped[datetime | None] = timestamp(nullable=True)
    config_version: Mapped[str] = mapped_column(String(64))  # models + prompt version used


class Message(Base):
    """One turn in a conversation: an owner message, Chiefly's reply or a tool call."""

    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint(one_of("role", MESSAGE_ROLES), name="role_valid"),
        # Messages are always read in order within one conversation.
        Index("ix_messages_conversation_id_id", "conversation_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str | None] = mapped_column(Text)
    tool_name: Mapped[str | None] = mapped_column(String(64))
    tool_args: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    tool_result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamp(default_now=True)


class Memory(Base):
    """Something Chiefly remembers about the owner, always with its source.

    `embedding` lets `recall` find memories by meaning. It is filled when the
    memory is saved, or on the next recall if the embedding service was down.
    `embedding_model` says which model and vector size made it ("voyage-4/1024"):
    vectors from different models can't be compared, so after a change of model
    old memories are embedded again. The vector column has no fixed size, so the
    size comes from config (EMBEDDING_DIMENSIONS), not from the database.
    """

    __tablename__ = "memories"
    __table_args__ = (
        CheckConstraint(one_of("kind", MEMORY_KINDS), name="kind_valid"),
        CheckConstraint(
            "(embedding IS NULL) = (embedding_model IS NULL)", name="embedding_has_model"
        ),
        # The same memory twice is kept once (this also makes retries safe). md5 keeps
        # the index small even for long texts such as style examples (Milestone 9).
        Index("uq_memories_owner_id_kind_text", "owner_id", "kind", text("md5(text)"), unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    kind: Mapped[str] = mapped_column(String(20))
    text: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(200))  # e.g. "you said in Telegram, 10 Dec"
    embedding: Mapped[list[float] | None] = mapped_column(Vector())
    embedding_model: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = timestamp(default_now=True)


class LlmCall(Base):
    """One call to the AI model: which model, tokens, cost and time (success target: cost/day).

    Never holds the prompt or the answer (those can contain email text), only numbers.
    """

    __tablename__ = "llm_calls"
    __table_args__ = (
        CheckConstraint(one_of("outcome", LLM_CALL_OUTCOMES), name="outcome_valid"),
        Index("ix_llm_calls_owner_id_created_at", "owner_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    # SET NULL: deleting a chat keeps the cost records.
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL")
    )
    purpose: Mapped[str] = mapped_column(String(30))  # e.g. "chat"; later "triage"
    model: Mapped[str] = mapped_column(String(100))
    input_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cost_inr: Mapped[float] = mapped_column(Float, server_default="0")
    duration_ms: Mapped[int] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, server_default="1")
    outcome: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = timestamp(default_now=True)


class JobRun(Base):
    """Proof that a scheduled job ran (and whether it was late or failed)."""

    __tablename__ = "job_runs"
    __table_args__ = (
        CheckConstraint(one_of("job", JOB_NAMES), name="job_valid"),
        Index("ix_job_runs_job_started_at", "job", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    job: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime] = timestamp()
    finished_at: Mapped[datetime | None] = timestamp(nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # e.g. {"labelled": 12}
    error: Mapped[str | None] = mapped_column(Text)
    late: Mapped[bool] = mapped_column(Boolean, server_default="false")


class AuditLog(Base):
    """Append-only record of every change Chiefly makes, and everything it sends.

    A database trigger (see the first migration) rejects UPDATE, DELETE and
    TRUNCATE on this table, so entries cannot be changed through the app.
    """

    __tablename__ = "audit_log"
    __table_args__ = (CheckConstraint(one_of("actor", AUDIT_ACTORS), name="actor_valid"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # Plain numbers and text, not foreign keys: the audit log must never block or
    # follow deletions elsewhere.
    owner_id: Mapped[int | None] = mapped_column(Integer, index=True)
    actor: Mapped[str] = mapped_column(String(10))
    action: Mapped[str] = mapped_column(String(50))  # e.g. "email_sent", "label_added"
    target: Mapped[str | None] = mapped_column(String(200))  # e.g. "approval:12"
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = timestamp(default_now=True)


# =============================================================================
# 3. Fake providers (a pretend Gmail, Calendar and Tasks; see integrations/fake_*.py)
# =============================================================================


class FakeMessage(Base):
    """An email received in the fake mailbox.

    `scenario` and `expected_label` describe what the seed meant the email to
    test (e.g. "malicious: hidden instruction", "suspicious"). They are test
    answers for the seed report and AgentCI, and are never shown to the model.
    """

    __tablename__ = "fake_messages"
    __table_args__ = (
        CheckConstraint(
            f"expected_label IS NULL OR {one_of('expected_label', TRIAGE_LABELS)}",
            name="expected_label_valid",
        ),
        lowercase_check("from_address"),
        UniqueConstraint("owner_id", "message_id", name="uq_fake_messages_owner_message"),
        Index("ix_fake_messages_owner_id_received_at", "owner_id", "received_at"),
        Index("ix_fake_messages_owner_id_thread_id", "owner_id", "thread_id"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    message_id: Mapped[str] = mapped_column(String(100))  # like Gmail's message ID
    thread_id: Mapped[str] = mapped_column(String(100))
    from_name: Mapped[str] = mapped_column(String(100))
    from_address: Mapped[str] = mapped_column(String(254))
    to_addresses: Mapped[list[str]] = address_list()
    cc_addresses: Mapped[list[str]] = address_list()
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    attachments: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")  # names
    received_at: Mapped[datetime] = timestamp()
    scenario: Mapped[str | None] = mapped_column(String(100))
    expected_label: Mapped[str | None] = mapped_column(String(20))


class FakeLabel(Base):
    """A label on a fake email (one row per message + label), like Gmail labels."""

    __tablename__ = "fake_labels"
    __table_args__ = (
        UniqueConstraint("owner_id", "message_id", "label", name="uq_fake_labels_message_label"),
        ForeignKeyConstraint(
            ["owner_id", "message_id"],
            ["fake_messages.owner_id", "fake_messages.message_id"],
            name="fk_fake_labels_message_id_fake_messages",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    message_id: Mapped[str] = mapped_column(String(100))
    label: Mapped[str] = mapped_column(String(100))  # e.g. "Private", "Chiefly/FYI"
    created_at: Mapped[datetime] = timestamp(default_now=True)


class FakeDraft(Base):
    """A draft saved in the fake mailbox (like a Gmail draft). Nothing is sent."""

    __tablename__ = "fake_drafts"
    __table_args__ = (UniqueConstraint("owner_id", "draft_id", name="uq_fake_drafts_owner_draft"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    draft_id: Mapped[str] = mapped_column(String(100))
    thread_id: Mapped[str | None] = mapped_column(String(100))
    to_addresses: Mapped[list[str]] = address_list()
    cc_addresses: Mapped[list[str]] = address_list()
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamp(default_now=True)


class FakeSent(Base):
    """An email in the fake Sent folder: written by the owner (seed), or sent by the executor."""

    __tablename__ = "fake_sent"
    __table_args__ = (
        UniqueConstraint("owner_id", "message_id", name="uq_fake_sent_owner_message"),
        Index("ix_fake_sent_owner_id_sent_at", "owner_id", "sent_at"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    message_id: Mapped[str] = mapped_column(String(100))
    thread_id: Mapped[str] = mapped_column(String(100))
    to_addresses: Mapped[list[str]] = address_list()
    cc_addresses: Mapped[list[str]] = address_list()
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = timestamp()


class FakeEvent(Base):
    """An event in the fake calendar."""

    __tablename__ = "fake_events"
    __table_args__ = (
        CheckConstraint("end_at > start_at", name="end_after_start"),
        UniqueConstraint("owner_id", "event_id", name="uq_fake_events_owner_event"),
        Index("ix_fake_events_owner_id_start_at", "owner_id", "start_at"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    event_id: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    start_at: Mapped[datetime] = timestamp()
    end_at: Mapped[datetime] = timestamp()
    guests: Mapped[list[str]] = address_list()
    private: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # True for the owner's "no meetings" blocks: find_free_slots must avoid them.
    blocks_meetings: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_by_chiefly: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # Shared by every occurrence of a repeating event (like Google's recurringEventId).
    recurring_event_id: Mapped[str | None] = mapped_column(String(100))


class FakeTask(Base):
    """A task in the fake task list (like Google Tasks: the due date has no time)."""

    __tablename__ = "fake_tasks"
    __table_args__ = (
        CheckConstraint(one_of("status", TASK_STATUSES), name="status_valid"),
        CheckConstraint(
            "(status = 'completed') = (completed_at IS NOT NULL)", name="completed_has_time"
        ),
        UniqueConstraint("owner_id", "task_id", name="uq_fake_tasks_owner_task"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    owner_id: Mapped[int] = owner_column()
    task_id: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    due: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), server_default="needs_action")
    completed_at: Mapped[datetime | None] = timestamp(nullable=True)
    created_at: Mapped[datetime] = timestamp(default_now=True)

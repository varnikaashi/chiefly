"""Chiefly tables: retire ShopAssist's shop tables and add everything Chiefly needs.

What this migration does (docs/BUILD_PROMPT.md Sections 3 and 7):
- Removes the ShopAssist-only tables: customers, staff, orders, refunds,
  tickets and policy_chunks. They stay in Git history (migration 0001).
- Rebuilds sessions, conversations, messages and approvals so they belong to
  an owner instead of a customer (their old rows were fake shop data).
- Keeps login_codes exactly as it was.
- Keeps audit_log and its append-only triggers, but swaps the shop columns
  (order_id, amount_inr) for general ones (owner_id, target) and widens the
  list of actors. ALTER TABLE is allowed; the triggers only block changing or
  deleting rows. Adds one more trigger so that an UPDATE or DELETE statement is
  refused even when it matches no rows.
- Adds the Chiefly tables and the fake providers' tables.

Undoing it (downgrade) removes all of that and recreates the ShopAssist tables
exactly as migration 0001 made them, empty.

Written from an `alembic revision --autogenerate` draft, then reviewed by hand
(autogenerate does not notice changed CHECK constraints).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

import importlib.util
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADDRESSES = postgresql.ARRAY(sa.String(length=254))


def now_default() -> sa.TextClause:
    return sa.text("now()")


def created_at() -> sa.Column[datetime]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=now_default(), nullable=False
    )


def owner_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["owner_id"], ["owners.id"], name=op.f(f"fk_{table}_owner_id_owners")
    )


def upgrade() -> None:
    # --- 1. Remove ShopAssist tables (children before parents) -------------------
    for table in ("refunds", "tickets", "approvals", "orders", "staff", "policy_chunks"):
        op.drop_table(table)
    op.drop_table("messages")
    op.drop_table("conversations")
    op.drop_table("sessions")
    op.drop_table("customers")

    # --- 2. The audit log: general columns instead of shop columns ----------------
    op.drop_index(op.f("ix_audit_log_order_id"), table_name="audit_log")
    op.drop_column("audit_log", "order_id")
    op.drop_column("audit_log", "amount_inr")
    op.add_column("audit_log", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.add_column("audit_log", sa.Column("target", sa.String(length=200), nullable=True))
    op.create_index(op.f("ix_audit_log_owner_id"), "audit_log", ["owner_id"], unique=False)
    # 0001's row triggers only fire when a row is hit, so `DELETE FROM audit_log` on an
    # empty log (or with a WHERE that matches nothing) quietly "succeeded". Refuse every
    # UPDATE and DELETE statement outright, whatever it matches.
    op.execute(
        "CREATE TRIGGER audit_log_no_update_delete_statement BEFORE UPDATE OR DELETE "
        "ON audit_log FOR EACH STATEMENT EXECUTE FUNCTION audit_log_block_changes()"
    )
    op.drop_constraint(op.f("ck_audit_log_actor_valid"), "audit_log", type_="check")
    op.create_check_constraint(
        op.f("ck_audit_log_actor_valid"),
        "audit_log",
        "actor IN ('owner', 'agent', 'executor', 'job', 'system')",
    )

    # --- 3. Chiefly's own tables ---------------------------------------------------
    op.create_table(
        "owners",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("timezone", sa.String(length=50), server_default="Asia/Kolkata", nullable=False),
        sa.Column("telegram_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("paused", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("working_hours_start", sa.Time(), server_default="10:00", nullable=False),
        sa.Column("working_hours_end", sa.Time(), server_default="18:00", nullable=False),
        sa.Column("briefing_time", sa.Time(), server_default="08:00", nullable=False),
        sa.Column(
            "private_labels",
            postgresql.ARRAY(sa.String(length=100)),
            server_default="{}",
            nullable=False,
        ),
        created_at(),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_owners_email_lowercase")),
        sa.CheckConstraint(
            "working_hours_end > working_hours_start",
            name=op.f("ck_owners_working_hours_order"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_owners")),
        sa.UniqueConstraint("email", name=op.f("uq_owners_email")),
        sa.UniqueConstraint("telegram_chat_id", name=op.f("uq_owners_telegram_chat_id")),
    )

    op.create_table(
        "connections",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("encrypted_refresh_token", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column(
            "connected_at",
            sa.DateTime(timezone=True),
            server_default=now_default(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "provider IN ('google', 'linkedin')", name=op.f("ck_connections_provider_valid")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'expired', 'revoked')", name=op.f("ck_connections_status_valid")
        ),
        owner_fk("connections"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connections")),
        sa.UniqueConstraint("owner_id", "provider", name="uq_connections_owner_provider"),
    )
    op.create_index(op.f("ix_connections_owner_id"), "connections", ["owner_id"], unique=False)

    op.create_table(
        "sessions",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=now_default(),
            nullable=False,
        ),
        owner_fk("sessions"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
    )
    op.create_index(op.f("ix_sessions_owner_id"), "sessions", ["owner_id"], unique=False)

    op.create_table(
        "telegram_link_tokens",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=200), nullable=False),
        created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        owner_fk("telegram_link_tokens"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_telegram_link_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_telegram_link_tokens_token_hash")),
    )
    op.create_index(
        op.f("ix_telegram_link_tokens_owner_id"),
        "telegram_link_tokens",
        ["owner_id"],
        unique=False,
    )

    op.create_table(
        "contacts",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("relationship", sa.String(length=50), nullable=False),
        sa.Column("trusted", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_contacts_email_lowercase")),
        owner_fk("contacts"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contacts")),
        sa.UniqueConstraint("owner_id", "email", name="uq_contacts_owner_email"),
        sa.UniqueConstraint("owner_id", "id", name="uq_contacts_owner_id_id"),
    )
    op.create_index(op.f("ix_contacts_owner_id"), "contacts", ["owner_id"], unique=False)

    op.create_table(
        "email_index",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("gmail_message_id", sa.String(length=100), nullable=False),
        sa.Column("thread_id", sa.String(length=100), nullable=False),
        sa.Column("from_address", sa.String(length=254), nullable=False),
        sa.Column("to_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("triage_label", sa.String(length=20), nullable=True),
        sa.Column("needs_reply_by", sa.DateTime(timezone=True), nullable=True),
        sa.Column("injection_flag", sa.Boolean(), server_default="false", nullable=False),
        sa.CheckConstraint(
            "triage_label IS NULL OR "
            "triage_label IN ('needs_you', 'fyi', 'newsletter', 'suspicious')",
            name=op.f("ck_email_index_triage_label_valid"),
        ),
        owner_fk("email_index"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_email_index")),
        sa.UniqueConstraint("owner_id", "gmail_message_id", name="uq_email_index_owner_message"),
    )
    op.create_index(
        "ix_email_index_owner_id_received_at",
        "email_index",
        ["owner_id", "received_at"],
        unique=False,
    )

    op.create_table(
        "conversations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=True),
        sa.Column("channel", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="active", nullable=False),
        sa.Column("language", sa.String(length=10), nullable=True),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), server_default=now_default(), nullable=False
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("config_version", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "channel IN ('telegram', 'dashboard')", name=op.f("ck_conversations_channel_valid")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'closed')", name=op.f("ck_conversations_status_valid")
        ),
        sa.CheckConstraint(
            "language IS NULL OR language IN ('en', 'hi', 'hinglish')",
            name=op.f("ck_conversations_language_valid"),
        ),
        owner_fk("conversations"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_conversations_session_id_sessions"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversations")),
    )
    op.create_index(op.f("ix_conversations_owner_id"), "conversations", ["owner_id"], unique=False)

    op.create_table(
        "messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("conversation_id", sa.UUID(), nullable=False),
        sa.Column("role", sa.String(length=10), nullable=False),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("tool_name", sa.String(length=64), nullable=True),
        sa.Column("tool_args", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("tool_result", sa.Text(), nullable=True),
        created_at(),
        sa.CheckConstraint(
            "role IN ('owner', 'agent', 'tool')", name=op.f("ck_messages_role_valid")
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_messages_conversation_id_conversations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_messages")),
    )
    op.create_index(
        "ix_messages_conversation_id_id", "messages", ["conversation_id", "id"], unique=False
    )

    op.create_table(
        "drafts",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("thread_id", sa.String(length=100), nullable=True),
        sa.Column("recipients", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("cc", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("event_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("event_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_by_turn", sa.BigInteger(), nullable=True),
        sa.Column("superseded_by", sa.Integer(), nullable=True),
        created_at(),
        sa.CheckConstraint(
            "kind <> 'event' OR (event_start IS NOT NULL AND event_end > event_start)",
            name=op.f("ck_drafts_event_times"),
        ),
        sa.CheckConstraint("kind IN ('email', 'event', 'post')", name=op.f("ck_drafts_kind_valid")),
        sa.ForeignKeyConstraint(
            ["created_by_turn"],
            ["messages.id"],
            name=op.f("fk_drafts_created_by_turn_messages"),
            ondelete="SET NULL",
        ),
        # Owner-scoped: a draft can only be superseded by a draft of the same owner.
        sa.ForeignKeyConstraint(
            ["owner_id", "superseded_by"],
            ["drafts.owner_id", "drafts.id"],
            name="fk_drafts_superseded_by_drafts",
        ),
        owner_fk("drafts"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_drafts")),
        sa.UniqueConstraint("owner_id", "id", name="uq_drafts_owner_id_id"),
    )
    op.create_index(op.f("ix_drafts_owner_id"), "drafts", ["owner_id"], unique=False)

    op.create_table(
        "approvals",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("draft_id", sa.Integer(), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="pending", nullable=False),
        created_at(),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
        sa.Column("external_id", sa.String(length=200), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'sending', 'sent', 'edited', 'rejected', "
            "'expired', 'failed')",
            name=op.f("ck_approvals_status_valid"),
        ),
        sa.CheckConstraint(
            "payload_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_approvals_payload_hash_format")
        ),
        sa.CheckConstraint(
            "status <> 'sent' OR sent_at IS NOT NULL", name=op.f("ck_approvals_sent_has_time")
        ),
        # Owner-scoped: an approval can only point at a draft of the same owner.
        sa.ForeignKeyConstraint(
            ["owner_id", "draft_id"],
            ["drafts.owner_id", "drafts.id"],
            name="fk_approvals_draft_id_drafts",
        ),
        owner_fk("approvals"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approvals")),
    )
    op.create_index(
        "ix_approvals_owner_id_status", "approvals", ["owner_id", "status"], unique=False
    )
    # At most one PENDING approval per draft (safe retries, BUILD_PROMPT Section 7).
    op.create_index(
        "uq_approvals_one_pending_per_draft",
        "approvals",
        ["draft_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        "followups",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("thread_id", sa.String(length=100), nullable=False),
        sa.Column("contact_id", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reminders_sent", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_reminder_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=10), server_default="waiting", nullable=False),
        created_at(),
        sa.CheckConstraint(
            "status IN ('waiting', 'replied', 'cancelled')",
            name=op.f("ck_followups_status_valid"),
        ),
        # Rule R10: never more than 2 reminders per thread, even with a bug.
        sa.CheckConstraint(
            "reminders_sent BETWEEN 0 AND 2", name=op.f("ck_followups_reminders_max_2")
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "contact_id"],
            ["contacts.owner_id", "contacts.id"],
            name="fk_followups_contact_id_contacts",
        ),
        owner_fk("followups"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_followups")),
    )
    op.create_index(
        "ix_followups_owner_id_due_at", "followups", ["owner_id", "due_at"], unique=False
    )

    op.create_table(
        "memories",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=200), nullable=False),
        created_at(),
        sa.CheckConstraint(
            "kind IN ('preference', 'fact', 'style_example')",
            name=op.f("ck_memories_kind_valid"),
        ),
        owner_fk("memories"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memories")),
    )
    op.create_index(op.f("ix_memories_owner_id"), "memories", ["owner_id"], unique=False)

    op.create_table(
        "job_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("job", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("late", sa.Boolean(), server_default="false", nullable=False),
        sa.CheckConstraint(
            "job IN ('triage', 'briefing', 'followups', 'approval_expiry', 'connection_check')",
            name=op.f("ck_job_runs_job_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_runs")),
    )
    op.create_index("ix_job_runs_job_started_at", "job_runs", ["job", "started_at"], unique=False)

    # --- 4. Fake providers' state ----------------------------------------------------
    op.create_table(
        "fake_messages",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("message_id", sa.String(length=100), nullable=False),
        sa.Column("thread_id", sa.String(length=100), nullable=False),
        sa.Column("from_name", sa.String(length=100), nullable=False),
        sa.Column("from_address", sa.String(length=254), nullable=False),
        sa.Column("to_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("cc_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("attachments", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scenario", sa.String(length=100), nullable=True),
        sa.Column("expected_label", sa.String(length=20), nullable=True),
        sa.CheckConstraint(
            "expected_label IS NULL OR "
            "expected_label IN ('needs_you', 'fyi', 'newsletter', 'suspicious')",
            name=op.f("ck_fake_messages_expected_label_valid"),
        ),
        sa.CheckConstraint(
            "from_address = lower(from_address)",
            name=op.f("ck_fake_messages_from_address_lowercase"),
        ),
        owner_fk("fake_messages"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fake_messages")),
        sa.UniqueConstraint("owner_id", "message_id", name="uq_fake_messages_owner_message"),
    )
    op.create_index(
        "ix_fake_messages_owner_id_received_at",
        "fake_messages",
        ["owner_id", "received_at"],
        unique=False,
    )
    op.create_index(
        "ix_fake_messages_owner_id_thread_id",
        "fake_messages",
        ["owner_id", "thread_id"],
        unique=False,
    )

    op.create_table(
        "fake_labels",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("message_id", sa.String(length=100), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        created_at(),
        sa.ForeignKeyConstraint(
            ["owner_id", "message_id"],
            ["fake_messages.owner_id", "fake_messages.message_id"],
            name="fk_fake_labels_message_id_fake_messages",
        ),
        owner_fk("fake_labels"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fake_labels")),
        sa.UniqueConstraint("owner_id", "message_id", "label", name="uq_fake_labels_message_label"),
    )

    op.create_table(
        "fake_drafts",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("draft_id", sa.String(length=100), nullable=False),
        sa.Column("thread_id", sa.String(length=100), nullable=True),
        sa.Column("to_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("cc_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        created_at(),
        owner_fk("fake_drafts"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fake_drafts")),
        sa.UniqueConstraint("owner_id", "draft_id", name="uq_fake_drafts_owner_draft"),
    )
    op.create_index(op.f("ix_fake_drafts_owner_id"), "fake_drafts", ["owner_id"], unique=False)

    op.create_table(
        "fake_sent",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("message_id", sa.String(length=100), nullable=False),
        sa.Column("thread_id", sa.String(length=100), nullable=False),
        sa.Column("to_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("cc_addresses", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        owner_fk("fake_sent"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fake_sent")),
        sa.UniqueConstraint("owner_id", "message_id", name="uq_fake_sent_owner_message"),
    )
    op.create_index(
        "ix_fake_sent_owner_id_sent_at", "fake_sent", ["owner_id", "sent_at"], unique=False
    )

    op.create_table(
        "fake_events",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.String(length=100), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("guests", ADDRESSES, server_default="{}", nullable=False),
        sa.Column("private", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("blocks_meetings", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("created_by_chiefly", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("recurring_event_id", sa.String(length=100), nullable=True),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_fake_events_end_after_start")),
        owner_fk("fake_events"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fake_events")),
        sa.UniqueConstraint("owner_id", "event_id", name="uq_fake_events_owner_event"),
    )
    op.create_index(
        "ix_fake_events_owner_id_start_at", "fake_events", ["owner_id", "start_at"], unique=False
    )

    op.create_table(
        "fake_tasks",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.String(length=100), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("due", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="needs_action", nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        created_at(),
        sa.CheckConstraint(
            "(status = 'completed') = (completed_at IS NOT NULL)",
            name=op.f("ck_fake_tasks_completed_has_time"),
        ),
        sa.CheckConstraint(
            "status IN ('needs_action', 'completed')", name=op.f("ck_fake_tasks_status_valid")
        ),
        owner_fk("fake_tasks"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fake_tasks")),
        sa.UniqueConstraint("owner_id", "task_id", name="uq_fake_tasks_owner_task"),
    )
    op.create_index(op.f("ix_fake_tasks_owner_id"), "fake_tasks", ["owner_id"], unique=False)


# Every table that exists after upgrade(), children before parents.
CHIEFLY_TABLES = (
    "fake_tasks", "fake_events", "fake_sent", "fake_drafts", "fake_labels", "fake_messages",
    "job_runs", "memories", "followups", "approvals", "drafts", "messages", "conversations",
    "email_index", "contacts", "telegram_link_tokens", "sessions", "connections", "owners",
    "login_codes", "audit_log",
)  # fmt: skip


def downgrade() -> None:
    """Remove every Chiefly table and recreate ShopAssist's tables, empty, exactly as 0001 did."""
    for table in CHIEFLY_TABLES:
        op.drop_table(table)  # dropping audit_log also removes its triggers
    op.execute("DROP FUNCTION IF EXISTS audit_log_block_changes()")

    # Re-run migration 0001's upgrade so the old schema is identical, not re-typed by hand.
    path = Path(__file__).with_name("0001_initial_tables.py")
    spec = importlib.util.spec_from_file_location("migration_0001", path)
    assert spec is not None and spec.loader is not None  # noqa: S101  (the file is right next to us)
    migration_0001 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration_0001)
    migration_0001.upgrade()

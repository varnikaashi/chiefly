"""Tests that the database itself refuses bad data.

These rules are enforced by Postgres (constraints, indexes and triggers), so
they hold even if some Python code has a bug.
"""

from datetime import timedelta

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, delete, inspect, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from db.models import (
    Approval,
    AuditLog,
    Base,
    Contact,
    Conversation,
    Draft,
    Followup,
    Message,
    Owner,
)

HASH = "a" * 64  # a well-formed SHA-256 hex digest

CHIEFLY_TABLES = {
    "owners", "connections", "login_codes", "sessions", "telegram_link_tokens", "contacts",
    "email_index", "drafts", "approvals", "followups", "conversations", "messages", "memories",
    "job_runs", "audit_log", "fake_messages", "fake_labels", "fake_drafts", "fake_sent",
    "fake_events", "fake_tasks", "llm_calls",
}  # fmt: skip
SHOPASSIST_TABLES = {
    "customers", "staff", "orders", "refunds", "login_codes", "sessions", "conversations",
    "messages", "approvals", "tickets", "audit_log", "policy_chunks",
}  # fmt: skip


async def make_owner(db: AsyncSession, email: str = "owner@example.com") -> Owner:
    owner = Owner(name="Test Owner", email=email)
    db.add(owner)
    await db.flush()
    return owner


async def make_draft(db: AsyncSession, owner: Owner, **overrides: object) -> Draft:
    values: dict[str, object] = {
        "owner_id": owner.id,
        "kind": "email",
        "recipients": ["friend@example.com"],
        "subject": "Hello",
        "body": "Hi there",
    }
    values.update(overrides)
    draft = Draft(**values)
    db.add(draft)
    await db.flush()
    return draft


async def refused(db: AsyncSession, row: object) -> None:
    """Assert that the database refuses to save `row`."""
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(row)
            await db.flush()


# --- Schema -----------------------------------------------------------------------


def test_models_match_migrations(migrated_db: str) -> None:
    """The tables created by the migrations are exactly the ones described in db/models.py."""
    engine = create_engine(migrated_db)
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    engine.dispose()
    assert differences == []


async def test_all_chiefly_tables_exist_and_shop_tables_are_gone(db: AsyncSession) -> None:
    rows = await db.execute(
        text(
            "SELECT tablename FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
        )
    )
    assert {row[0] for row in rows} == CHIEFLY_TABLES


async def test_pgvector_extension_is_installed(db: AsyncSession) -> None:
    installed = await db.scalar(text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'"))
    assert installed == 1


def test_migration_0002_can_be_undone_and_redone(migrated_db: str) -> None:
    """Undoing 0002 brings back the ShopAssist tables (empty); redoing it gives Chiefly's."""
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", migrated_db.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    engine = create_engine(migrated_db)

    def tables() -> set[str]:
        with engine.connect() as connection:
            return set(inspect(connection).get_table_names()) - {"alembic_version"}

    try:
        command.downgrade(config, "0001")
        assert tables() == SHOPASSIST_TABLES
    finally:
        command.upgrade(config, "head")  # always leave the test database as the others expect
    assert tables() == CHIEFLY_TABLES
    engine.dispose()


# --- Owners and contacts ------------------------------------------------------------


async def test_owner_defaults_match_the_spec(db: AsyncSession) -> None:
    owner = await make_owner(db)
    await db.refresh(owner)
    assert owner.timezone == "Asia/Kolkata"
    assert owner.paused is False
    assert (owner.working_hours_start.hour, owner.working_hours_end.hour) == (10, 18)
    assert owner.briefing_time.hour == 8


async def test_owner_email_must_be_lowercase(db: AsyncSession) -> None:
    await refused(db, Owner(name="X", email="Mixed@Example.com"))


async def test_working_hours_must_end_after_they_start(db: AsyncSession) -> None:
    from datetime import time

    owner = Owner(
        name="X", email="x@example.com", working_hours_start=time(18), working_hours_end=time(10)
    )
    await refused(db, owner)


async def test_contact_email_is_unique_per_owner(db: AsyncSession) -> None:
    owner = await make_owner(db)
    other = await make_owner(db, "other@example.com")
    db.add(Contact(owner_id=owner.id, name="A", email="a@example.com", relationship="friend"))
    # A different owner may save the same person.
    db.add(Contact(owner_id=other.id, name="A", email="a@example.com", relationship="friend"))
    await db.flush()
    await refused(
        db, Contact(owner_id=owner.id, name="A2", email="a@example.com", relationship="friend")
    )


# --- Drafts and approvals ---------------------------------------------------------------


async def test_event_draft_needs_start_before_end(db: AsyncSession) -> None:
    owner = await make_owner(db)
    start = clock.now()
    await refused(
        db,
        Draft(owner_id=owner.id, kind="event", body="x", event_start=start, event_end=start),
    )
    await refused(db, Draft(owner_id=owner.id, kind="event", body="x"))


async def test_unknown_draft_kind_is_refused(db: AsyncSession) -> None:
    owner = await make_owner(db)
    await refused(db, Draft(owner_id=owner.id, kind="sms", body="x"))


async def test_only_one_pending_approval_per_draft(db: AsyncSession) -> None:
    """Retries and races can never create two pending approvals for the same draft."""
    owner = await make_owner(db)
    draft = await make_draft(db, owner)
    first = Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=HASH)
    db.add(first)
    await db.flush()
    await refused(db, Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=HASH))

    # Once the first one is decided, a new pending approval is allowed again.
    first.status = "rejected"
    await db.flush()
    db.add(Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=HASH))
    await db.flush()


async def test_approval_cannot_point_at_another_owners_draft(db: AsyncSession) -> None:
    owner = await make_owner(db)
    stranger = await make_owner(db, "stranger@example.com")
    their_draft = await make_draft(db, stranger)
    await refused(db, Approval(owner_id=owner.id, draft_id=their_draft.id, payload_hash=HASH))


async def test_draft_cannot_be_superseded_by_another_owners_draft(db: AsyncSession) -> None:
    owner = await make_owner(db)
    stranger = await make_owner(db, "stranger@example.com")
    their_draft = await make_draft(db, stranger)
    mine = await make_draft(db, owner)
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await db.execute(
                update(Draft).where(Draft.id == mine.id).values(superseded_by=their_draft.id)
            )


@pytest.mark.parametrize("bad_hash", ["", "abc", "A" * 64, "g" * 64, "a" * 63])
async def test_payload_hash_must_be_a_sha256_hex_digest(db: AsyncSession, bad_hash: str) -> None:
    owner = await make_owner(db)
    draft = await make_draft(db, owner)
    await refused(db, Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=bad_hash))


async def test_sent_approval_needs_a_sent_time(db: AsyncSession) -> None:
    owner = await make_owner(db)
    draft = await make_draft(db, owner)
    await refused(
        db, Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=HASH, status="sent")
    )


async def test_unknown_approval_status_is_refused(db: AsyncSession) -> None:
    owner = await make_owner(db)
    draft = await make_draft(db, owner)
    await refused(
        db, Approval(owner_id=owner.id, draft_id=draft.id, payload_hash=HASH, status="maybe")
    )


# --- Follow-ups (rule R10) ---------------------------------------------------------------


async def make_contact(db: AsyncSession, owner: Owner) -> Contact:
    contact = Contact(
        owner_id=owner.id, name="Ananya", email=f"ananya.{owner.id}@example.com",
        relationship="teammate",
    )  # fmt: skip
    db.add(contact)
    await db.flush()
    return contact


async def test_at_most_two_reminders_per_followup(db: AsyncSession) -> None:
    owner = await make_owner(db)
    contact = await make_contact(db, owner)
    followup = Followup(
        owner_id=owner.id, thread_id="thr-1", contact_id=contact.id, due_at=clock.now()
    )
    db.add(followup)
    await db.flush()
    followup.reminders_sent = 2
    await db.flush()  # two is fine
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await db.execute(
                update(Followup).where(Followup.id == followup.id).values(reminders_sent=3)
            )


async def test_followup_contact_must_belong_to_the_same_owner(db: AsyncSession) -> None:
    owner = await make_owner(db)
    stranger = await make_owner(db, "stranger@example.com")
    their_contact = await make_contact(db, stranger)
    await refused(
        db,
        Followup(
            owner_id=owner.id, thread_id="thr-1", contact_id=their_contact.id, due_at=clock.now()
        ),
    )


# --- Conversations ------------------------------------------------------------------------


async def test_conversation_channel_must_be_telegram_or_dashboard(db: AsyncSession) -> None:
    owner = await make_owner(db)
    await refused(db, Conversation(owner_id=owner.id, channel="whatsapp", config_version="v1"))


async def test_deleting_a_conversation_keeps_its_drafts(db: AsyncSession) -> None:
    """Old chats may be deleted; the drafts (and so approvals) they produced stay."""
    owner = await make_owner(db)
    conversation = Conversation(owner_id=owner.id, channel="telegram", config_version="v1")
    db.add(conversation)
    await db.flush()
    message = Message(conversation_id=conversation.id, role="owner", content="Reply to Rahul")
    db.add(message)
    await db.flush()
    draft = await make_draft(db, owner, created_by_turn=message.id)
    draft_id = draft.id

    await db.execute(delete(Conversation).where(Conversation.id == conversation.id))
    db.expire_all()  # force fresh reads from the database

    assert await db.scalar(text("SELECT count(*) FROM messages")) == 0
    kept = await db.scalar(select(Draft).where(Draft.id == draft_id))
    assert kept is not None
    assert kept.created_by_turn is None


async def test_message_role_must_be_owner_agent_or_tool(db: AsyncSession) -> None:
    owner = await make_owner(db)
    conversation = Conversation(owner_id=owner.id, channel="telegram", config_version="v1")
    db.add(conversation)
    await db.flush()
    await refused(db, Message(conversation_id=conversation.id, role="customer", content="x"))


async def test_timestamps_keep_their_timezone(db: AsyncSession) -> None:
    owner = await make_owner(db)
    due = clock.now() + timedelta(days=3)
    contact = await make_contact(db, owner)
    followup = Followup(owner_id=owner.id, thread_id="thr-1", contact_id=contact.id, due_at=due)
    db.add(followup)
    await db.flush()
    followup_id = followup.id
    db.expire(followup)
    reloaded = await db.scalar(select(Followup).where(Followup.id == followup_id))
    assert reloaded is not None
    assert reloaded.due_at.tzinfo is not None
    assert reloaded.due_at == due  # same moment in time


# --- Audit log (append-only) ----------------------------------------------------------------


async def test_audit_log_accepts_new_entries(db: AsyncSession) -> None:
    db.add(AuditLog(owner_id=1, actor="executor", action="email_sent", target="approval:7777"))
    await db.flush()
    # Other tests may have committed audit rows (they can never be deleted), so filter.
    count = await db.scalar(text("SELECT count(*) FROM audit_log WHERE target = 'approval:7777'"))
    assert count == 1


async def test_audit_log_actor_must_be_known(db: AsyncSession) -> None:
    await refused(db, AuditLog(actor="staff", action="refund_issued"))


async def test_audit_log_cannot_be_edited(db: AsyncSession) -> None:
    db.add(AuditLog(actor="executor", action="email_sent", target="approval:1"))
    await db.flush()
    with pytest.raises(DBAPIError, match="append-only: UPDATE"):
        async with db.begin_nested():
            await db.execute(update(AuditLog).values(target="approval:2"))


async def test_audit_log_cannot_be_deleted(db: AsyncSession) -> None:
    db.add(AuditLog(actor="executor", action="email_sent", target="approval:1"))
    await db.flush()
    with pytest.raises(DBAPIError, match="append-only: DELETE"):
        async with db.begin_nested():
            await db.execute(delete(AuditLog))


async def test_audit_log_refuses_delete_and_update_even_when_nothing_matches(
    db: AsyncSession,
) -> None:
    """`DELETE FROM audit_log` must fail even on an empty log, not quietly delete 0 rows."""
    with pytest.raises(DBAPIError, match="append-only: DELETE"):
        async with db.begin_nested():
            await db.execute(delete(AuditLog).where(AuditLog.id < 0))
    with pytest.raises(DBAPIError, match="append-only: UPDATE"):
        async with db.begin_nested():
            await db.execute(update(AuditLog).where(AuditLog.id < 0).values(action="x"))


async def test_audit_log_cannot_be_truncated(db: AsyncSession) -> None:
    with pytest.raises(DBAPIError, match="append-only: TRUNCATE"):
        async with db.begin_nested():
            await db.execute(text("TRUNCATE audit_log"))

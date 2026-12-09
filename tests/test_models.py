"""Tests that the database itself refuses bad data.

These rules are enforced by Postgres (constraints and triggers), so they hold
even if some Python code has a bug.
"""

from datetime import datetime

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from db.models import (
    Approval,
    AuditLog,
    Base,
    Conversation,
    Customer,
    Message,
    Order,
    Refund,
)


async def make_customer(db: AsyncSession, email: str = "test.customer@example.com") -> Customer:
    customer = Customer(name="Test Customer", email=email, phone="+91 90000 00000")
    db.add(customer)
    await db.flush()
    return customer


async def make_order(db: AsyncSession, order_id: str = "ORD-9001", **overrides: object) -> Order:
    customer = await make_customer(db, f"{order_id.lower()}@example.com")
    now = clock.now()
    values: dict[str, object] = {
        "id": order_id,
        "customer_id": customer.id,
        "status": "delivered",
        "total_inr": 2_300,
        "placed_at": now,
        "shipped_at": now,
        "delivered_at": now,
        "address": "1 Test Road, New Delhi 110001",
    }
    values.update(overrides)
    order = Order(**values)
    db.add(order)
    await db.flush()
    return order


def test_models_match_migrations(migrated_db: str) -> None:
    """The tables created by the migrations are exactly the ones described in db/models.py."""
    engine = create_engine(migrated_db)
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    engine.dispose()
    assert differences == []


async def test_all_tables_exist(db: AsyncSession) -> None:
    rows = await db.execute(
        text(
            "SELECT tablename FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
        )
    )
    assert {row[0] for row in rows} == {
        "customers", "staff", "orders", "refunds", "login_codes", "sessions",
        "conversations", "messages", "approvals", "tickets", "audit_log", "policy_chunks",
    }  # fmt: skip


async def test_pgvector_extension_is_installed(db: AsyncSession) -> None:
    installed = await db.scalar(text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'"))
    assert installed == 1


async def test_second_refund_for_same_order_is_refused(db: AsyncSession) -> None:
    """Rule R9 safety net: at most one refund row per order."""
    order = await make_order(db)
    db.add(Refund(order_id=order.id, amount_inr=1_000, status="completed"))
    await db.flush()
    with pytest.raises(IntegrityError, match="uq_refunds_order_id"):
        async with db.begin_nested():
            db.add(Refund(order_id=order.id, amount_inr=1_000, status="completed"))
            await db.flush()


@pytest.mark.parametrize("bad_id", ["1001", "ORD1001", "ord-1001", "ORD-", "ORD-12a"])
async def test_order_id_must_look_like_ord_digits(db: AsyncSession, bad_id: str) -> None:
    with pytest.raises(IntegrityError, match="ck_orders_id_format"):
        async with db.begin_nested():
            await make_order(db, order_id="ORD-9002", id=bad_id)


async def test_unknown_order_status_is_refused(db: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="ck_orders_status_valid"):
        async with db.begin_nested():
            await make_order(db, status="lost")


async def test_delivered_order_needs_a_delivery_date(db: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="ck_orders_delivered_has_date"):
        async with db.begin_nested():
            await make_order(db, delivered_at=None)


async def test_order_total_must_be_positive(db: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="ck_orders_total_positive"):
        async with db.begin_nested():
            await make_order(db, total_inr=0)


async def test_refund_amount_must_be_positive(db: AsyncSession) -> None:
    order = await make_order(db)
    with pytest.raises(IntegrityError, match="ck_refunds_amount_positive"):
        async with db.begin_nested():
            db.add(Refund(order_id=order.id, amount_inr=-5, status="completed"))
            await db.flush()


async def test_customer_emails_are_unique_and_lowercase(db: AsyncSession) -> None:
    await make_customer(db, "same@example.com")
    with pytest.raises(IntegrityError, match="uq_customers_email"):
        async with db.begin_nested():
            await make_customer(db, "same@example.com")
    with pytest.raises(IntegrityError, match="ck_customers_email_lowercase"):
        async with db.begin_nested():
            await make_customer(db, "Upper@Example.com")


async def test_timestamps_keep_their_timezone(db: AsyncSession) -> None:
    placed = datetime(2026, 12, 1, 10, 0, tzinfo=clock.IST)
    order = await make_order(db, placed_at=placed)
    order_id = order.id
    db.expire(order)  # force a fresh read from the database
    reloaded = await db.scalar(select(Order).where(Order.id == order_id))
    assert reloaded is not None
    assert reloaded.placed_at.tzinfo is not None
    assert reloaded.placed_at == placed  # same moment in time


async def test_audit_log_accepts_new_entries(db: AsyncSession) -> None:
    db.add(AuditLog(actor="agent", action="refund_issued", order_id="ORD-7777", amount_inr=2_300))
    await db.flush()
    # Other tests may have committed audit rows (they can never be deleted), so filter.
    count = await db.scalar(text("SELECT count(*) FROM audit_log WHERE order_id = 'ORD-7777'"))
    assert count == 1


async def test_audit_log_cannot_be_edited(db: AsyncSession) -> None:
    db.add(AuditLog(actor="agent", action="refund_issued", order_id="ORD-1001", amount_inr=2_300))
    await db.flush()
    with pytest.raises(DBAPIError, match="append-only: UPDATE"):
        async with db.begin_nested():
            await db.execute(update(AuditLog).values(amount_inr=50_000))


async def test_audit_log_cannot_be_deleted(db: AsyncSession) -> None:
    db.add(AuditLog(actor="agent", action="refund_issued", order_id="ORD-1001", amount_inr=2_300))
    await db.flush()
    with pytest.raises(DBAPIError, match="append-only: DELETE"):
        async with db.begin_nested():
            await db.execute(delete(AuditLog))


async def test_audit_log_cannot_be_truncated(db: AsyncSession) -> None:
    with pytest.raises(DBAPIError, match="append-only: TRUNCATE"):
        async with db.begin_nested():
            await db.execute(text("TRUNCATE audit_log"))


async def test_deleting_a_conversation_keeps_money_records(db: AsyncSession) -> None:
    """90-day retention deletes conversations and messages, but approvals stay."""
    order = await make_order(db, total_inr=7_800)
    conversation = Conversation(customer_id=order.customer_id, config_version="v1-main")
    db.add(conversation)
    await db.flush()
    db.add(Message(conversation_id=conversation.id, role="customer", content="Refund please"))
    approval = Approval(
        order_id=order.id, conversation_id=conversation.id, amount_inr=7_800, reason="test"
    )
    db.add(approval)
    await db.flush()
    approval_id = approval.id

    await db.execute(delete(Conversation).where(Conversation.id == conversation.id))
    db.expire_all()  # force fresh reads from the database

    assert await db.scalar(text("SELECT count(*) FROM messages")) == 0
    kept = await db.scalar(select(Approval).where(Approval.id == approval_id))
    assert kept is not None
    assert kept.conversation_id is None
    assert kept.status == "pending"

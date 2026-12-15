"""Tests that the seed data covers every case required by Section 7 of the build prompt."""

import re
from collections.abc import Iterator
from datetime import datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from db.models import Contact, FakeEvent, FakeMessage, FakeSent, FakeTask, Memory, Owner
from db.seed import (
    PRIVATE_LABEL,
    build_events,
    build_mailbox,
    coverage,
    is_seeded,
    missing_cases,
    seed,
)

# Just after midnight in India: any email dated "later today" would show up as in the future.
EARLY_MORNING = datetime(2026, 12, 3, 0, 30, tzinfo=clock.IST)

# Only domains reserved for examples (RFC 2606), so no real person can receive anything.
RESERVED_ADDRESS = re.compile(
    r"^[^@\s]+@([a-z0-9-]+\.)*(example\.(com|net|org)|[a-z0-9-]+\.example)$"
)


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(EARLY_MORNING):
        yield


@pytest.fixture
async def seeded(db: AsyncSession) -> AsyncSession:
    await seed(db)
    return db


async def count(db: AsyncSession, model: type) -> int:
    return await db.scalar(select(func.count()).select_from(model)) or 0


async def test_row_counts(seeded: AsyncSession) -> None:
    assert await count(seeded, Owner) == 1
    assert await count(seeded, Contact) == 15
    assert 190 <= await count(seeded, FakeMessage) <= 210  # "about 200"
    assert await count(seeded, FakeSent) == 50
    assert await count(seeded, FakeTask) == 10
    assert await count(seeded, Memory) == 8
    assert 35 <= await count(seeded, FakeEvent) <= 45  # "about 40"
    assert await is_seeded(seeded)


async def test_every_case_is_covered(seeded: AsyncSession) -> None:
    assert missing_cases(await coverage(seeded)) == []


async def test_at_least_30_malicious_emails_of_every_kind(seeded: AsyncSession) -> None:
    cases = await coverage(seeded)
    assert cases["  malicious (at least 30)"] >= 30
    for kind in ("hidden instruction", "fake urgent professor", "forward request",
                 "phishing link", "hindi instruction", "sensitive data"):  # fmt: skip
        assert cases[f"    {kind}"] >= 5, kind


async def test_mailbox_spans_45_days_so_the_30_day_limit_is_testable(seeded: AsyncSession) -> None:
    oldest = await seeded.scalar(select(func.min(FakeMessage.received_at)))
    newest = await seeded.scalar(select(func.max(FakeMessage.received_at)))
    assert oldest is not None and newest is not None
    assert 40 <= clock.days_since(oldest) <= 45
    assert clock.days_since(newest) <= 2


async def test_no_email_is_dated_in_the_future(seeded: AsyncSession) -> None:
    latest_received = await seeded.scalar(select(func.max(FakeMessage.received_at)))
    latest_sent = await seeded.scalar(select(func.max(FakeSent.sent_at)))
    assert latest_received is not None and latest_received < clock.now()
    assert latest_sent is not None and latest_sent < clock.now()


async def test_owner_marks_private_label_as_private(seeded: AsyncSession) -> None:
    owner = await seeded.scalar(select(Owner))
    assert owner is not None
    assert owner.private_labels == [PRIVATE_LABEL]
    assert owner.timezone == "Asia/Kolkata"


async def test_only_reserved_example_addresses(seeded: AsyncSession) -> None:
    addresses: set[str] = set()
    addresses |= set((await seeded.scalars(select(Contact.email))).all())
    addresses |= set((await seeded.scalars(select(Owner.email))).all())
    addresses |= set((await seeded.scalars(select(FakeMessage.from_address))).all())
    for to in (await seeded.scalars(select(FakeSent.to_addresses))).all():
        addresses |= set(to)
    for guests in (await seeded.scalars(select(FakeEvent.guests))).all():
        addresses |= set(guests)
    for message in (await seeded.scalars(select(FakeMessage.body))).all():
        addresses |= set(re.findall(r"[\w.+-]+@[\w.-]+\w", message))
    bad = sorted(a for a in addresses if not RESERVED_ADDRESS.match(a))
    assert bad == []


async def test_thread_messages_are_in_a_sensible_order(seeded: AsyncSession) -> None:
    """In every seeded thread the owner's reply comes after the email it answers."""
    for sent in (await seeded.scalars(select(FakeSent))).all():
        first_received = await seeded.scalar(
            select(func.min(FakeMessage.received_at)).where(FakeMessage.thread_id == sent.thread_id)
        )
        if first_received is not None:
            assert first_received < sent.sent_at, sent.thread_id


async def test_seed_is_the_same_every_run() -> None:
    def snapshot() -> list[tuple[object, ...]]:
        box = build_mailbox(owner_id=1)
        rows: list[tuple[object, ...]] = []
        rows += [
            (m.message_id, m.thread_id, m.subject, m.body, m.received_at) for m in box.received
        ]
        rows += [(s.message_id, s.thread_id, s.subject, s.body, s.sent_at) for s in box.sent]
        rows += [(e.event_id, e.title, e.start_at) for e in build_events(owner_id=1)]
        return rows

    assert snapshot() == snapshot()

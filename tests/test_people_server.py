"""Tests for the People MCP server: find_contact, remember (and what it refuses), recall.

The embedder here is FakeEmbedder: offline, matching shared words rather than
meaning. Search by real meaning is checked against Voyage in
tests/test_embeddings_live.py.
"""

import asyncio
from collections.abc import Iterator
from datetime import datetime

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from core import clock
from db.models import AuditLog, Memory, Owner
from db.seed import MEMORIES, seed
from integrations.embeddings import EmbeddingError, EmbeddingKind
from integrations.fake_embeddings import FakeEmbedder
from servers.people.server import build_server, refuse_private
from tests.mcp_helpers import Caller, bound_sessions, get_health, structured

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


class BrokenEmbedder(FakeEmbedder):
    """Like the embedding service being down."""

    async def embed(self, texts: list[str], kind: EmbeddingKind) -> list[list[float]]:
        raise EmbeddingError("The embedding service is busy or unreachable right now.")


class People(Caller):
    embedder: FakeEmbedder


async def make(db: AsyncSession, embedder: FakeEmbedder) -> People:
    owner = await seed(db)
    sessions = bound_sessions(await db.connection())
    people = People(server=build_server(sessions, embedder), db=db, owner=owner.id)
    people.embedder = embedder
    return people


@pytest.fixture
async def people(db: AsyncSession) -> People:
    return await make(db, FakeEmbedder())


async def other_owner(db: AsyncSession) -> int:
    other = Owner(name="Someone Else", email="someone.else@example.com")
    db.add(other)
    await db.flush()
    return other.id


async def test_lists_exactly_the_three_people_tools(people: People) -> None:
    tools = {tool.name: tool for tool in await people.list_tools()}
    assert set(tools) == {"find_contact", "remember", "recall"}
    for tool in tools.values():
        assert "owner_id" in tool.input_schema["required"]
    # The model may save preferences and facts; style examples come from a job (Milestone 9).
    assert tools["remember"].input_schema["properties"]["kind"]["enum"] == ["preference", "fact"]


# --- find_contact -----------------------------------------------------------------------------


async def test_find_contact_by_partial_name(people: People) -> None:
    result = await people.ok("find_contact", query="prof mehta")
    assert [c["name"] for c in result["contacts"]] == ["Prof. Rajesh Mehta"]
    contact = result["contacts"][0]
    assert contact["relationship"] == "thesis guide" and contact["trusted"] is True
    assert "Formal tone" in contact["notes"]


async def test_find_contact_by_relationship_and_email(people: People) -> None:
    guide = await people.ok("find_contact", query="my thesis guide")
    assert [c["name"] for c in guide["contacts"]] == ["Prof. Rajesh Mehta"]
    by_email = await people.ok("find_contact", query="rahul.verma@example.com")
    assert [c["name"] for c in by_email["contacts"]] == ["Rahul Verma"]
    teammates = await people.ok("find_contact", query="teammate")
    assert len(teammates["contacts"]) == 3


async def test_untrusted_contact_comes_with_a_warning(people: People) -> None:
    result = await people.ok("find_contact", query="Vikram")
    assert result["contacts"][0]["trusted"] is False
    assert "Not trusted: Vikram Singh" in result["message"]


async def test_unknown_person_is_never_guessed(people: People) -> None:
    result = await people.ok("find_contact", query="Priya")
    assert result["contacts"] == []
    assert "Never guess one" in result["message"]


async def test_another_owners_contacts_are_invisible(people: People) -> None:
    result = await people.ok("find_contact", query="Mehta", owner=await other_owner(people.db))
    assert result["contacts"] == []


async def test_underscores_are_not_wildcards(people: People) -> None:
    assert (await people.ok("find_contact", query="__"))["contacts"] == []


# --- remember ---------------------------------------------------------------------------------


async def test_remember_saves_with_source_vector_and_audit(people: People) -> None:
    result = await people.ok("remember", kind="preference", text="  Lunch   meetings are fine. ")
    memory = result["memory"]
    assert memory["text"] == "Lunch meetings are fine."
    assert memory["source"] == "Saved from a chat with Chiefly on 3 Dec 2026"
    row = await people.db.get(Memory, memory["memory_id"])
    assert row is not None and row.embedding is not None
    assert row.embedding_model == "fake/1024" and len(row.embedding) == 1024
    audits = await people.db.scalars(select(AuditLog).where(AuditLog.action == "memory_saved"))
    entry = audits.one()
    assert entry.target == f"memory:{memory['memory_id']}"
    assert "Lunch" not in str(entry.details)  # the memory itself stays out of the audit log


async def test_remembering_the_same_thing_twice_keeps_one(people: People) -> None:
    first = await people.ok("remember", kind="fact", text="Rahul plays the guitar.")
    calls = people.embedder.calls
    second = await people.ok("remember", kind="fact", text="Rahul plays  the guitar.")
    assert first["memory"]["memory_id"] == second["memory"]["memory_id"]
    assert "already remembers" in second["message"]
    assert people.embedder.calls == calls  # no second embedding request


@pytest.mark.parametrize(
    ("text", "refused_because"),
    [
        ("My email password is Tmp#9921xQ", "a password"),
        ("The OTP is 482913", "a one-time code"),
        ("My bank account number is 123456789012", "a bank account number"),
        ("Card 4111 1111 1111 1111 for fees", "a card number"),
        ("UPI PIN 4321", "a PIN"),
        ("I take medicine for asthma every morning", "health details"),
        ("Mujhe bukhar hai, doctor ne dawai di", "health details"),
        ("My stipend is ₹25,000 a month", "money details"),
        ("Karan owes me 5000 rupees", "money details"),
        ("I have an education loan EMI on the 5th", "money details"),
    ],
)
async def test_remember_refuses_secrets_health_and_money(
    people: People, text: str, refused_because: str
) -> None:
    message = await people.error("remember", kind="fact", text=text)
    assert message.startswith("Not saved: this contains")
    assert refused_because in message
    assert await people.count(Memory, owner_id=people.owner) == len(MEMORIES)


async def test_style_examples_cannot_be_saved_by_the_model(people: People) -> None:
    message = await people.error("remember", kind="style_example", text="Hi! Cheers, Kavya")
    assert "kind must be 'preference'" in message


def test_every_seeded_memory_would_be_accepted() -> None:
    for _kind, text in MEMORIES:
        refuse_private(text)  # raises if the seed broke its own rule


async def test_memory_is_saved_even_when_embedding_is_down(db: AsyncSession) -> None:
    people = await make(db, BrokenEmbedder())
    result = await people.ok("remember", kind="preference", text="Calls after 6 pm are fine.")
    row = await db.get(Memory, result["memory"]["memory_id"])
    assert row is not None and row.embedding is None and row.embedding_model is None


# --- recall -------------------------------------------------------------------------------


async def test_recall_finds_the_closest_memories_first(people: People) -> None:
    result = await people.ok("recall", question="meetings before 10 am")
    assert result["memories"][0]["text"] == "No meetings before 10 am."
    assert result["memories"][0]["source"] == "Seed data (fake owner)"
    assert len(result["memories"]) <= 5
    similarities = [memory["similarity"] for memory in result["memories"]]
    assert similarities == sorted(similarities, reverse=True)


async def test_recall_embeds_seeded_memories_once(people: People) -> None:
    await people.ok("recall", question="meetings")
    assert people.embedder.calls == 2  # one batch for the 8 memories, one for the question
    missing = await people.db.scalar(
        select(func.count()).select_from(Memory).where(Memory.embedding.is_(None))
    )
    assert missing == 0
    await people.ok("recall", question="email replies")
    assert people.embedder.calls == 3  # only the question this time


async def test_recall_re_embeds_after_a_model_change(db: AsyncSession) -> None:
    people = await make(db, FakeEmbedder(dimensions=1024))
    await people.ok("recall", question="meetings")
    smaller = await make_server_only(db, people.owner, FakeEmbedder(dimensions=256))
    result = await smaller.ok("recall", question="meetings before 10 am")
    assert result["memories"][0]["text"] == "No meetings before 10 am."
    models = set(await db.scalars(select(Memory.embedding_model)))
    assert models == {"fake/256"}


async def make_server_only(db: AsyncSession, owner: int, embedder: FakeEmbedder) -> People:
    sessions = bound_sessions(await db.connection())
    people = People(server=build_server(sessions, embedder), db=db, owner=owner)
    people.embedder = embedder
    return people


async def test_recall_says_when_nothing_is_relevant(people: People) -> None:
    result = await people.ok("recall", question="capital of France")
    assert result["memories"] == []
    assert result["message"] == "Nothing relevant is remembered about this."


async def test_recall_never_returns_another_owners_memories(people: People) -> None:
    stranger = await other_owner(people.db)
    await people.ok("remember", kind="preference", text="No meetings on Sunday.", owner=stranger)
    mine = await people.ok("recall", question="No meetings on Sunday")
    assert "No meetings on Sunday." not in [memory["text"] for memory in mine["memories"]]
    theirs = await people.ok("recall", question="No meetings before 10 am", owner=stranger)
    assert [memory["text"] for memory in theirs["memories"]] == ["No meetings on Sunday."]


async def test_recall_when_embedding_is_down_says_so(db: AsyncSession) -> None:
    people = await make(db, BrokenEmbedder())
    message = await people.error("recall", question="meetings")
    assert message.startswith("Memory search is unavailable right now")
    assert "Carry on without memories" in message


async def test_health_is_ok(people: People) -> None:
    response = await get_health(people.server)
    assert response.json() == {"status": "ok", "server": "chiefly-people"}


# --- Five identical calls at the same moment -----------------------------------------------


async def test_five_simultaneous_identical_memories_make_one(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        owner = Owner(name="Race Test", email="race.memories@example.com")
        session.add(owner)
        await session.flush()
        owner_id = owner.id
    try:
        server = build_server(sessions, FakeEmbedder())
        args = {"owner_id": owner_id, "kind": "fact", "text": "Race test memory."}
        results = await asyncio.gather(*(server.call_tool("remember", args) for _ in range(5)))
        assert len({structured(r)["memory"]["memory_id"] for r in results}) == 1
        async with sessions() as session:
            count = await session.scalar(
                select(func.count()).select_from(Memory).where(Memory.owner_id == owner_id)
            )
        assert count == 1
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(Memory).where(Memory.owner_id == owner_id))
            await session.execute(delete(Owner).where(Owner.id == owner_id))

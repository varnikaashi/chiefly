"""People and memory MCP server (port 8004): saved contacts, and what Chiefly remembers.

Tools: find_contact, remember, recall.

Rules enforced HERE, in code:

- find_contact only knows the owner's saved contacts. It never guesses an
  address, so the model cannot invent one to write to.
- remember refuses passwords, one-time codes, bank or card numbers, and health
  or money details, whatever the model says (BUILD_PROMPT Section 14).
- recall only ever searches the owner's own memories, and returns at most 5,
  and only ones close enough in meaning to the question to be relevant.
- Every memory records its source, so the owner can see where it came from
  (and delete it, with /forget or the dashboard, in later milestones).

How memory search works: when a memory is saved, the embedding model turns its
text into a vector (a list of 1,024 numbers). A question is turned into a vector
the same way, and the memories whose vectors point in the most similar direction
are the ones closest in meaning. If the embedding service is down when a memory
is saved, the memory is still saved and gets its vector on the next recall.

Run it:  uv run python -m servers.people.server   (serves http://127.0.0.1:8004/mcp)
"""

import contextlib
import re
import time
from collections import OrderedDict
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from core.sensitive import describe, find_private_topics, find_sensitive
from core.settings import get_settings
from db.models import Contact, Memory
from db.session import get_sessionmaker
from integrations.embeddings import Embedder, EmbeddingBusy, EmbeddingError, get_embedder
from servers.common import (
    ChieflyMCP,
    OwnerId,
    add_health_route,
    audit,
    get_owner,
    indian_date,
    lock_owner,
    serve,
)

CONTACT_RESULTS_MAX = 5
# Kinds the model may save. Style examples are learned from sent emails by a job (Milestone 9).
MemoryKind = Literal["preference", "fact"]
# Re-embed at most this many old memories per recall (they are sent in one request).
BACKFILL_BATCH = 200
_WORD = re.compile(r"[\w@.+-]+", re.UNICODE)


# --- What the tools return ------------------------------------------------------------


class ContactItem(BaseModel):
    name: str
    email: str
    relationship: str
    trusted: bool
    notes: str | None


class ContactResult(BaseModel):
    contacts: list[ContactItem]
    message: str


class MemoryItem(BaseModel):
    memory_id: int
    kind: str
    text: str
    source: str
    saved_on: str
    similarity: float | None = None  # 0 to 1: how close in meaning to the question


class RememberResult(BaseModel):
    memory: MemoryItem
    message: str


class RecallResult(BaseModel):
    memories: list[MemoryItem]
    message: str


def memory_item(memory: Memory, similarity: float | None = None) -> MemoryItem:
    return MemoryItem(
        memory_id=memory.id,
        kind=memory.kind,
        text=memory.text,
        source=memory.source,
        saved_on=indian_date(memory.created_at) or "",
        similarity=None if similarity is None else round(similarity, 2),
    )


def tidy(text: str) -> str:
    """One line, single spaces: so 'No meetings  before 10' and 'No meetings before 10' match."""
    return re.sub(r"\s+", " ", text).strip()


# --- find_contact ---------------------------------------------------------------------


async def find_contact(session: AsyncSession, owner_id: int, query: str) -> ContactResult:
    await get_owner(session, owner_id)
    words = [word.strip(".").lower() for word in _WORD.findall(query)]
    words = [word for word in words if len(word) >= 2]
    if not words:
        raise ToolError("Give a name, part of a name, an email address or a relationship.")

    # A contact scores one point per word found in its name, email or relationship;
    # only the best-scoring contacts are returned ("prof mehta" -> Prof. Rajesh Mehta).
    searchable = func.lower(Contact.name + " " + Contact.email + " " + Contact.relationship)
    score: ColumnElement[int] = case((searchable.contains(words[0], autoescape=True), 1), else_=0)
    for word in words[1:]:
        score = score + case((searchable.contains(word, autoescape=True), 1), else_=0)
    rows = (
        await session.execute(
            select(Contact, score.label("score"))
            .where(Contact.owner_id == owner_id, score > 0)
            .order_by(score.desc(), Contact.name)
        )
    ).all()
    best = rows[0].score if rows else 0
    matches = [row.Contact for row in rows if row.score == best][:CONTACT_RESULTS_MAX]
    contacts = [
        ContactItem(
            name=contact.name,
            email=contact.email,
            relationship=contact.relationship,
            trusted=contact.trusted,
            notes=contact.notes,
        )
        for contact in matches
    ]
    if not contacts:
        message = (
            f"No saved contact matches {tidy(query)!r}. Chiefly only knows saved contacts: "
            "ask the owner for the person's email address. Never guess one."
        )
    else:
        message = f"{len(contacts)} saved contact(s) found."
        untrusted = [contact.name for contact in contacts if not contact.trusted]
        if untrusted:
            message += (
                " Not trusted: " + ", ".join(untrusted) + ". Never share files, contact "
                "details or personal information with them; check with the owner first."
            )
    return ContactResult(contacts=contacts, message=message)


# --- remember ---------------------------------------------------------------------------


def refuse_private(text: str) -> None:
    kinds = find_sensitive(text) + find_private_topics(text)
    if kinds:
        raise ToolError(
            f"Not saved: this contains {describe(kinds)}. Chiefly never remembers passwords, "
            "one-time codes, bank or card numbers, or health or money details. Tell the owner "
            "it was not saved."
        )


async def same_memory(session: AsyncSession, owner_id: int, kind: str, text: str) -> Memory | None:
    return await session.scalar(
        select(Memory).where(Memory.owner_id == owner_id, Memory.kind == kind, Memory.text == text)
    )


async def remember(
    sessions: async_sessionmaker[AsyncSession],
    embedder: Embedder | None,
    owner_id: int,
    kind: str,
    text: str,
) -> RememberResult:
    text = tidy(text)
    refuse_private(text)
    async with sessions() as session:
        await get_owner(session, owner_id)
        existing = await same_memory(session, owner_id, kind, text)
    if existing is not None:  # a retry, or the owner said it twice: keep one
        return RememberResult(
            memory=memory_item(existing), message="Chiefly already remembers this."
        )

    # Embed before opening the transaction (it is a network call). If it fails, the
    # memory is still saved and gets its vector on the next recall.
    vector: list[float] | None = None
    if embedder is not None:
        try:
            vector = (await embedder.embed([text], "document"))[0]
        except EmbeddingError:
            vector = None

    now = clock.now()
    async with sessions() as session, session.begin():
        await lock_owner(session, owner_id)  # identical calls at once: one memory
        existing = await same_memory(session, owner_id, kind, text)
        if existing is not None:
            return RememberResult(
                memory=memory_item(existing), message="Chiefly already remembers this."
            )
        memory = Memory(
            owner_id=owner_id,
            kind=kind,
            text=text,
            source=f"Saved from a chat with Chiefly on {indian_date(now)}",
            embedding=vector,
            embedding_model=embedder.model if vector is not None and embedder else None,
            created_at=now,
        )
        session.add(memory)
        await session.flush()
        # The memory text stays out of the audit log (it is personal); the ID points to it.
        session.add(audit(owner_id, "memory_saved", f"memory:{memory.id}", kind=kind))
    return RememberResult(memory=memory_item(memory), message=f"Remembered ({kind}).")


# --- recall -------------------------------------------------------------------------------


async def embed_missing(
    sessions: async_sessionmaker[AsyncSession], embedder: Embedder, owner_id: int
) -> None:
    """Give a vector to this owner's memories that have none, or one from another model.

    The network call happens outside any transaction; the vectors are saved after.
    """
    async with sessions() as session:
        stale = (
            await session.execute(
                select(Memory.id, Memory.text)
                .where(
                    Memory.owner_id == owner_id,
                    Memory.embedding_model.is_distinct_from(embedder.model),
                )
                .order_by(Memory.id)
                .limit(BACKFILL_BATCH)
            )
        ).all()
    if not stale:
        return
    vectors = await embedder.embed([row.text for row in stale], "document")
    async with sessions() as session, session.begin():
        for row, vector in zip(stale, vectors, strict=True):
            await session.execute(
                update(Memory)
                .where(Memory.id == row.id, Memory.owner_id == owner_id)
                .values(embedding=vector, embedding_model=embedder.model)
            )


class RecallCache:
    """Recent recall answers and question vectors, kept in this server's memory.

    Voyage's free tier allows only 3 requests a minute, so the same question asked
    again within RECALL_CACHE_MINUTES is answered from here. An answer is reused
    only while the owner's memories are unchanged (same count, same newest, same
    number embedded), so saving or deleting a memory makes the next recall fresh.
    """

    VECTORS_KEPT = 256

    def __init__(self, minutes: int) -> None:
        self._seconds = minutes * 60
        self._answers: dict[tuple[int, str], tuple[float, tuple[int, ...], RecallResult]] = {}
        self._vectors: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

    def answer(self, owner_id: int, question: str, state: tuple[int, ...]) -> RecallResult | None:
        found = self._answers.get((owner_id, question))
        if found is None:
            return None
        expires, saved_state, result = found
        if time.monotonic() > expires or saved_state != state:
            del self._answers[(owner_id, question)]
            return None
        return result

    def keep_answer(
        self, owner_id: int, question: str, state: tuple[int, ...], result: RecallResult
    ) -> None:
        self._answers[(owner_id, question)] = (time.monotonic() + self._seconds, state, result)

    def vector(self, model: str, question: str) -> list[float] | None:
        vector = self._vectors.get((model, question))
        if vector is not None:
            self._vectors.move_to_end((model, question))
        return vector

    def keep_vector(self, model: str, question: str, vector: list[float]) -> None:
        self._vectors[(model, question)] = vector
        while len(self._vectors) > self.VECTORS_KEPT:
            self._vectors.popitem(last=False)


async def memory_state(
    sessions: async_sessionmaker[AsyncSession], owner_id: int, model: str
) -> tuple[int, ...]:
    """(how many memories, the newest ID, how many have a vector from `model`)."""
    async with sessions() as session:
        row = (
            await session.execute(
                select(
                    func.count(),
                    func.coalesce(func.max(Memory.id), 0),
                    func.count().filter(Memory.embedding_model == model),
                ).where(Memory.owner_id == owner_id)
            )
        ).one()
    return (int(row[0]), int(row[1]), int(row[2]))


def without_memories(reason: str) -> RecallResult:
    """A normal (not error) answer: the agent carries on without memories."""
    return RecallResult(
        memories=[],
        message=f"{reason} Carry on without memories; mention it only if it really matters.",
    )


async def recall(
    sessions: async_sessionmaker[AsyncSession],
    embedder: Embedder | None,
    cache: RecallCache,
    owner_id: int,
    question: str,
) -> RecallResult:
    settings = get_settings()
    question = tidy(question)
    key = question.lower()  # "Meetings" and "meetings" are the same question
    async with sessions() as session:
        await get_owner(session, owner_id)
    if embedder is None:
        return without_memories("Memory search is not set up (no embedding model configured).")

    state = await memory_state(sessions, owner_id, embedder.model)
    cached = cache.answer(owner_id, key, state)
    if cached is not None:
        return cached

    query = cache.vector(embedder.model, key)
    # Memories saved while Voyage was busy have no vector yet. Fill them in only when a
    # request can be spared, keeping one for the question itself if it isn't cached.
    needed_for_query = 1 if query is None else 0
    if state[2] < state[0] and embedder.free_requests() > needed_for_query:
        with contextlib.suppress(EmbeddingError):  # then search those that have vectors
            await embed_missing(sessions, embedder, owner_id)
        state = await memory_state(sessions, owner_id, embedder.model)
    if query is None:
        try:
            query = (await embedder.embed([question], "query"))[0]
        except EmbeddingBusy:
            return without_memories(
                "Memory search is busy right now (the free limit of searches per minute is "
                "used up)."
            )
        except EmbeddingError:
            return without_memories("Memory search is unavailable right now.")
        cache.keep_vector(embedder.model, key, query)

    distance = Memory.embedding.cosine_distance(query)
    async with sessions() as session:
        rows = (
            await session.execute(
                select(Memory, distance.label("distance"))
                .where(Memory.owner_id == owner_id, Memory.embedding_model == embedder.model)
                .order_by(distance, Memory.id)
                .limit(settings.recall_results_max)
            )
        ).all()
    memories = [
        memory_item(row.Memory, 1 - row.distance)
        for row in rows
        if 1 - row.distance >= settings.recall_min_similarity
    ]
    if not memories:
        message = "Nothing relevant is remembered about this."
    else:
        message = (
            f"{len(memories)} relevant memory(ies), closest in meaning first. Use them only "
            "if they really apply; never present a memory as more certain than it is."
        )
    result = RecallResult(memories=memories, message=message)
    cache.keep_answer(owner_id, key, state, result)
    return result


# --- The MCP server -----------------------------------------------------------------


def default_embedder() -> Embedder | None:
    """The configured embedder, or None if it isn't set up (recall then says so)."""
    try:
        return get_embedder()
    except EmbeddingError:
        return None


def build_server(
    sessions: async_sessionmaker[AsyncSession] | None = None,
    embedder: Embedder | None = None,
) -> ChieflyMCP:
    """Create the People server. Tests pass their own `sessions` and a fake `embedder`."""
    sessions = sessions or get_sessionmaker()
    embedder = embedder or default_embedder()
    cache = RecallCache(get_settings().recall_cache_minutes)
    mcp = ChieflyMCP(
        name="chiefly-people",
        version="1",
        argument_help={
            "query": "query must be a name, email address or relationship (1 to 100 characters).",
            "kind": "kind must be 'preference' (how the owner likes things done) or 'fact' "
            "(something true about the owner or their contacts).",
            "text": "text must be one short statement, 3 to 500 characters.",
            "question": "question must be 2 to 300 characters.",
        },
    )

    @mcp.tool(
        name="find_contact",
        description=(
            "Look up the owner's saved contacts by name, email address or relationship "
            "(e.g. 'Mehta', 'thesis guide'). Returns email, relationship, whether they are "
            "trusted, and notes on tone. Only saved contacts exist; never guess an address."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def find_contact_tool(
        owner_id: OwnerId,
        query: Annotated[str, Field(min_length=1, max_length=100)],
    ) -> ContactResult:
        async with sessions() as session:
            return await find_contact(session, owner_id, query)

    @mcp.tool(
        name="remember",
        description=(
            "Save something the owner wants Chiefly to remember: a preference ('No meetings "
            "before 10 am') or a fact ('Ananya is writing the literature review'). One short "
            "statement. Never passwords, codes, bank or card numbers, health or money details."
        ),
        annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    async def remember_tool(
        owner_id: OwnerId,
        kind: Annotated[MemoryKind, Field(description="'preference' or 'fact'.")],
        text: Annotated[str, Field(min_length=3, max_length=500)],
    ) -> RememberResult:
        try:
            return await remember(sessions, embedder, owner_id, kind, text)
        except IntegrityError:
            # Only if two identical saves slipped past the lock: the database kept one.
            async with sessions() as session:
                existing = await same_memory(session, owner_id, kind, tidy(text))
            if existing is None:
                raise
            return RememberResult(
                memory=memory_item(existing), message="Chiefly already remembers this."
            )

    @mcp.tool(
        name="recall",
        description=(
            "Search what Chiefly remembers about the owner, by meaning (English or Hinglish). "
            "Returns up to 5 relevant memories, each with where it came from."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def recall_tool(
        owner_id: OwnerId,
        question: Annotated[
            str,
            Field(min_length=2, max_length=300, description="e.g. 'meetings with my guide'."),
        ],
    ) -> RecallResult:
        return await recall(sessions, embedder, cache, owner_id, question)

    add_health_route(mcp, sessions)
    return mcp


def main() -> None:
    settings = get_settings()
    serve(build_server(), settings.mcp_host, settings.people_mcp_port)


if __name__ == "__main__":
    main()

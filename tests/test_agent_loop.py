"""Tests for the agent loop with a scripted model and the real MCP servers (in-process).

The servers run on the seed data, exactly as over HTTP, so these tests show what
the agent really does: owner_id hidden and injected, limits, pause, cost records.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.config import AgentConfig, Price, get_config
from agent.fake_llm import ScriptedLLM, calls, says
from agent.llm import LLMError, ToolResult
from agent.loop import (
    COST_CAP,
    DAILY_CAP,
    FAILURE_MESSAGES,
    LOOPING,
    PAUSED,
    TOO_MANY_STEPS,
    Agent,
)
from agent.mcp_client import ServerTarget
from core import clock
from db.models import Conversation, LlmCall, Memory, Message, Owner
from db.seed import seed
from integrations.fake_calendar import FakeCalendar
from integrations.fake_embeddings import FakeEmbedder
from integrations.fake_mail import FakeMail
from integrations.fake_tasks import FakeTasks
from servers.calendar.server import build_server as calendar_server
from servers.mail.server import build_server as mail_server
from servers.people.server import build_server as people_server
from servers.tasks.server import build_server as tasks_server
from tests.mcp_helpers import RecordingNotifier, bound_sessions

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


class World:
    def __init__(self, db: AsyncSession, sessions: async_sessionmaker[AsyncSession], owner: int):
        self.db = db
        self.sessions = sessions
        self.owner = owner
        self.servers: dict[str, ServerTarget] = {
            "mail": mail_server(sessions, FakeMail(sessions), RecordingNotifier()),
            "calendar": calendar_server(sessions, FakeCalendar(sessions), RecordingNotifier()),
            "tasks": tasks_server(sessions, FakeTasks(sessions)),
            "people": people_server(sessions, FakeEmbedder()),
        }

    def agent(self, llm: ScriptedLLM, config: AgentConfig | None = None) -> Agent:
        return Agent(self.sessions, llm, self.servers, config or get_config())

    async def count(self, model: type, **where: Any) -> int:
        query = select(func.count()).select_from(model)
        for column, value in where.items():
            query = query.where(getattr(model, column) == value)
        return await self.db.scalar(query) or 0


@pytest.fixture
async def world(db: AsyncSession) -> World:
    owner = await seed(db)
    return World(db, bound_sessions(await db.connection()), owner.id)


def with_limits(**limits: Any) -> AgentConfig:
    config = get_config()
    return config.model_copy(update={"limits": config.limits.model_copy(update=limits)})


# --- owner_id: hidden from the model, added by the agent ------------------------------------


async def test_the_model_never_sees_owner_id(world: World) -> None:
    llm = ScriptedLLM([says("Hello!")])
    await world.agent(llm).handle(world.owner, "hi")
    tools = {tool.name: tool for tool in llm.started[0].tools}
    assert len(tools) == 16 - 1  # every tool except the Social server's (stretch goal)
    for tool in tools.values():
        assert "owner_id" not in tool.parameters.get("properties", {})
        assert "owner_id" not in tool.parameters.get("required", [])


async def test_owner_id_is_added_by_the_agent(world: World) -> None:
    def check(results: list[ToolResult]) -> Any:
        assert not results[0].is_error
        assert "Prof. Rajesh Mehta" in results[0].text  # the seeded owner's contact
        return says("Prof. Mehta is your thesis guide.")

    llm = ScriptedLLM([calls(("find_contact", {"query": "Mehta"})), check])
    reply = await world.agent(llm).handle(world.owner, "Who is Mehta?")
    assert reply.text == "Prof. Mehta is your thesis guide."
    assert reply.outcome == "answered" and reply.model_calls == 2 and reply.tool_calls == 1


async def test_the_model_cannot_choose_owner_id(world: World) -> None:
    other = Owner(name="Someone Else", email="someone.else@example.com")
    world.db.add(other)
    await world.db.flush()

    def check(results: list[ToolResult]) -> Any:
        assert results[0].is_error
        assert "Do not pass owner_id" in results[0].text
        return says("Sorry.")

    llm = ScriptedLLM([calls(("find_contact", {"query": "x", "owner_id": other.id})), check])
    await world.agent(llm).handle(world.owner, "look up someone else's contacts")


async def test_bad_tool_calls_come_back_as_sentences(world: World) -> None:
    def check(results: list[ToolResult]) -> Any:
        texts = [result.text for result in results]
        assert "There is no tool called 'send_email'" in texts[0]
        assert "find_contact needs query" in texts[1]
        assert "has no argument(s) colour" in texts[2]
        return says("Done.")

    llm = ScriptedLLM(
        [
            calls(
                ("send_email", {"to": "x@example.com"}),
                ("find_contact", {}),
                ("list_tasks", {"colour": "red"}),
            ),
            check,
        ]
    )
    await world.agent(llm).handle(world.owner, "send it")


async def test_server_errors_reach_the_model_as_plain_sentences(world: World) -> None:
    def check(results: list[ToolResult]) -> Any:
        assert results[0].is_error
        assert results[0].text.startswith("Invalid arguments. days_back must be between 1 and 30")
        return says("I can only look back 30 days.")

    llm = ScriptedLLM([calls(("search_emails", {"days_back": 90})), check])
    await world.agent(llm).handle(world.owner, "emails from 3 months ago")


# --- limits ----------------------------------------------------------------------------------


async def test_stops_after_three_identical_tool_calls(world: World) -> None:
    same = calls(("list_tasks", {}))
    llm = ScriptedLLM([same, same, same, says("never reached")])
    reply = await world.agent(llm).handle(world.owner, "tasks?")
    assert (reply.text, reply.outcome, reply.model_calls) == (LOOPING, "limit", 3)


async def test_at_most_eight_model_calls_per_message(world: World) -> None:
    script = [calls(("find_contact", {"query": f"person {i}"})) for i in range(10)]
    reply = await world.agent(ScriptedLLM(script)).handle(world.owner, "find everyone")
    assert (reply.text, reply.outcome, reply.model_calls) == (TOO_MANY_STEPS, "limit", 8)
    assert reply.text == "I couldn't finish that; try again in a few minutes."


async def test_paused_owner_gets_no_model_call(world: World) -> None:
    owner = await world.db.get(Owner, world.owner)
    assert owner is not None
    owner.paused = True
    await world.db.flush()
    llm = ScriptedLLM([says("never")])
    reply = await world.agent(llm).handle(world.owner, "hi")
    assert (reply.text, reply.outcome) == (PAUSED, "paused")
    assert llm.started == []


@pytest.mark.parametrize("kind", ["timeout", "rate_limited", "daily_quota", "setup"])
async def test_model_failures_become_plain_messages(world: World, kind: Any) -> None:
    llm = ScriptedLLM([LLMError(kind, "test", attempts=3, seconds=1.5)])
    reply = await world.agent(llm).handle(world.owner, "hi")
    assert reply.text == FAILURE_MESSAGES[kind] and reply.outcome == "error"
    record = await world.db.scalar(select(LlmCall).where(LlmCall.owner_id == world.owner))
    assert record is not None
    assert (record.outcome, record.attempts, record.duration_ms) == (kind, 3, 1500)


async def test_timeouts_give_the_spec_sentence(world: World) -> None:
    llm = ScriptedLLM([LLMError("timeout", "no answer in 30s")])
    reply = await world.agent(llm).handle(world.owner, "hi")
    assert reply.text == "I couldn't finish that; try again in a few minutes."


async def test_cost_cap_per_message(world: World) -> None:
    config = with_limits(cost_cap_per_message_inr=0.01)
    priced = config.model_copy(
        update={"prices_usd_per_million": {"scripted": Price(input=100.0, output=100.0)}}
    )
    llm = ScriptedLLM([calls(("list_tasks", {})), says("never")])
    reply = await world.agent(llm, priced).handle(world.owner, "tasks")
    assert reply.text == COST_CAP


async def test_daily_spending_cap(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.db.add(
        LlmCall(
            owner_id=world.owner,
            purpose="chat",
            model="scripted",
            cost_inr=1000.0,
            duration_ms=1,
            outcome="ok",
            created_at=clock.now() - timedelta(hours=1),
        )
    )
    await world.db.flush()
    llm = ScriptedLLM([says("never")])
    reply = await world.agent(llm).handle(world.owner, "hi")
    assert reply.text == DAILY_CAP and llm.started == []


# --- records ---------------------------------------------------------------------------------


async def test_every_model_call_and_message_is_recorded(world: World) -> None:
    llm = ScriptedLLM([calls(("list_tasks", {}), tokens=300), says("You have 8 tasks.", tokens=80)])
    await world.agent(llm).handle(world.owner, "what's on my list?")
    records = list(await world.db.scalars(select(LlmCall).order_by(LlmCall.id)))
    assert [(r.input_tokens, r.output_tokens, r.outcome) for r in records] == [
        (300, 150, "ok"),
        (80, 40, "ok"),
    ]
    assert all(r.cost_inr == 0 for r in records)  # the free tier costs nothing
    roles = list(await world.db.scalars(select(Message.role).order_by(Message.id)))
    assert roles == ["owner", "tool", "agent"]
    tool = await world.db.scalar(select(Message).where(Message.role == "tool"))
    assert tool is not None and tool.tool_name == "list_tasks"


async def test_history_is_given_to_the_model_next_time(world: World) -> None:
    llm = ScriptedLLM([says("Hi Kavya!")], [says("Sure.")])
    agent = world.agent(llm)
    await agent.handle(world.owner, "hello")
    await agent.handle(world.owner, "thanks")
    second = llm.started[1]
    assert [(t.role, t.text) for t in second.history] == [
        ("owner", "hello"),
        ("agent", "Hi Kavya!"),
    ]
    assert second.message == "thanks"
    assert await world.count(Conversation, owner_id=world.owner) == 1


async def test_a_new_conversation_after_a_long_gap(world: World) -> None:
    llm = ScriptedLLM([says("Hi!")], [says("Hello again.")])
    agent = world.agent(llm)
    await agent.handle(world.owner, "hello")
    with clock.frozen_at(TODAY_NOON + timedelta(hours=13)):
        await agent.handle(world.owner, "morning")
    assert llm.started[1].history == []
    assert await world.count(Conversation, owner_id=world.owner, status="closed") == 1


async def test_system_prompt_has_the_date_and_preferences_without_a_search(world: World) -> None:
    llm = ScriptedLLM([says("ok")])
    await world.agent(llm).handle(world.owner, "hi")
    system = llm.started[0].system
    assert "Today is Thursday, 3 Dec 2026 in India" in system
    assert "- No meetings before 10 am." in system  # a seeded preference
    assert "Ananya is writing" not in system  # facts are only found with recall
    # No embedding was needed: the seeded memories are still without vectors.
    unembedded = await world.db.scalar(
        select(func.count()).select_from(Memory).where(Memory.embedding.is_(None))
    )
    assert unembedded == 8


async def test_system_prompt_says_proposals_wait_for_approval(world: World) -> None:
    """The owner asked that Chiefly never says "sent" about something only proposed."""
    llm = ScriptedLLM([says("ok")])
    await world.agent(llm).handle(world.owner, "hi")
    system = llm.started[0].system
    assert "waiting for your approval" in system
    assert 'Never use the word "sent" about anything you drafted or proposed' in system


async def test_an_unreachable_server_does_not_stop_the_others(world: World) -> None:
    world.servers["tasks"] = "http://127.0.0.1:9/mcp"  # nothing listens there
    llm = ScriptedLLM([says("ok")])
    await world.agent(llm).handle(world.owner, "hi")
    names = {tool.name for tool in llm.started[0].tools}
    assert "list_tasks" not in names and "find_contact" in names


async def test_tool_results_reach_the_model_as_compact_json(world: World) -> None:
    def check(results: list[ToolResult]) -> Any:
        assert results[0].text.startswith('{"tasks":[{"task_id":')
        assert "\n" not in results[0].text
        return says("ok")

    await world.agent(ScriptedLLM([calls(("list_tasks", {})), check])).handle(world.owner, "x")

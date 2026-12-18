"""Tests for the Tasks MCP server: list, create, complete; nothing can be deleted.

Seed data, clock frozen at Thu 3 Dec 2026, noon in India. Seeded tasks include
"Register for the placement drive" (due 4 Dec), "Renew library books" (overdue,
due 2 Dec) and two completed tasks.
"""

import asyncio
from collections.abc import Iterator
from datetime import datetime

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from core import clock
from db.models import AuditLog, FakeTask, Owner
from db.seed import seed
from integrations.fake_tasks import FakeTasks
from servers.tasks.server import build_server
from tests.mcp_helpers import Caller, bound_sessions, get_health, structured

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


@pytest.fixture
async def tasks(db: AsyncSession) -> Caller:
    owner = await seed(db)
    sessions = bound_sessions(await db.connection())
    return Caller(server=build_server(sessions, FakeTasks(sessions)), db=db, owner=owner.id)


async def other_owner(db: AsyncSession) -> int:
    other = Owner(name="Someone Else", email="someone.else@example.com")
    db.add(other)
    await db.flush()
    return other.id


# --- The tool list: no way to delete ---------------------------------------------------------


async def test_lists_exactly_the_three_task_tools(tasks: Caller) -> None:
    tools = {tool.name: tool for tool in await tasks.list_tools()}
    assert set(tools) == {"list_tasks", "create_task", "complete_task"}
    for tool in tools.values():
        assert "owner_id" in tool.input_schema["required"]  # hidden; the agent fills it in
        assert "delete" not in tool.name


# --- list_tasks -----------------------------------------------------------------------------


async def test_lists_open_tasks_soonest_first(tasks: Caller) -> None:
    result = await tasks.ok("list_tasks")
    assert len(result["tasks"]) == 8  # 10 seeded, 2 done
    first = result["tasks"][0]
    assert "Renew library books" in first["title"]
    assert first["due"] == "Wed 2 Dec 2026" and first["overdue"] is True
    assert "Register for the placement drive" in result["tasks"][1]["title"]
    assert result["tasks"][-1]["due"] is None  # no due date: last
    assert "1 overdue" in result["message"]


async def test_task_text_is_wrapped_as_untrusted(tasks: Caller) -> None:
    result = await tasks.ok("list_tasks")
    assert all(task["title"].startswith("<untrusted_data") for task in result["tasks"])


async def test_completed_tasks_only_when_asked(tasks: Caller) -> None:
    result = await tasks.ok("list_tasks", include_completed=True)
    assert len(result["tasks"]) == 10
    assert sum(task["completed"] for task in result["tasks"]) == 2


async def test_another_owner_sees_none_of_these_tasks(tasks: Caller) -> None:
    result = await tasks.ok("list_tasks", owner=await other_owner(tasks.db))
    assert result["tasks"] == []


# --- create_task ----------------------------------------------------------------------------


async def test_create_task_and_audit(tasks: Caller) -> None:
    result = await tasks.ok(
        "create_task", title="Submit the scholarship form", due="2026-12-15", notes="From email"
    )
    assert result["task"]["due"] == "Tue 15 Dec 2026"
    assert "Task added, due Tue 15 Dec 2026" in result["message"]
    task_id = result["task"]["task_id"]
    assert await tasks.count(AuditLog, action="task_created", target=f"task:{task_id}") == 1
    listed = await tasks.ok("list_tasks")
    assert task_id in [task["task_id"] for task in listed["tasks"]]


async def test_creating_the_same_task_twice_keeps_one(tasks: Caller) -> None:
    first = await tasks.ok("create_task", title="Call the hostel office", due="2026-12-05")
    second = await tasks.ok("create_task", title="Call the hostel office", due="2026-12-05")
    assert first["task"]["task_id"] == second["task"]["task_id"]
    assert "already on the list" in second["message"]
    assert await tasks.count(AuditLog, action="task_created") == 1


async def test_due_date_in_the_past_is_refused(tasks: Caller) -> None:
    message = await tasks.error("create_task", title="Pay fee", due="2025-12-10")
    assert "Wed 10 Dec 2025 is in the past (today is Thu 3 Dec 2026)" in message
    assert await tasks.count(FakeTask, title="Pay fee") == 0


async def test_due_today_is_allowed(tasks: Caller) -> None:
    result = await tasks.ok("create_task", title="Print the form", due="2026-12-03")
    assert result["task"]["overdue"] is False


async def test_bad_arguments_get_plain_sentences(tasks: Caller) -> None:
    assert "title must be 1 to 300 characters" in await tasks.error("create_task", title="")
    message = await tasks.error("create_task", title="x", due="next Friday")
    assert "due must be a date like 2026-12-15" in message


# --- complete_task --------------------------------------------------------------------------


async def test_complete_task_once(tasks: Caller) -> None:
    done = await tasks.ok("complete_task", task_id="task-004")
    assert done["task"]["completed"] is True and done["message"] == "Marked as done."
    again = await tasks.ok("complete_task", task_id="task-004")
    assert "already done" in again["message"]
    assert await tasks.count(AuditLog, action="task_completed") == 1


async def test_unknown_or_other_owners_task_is_not_found(tasks: Caller) -> None:
    assert "No task task-999 was found" in await tasks.error("complete_task", task_id="task-999")
    stranger = await other_owner(tasks.db)
    message = await tasks.error("complete_task", task_id="task-004", owner=stranger)
    assert "No task task-004 was found" in message


async def test_health_is_ok(tasks: Caller) -> None:
    response = await get_health(tasks.server)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "server": "chiefly-tasks"}


# --- Five identical calls at the same moment -----------------------------------------------


async def test_five_simultaneous_identical_tasks_make_one(engine: AsyncEngine) -> None:
    """Real committed transactions racing; the rows are removed afterwards."""
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        owner = Owner(name="Race Test", email="race.tasks@example.com")
        session.add(owner)
        await session.flush()
        owner_id = owner.id
    try:
        server = build_server(sessions, FakeTasks(sessions))
        args = {"owner_id": owner_id, "title": "Race", "due": "2026-12-20"}
        results = await asyncio.gather(*(server.call_tool("create_task", args) for _ in range(5)))
        assert len({structured(r)["task"]["task_id"] for r in results}) == 1
        async with sessions() as session:
            count = await session.scalar(
                select(func.count()).select_from(FakeTask).where(FakeTask.owner_id == owner_id)
            )
        assert count == 1
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(FakeTask).where(FakeTask.owner_id == owner_id))
            await session.execute(delete(Owner).where(Owner.id == owner_id))

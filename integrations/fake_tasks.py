"""FakeTasks: a pretend Google Tasks list stored in the fake_tasks table.

No delete method, like the real interface. Every query is filtered by owner_id.
"""

import secrets
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from db.models import FakeTask
from integrations.errors import NotFoundError
from integrations.tasks import Task


def _task(row: FakeTask) -> Task:
    return Task(
        task_id=row.task_id,
        title=row.title,
        notes=row.notes,
        due=row.due,
        completed_at=row.completed_at,
    )


class FakeTasks:
    """The TasksProvider interface, backed by fake_tasks."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def list_tasks(self, owner_id: int, *, include_completed: bool = False) -> list[Task]:
        statement = select(FakeTask).where(FakeTask.owner_id == owner_id)
        if not include_completed:
            statement = statement.where(FakeTask.status == "needs_action")
        statement = statement.order_by(FakeTask.due.asc().nulls_last(), FakeTask.id)
        async with self._sessions() as session:
            return [_task(row) for row in (await session.scalars(statement)).all()]

    async def create_task(
        self, owner_id: int, *, title: str, due: date | None = None, notes: str | None = None
    ) -> Task:
        row = FakeTask(
            owner_id=owner_id,
            task_id=f"task-{secrets.token_hex(8)}",
            title=title,
            notes=notes,
            due=due,
            status="needs_action",
            created_at=clock.now(),
        )
        async with self._sessions() as session, session.begin():
            session.add(row)
        return _task(row)

    async def complete_task(self, owner_id: int, task_id: str) -> Task:
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                select(FakeTask)
                .where(FakeTask.owner_id == owner_id, FakeTask.task_id == task_id)
                .with_for_update()  # two "complete" calls at once: the second waits, then no-ops
            )
            if row is None:
                raise NotFoundError(f"No task {task_id} was found.")
            if row.status != "completed":
                row.status = "completed"
                row.completed_at = clock.now()
            return _task(row)

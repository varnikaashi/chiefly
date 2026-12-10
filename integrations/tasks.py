"""The tasks interface (Google Tasks): list, create and complete. Never delete.

Implemented by FakeTasks (integrations/fake_tasks.py) and, from Milestone 6,
GoogleTasks. There is deliberately no delete method for tasks or task lists.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol


@dataclass(frozen=True)
class Task:
    task_id: str
    title: str
    notes: str | None
    due: date | None  # Google Tasks due dates have no time of day
    completed_at: datetime | None

    @property
    def completed(self) -> bool:
        return self.completed_at is not None


class TasksProvider(Protocol):
    async def list_tasks(self, owner_id: int, *, include_completed: bool = False) -> list[Task]:
        """Tasks, soonest due first (tasks without a due date last)."""
        ...

    async def create_task(
        self, owner_id: int, *, title: str, due: date | None = None, notes: str | None = None
    ) -> Task: ...

    async def complete_task(self, owner_id: int, task_id: str) -> Task:
        """Mark a task done. Completing it twice changes nothing. Raises NotFoundError."""
        ...

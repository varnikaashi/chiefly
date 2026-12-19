"""GoogleTasks: the TasksProvider interface on the owner's Google Tasks (read-only for now).

Uses the owner's default task list ("My Tasks"). Milestone 6 connects with read-only
access, so creating and completing tasks raise a plain sentence instead; they arrive
in Milestone 7. There is no delete method, as in the interface.

Google stores a due date as midnight UTC of that day; only the date part means
anything, so only the date is kept.
"""

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from integrations.google_client import TASKS_READ, GoogleClient, read_only
from integrations.tasks import Task

TASK_LIST = "@default"  # the owner's default list, "My Tasks"
MAX_PAGES = 5  # 100 tasks a page


def parse_task(raw: Mapping[str, Any]) -> Task | None:
    """One Google task, or None for a deleted one or a task without a title."""
    if raw.get("deleted") or not raw.get("title"):
        return None
    due = raw.get("due")
    completed = raw.get("completed")
    return Task(
        task_id=str(raw["id"]),
        title=str(raw["title"]),
        notes=raw.get("notes") or None,
        due=date.fromisoformat(str(due)[:10]) if due else None,
        completed_at=datetime.fromisoformat(str(completed).replace("Z", "+00:00"))
        if completed
        else None,
    )


class GoogleTasks:
    """The TasksProvider interface on the owner's default Google Tasks list."""

    def __init__(self, client: GoogleClient) -> None:
        self._client = client

    async def list_tasks(self, owner_id: int, *, include_completed: bool = False) -> list[Task]:
        tasks: list[Task] = []
        page: str | None = None
        for _ in range(MAX_PAGES):

            def request(service: Any, page: str | None = page) -> Any:
                return service.tasks().list(
                    tasklist=TASK_LIST,
                    showCompleted=include_completed,
                    showHidden=include_completed,
                    maxResults=100,
                    pageToken=page,
                )

            answer = await self._client.execute(owner_id, "tasks", "v1", TASKS_READ, request)
            for raw in answer.get("items", []):
                task = parse_task(raw)
                if task is not None and (include_completed or not task.completed):
                    tasks.append(task)
            page = answer.get("nextPageToken")
            if not page:
                break
        # Soonest due first; tasks without a due date last (as FakeTasks does).
        return sorted(tasks, key=lambda task: (task.due is None, task.due or date.max, task.title))

    async def create_task(
        self, owner_id: int, *, title: str, due: date | None = None, notes: str | None = None
    ) -> Task:
        raise read_only("add tasks")

    async def complete_task(self, owner_id: int, task_id: str) -> Task:
        raise read_only("mark tasks as done")

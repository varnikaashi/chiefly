"""The calendar interface: everything Chiefly may do with a calendar, and nothing more.

Implemented by FakeCalendar (integrations/fake_calendar.py) and, from
Milestone 6, GoogleCalendar.

What is deliberately missing (rule R8):
- No delete or move methods at all, so no bug can remove or shift a meeting.
- No way to add guests here. Private blocks have no guests by construction;
  events with guests arrive in Milestone 5, created only by the executor
  after the owner approves.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class CalendarEvent:
    event_id: str
    title: str
    description: str | None
    start: datetime
    end: datetime
    guests: tuple[str, ...] = ()
    private: bool = False
    blocks_meetings: bool = False  # e.g. the owner's "no meetings" block
    created_by_chiefly: bool = False
    recurring_event_id: str | None = None  # shared by every occurrence of a repeating event


class CalendarProvider(Protocol):
    async def list_events(
        self, owner_id: int, start: datetime, end: datetime
    ) -> list[CalendarEvent]:
        """Events that overlap the window [start, end), earliest first."""
        ...

    async def get_event(self, owner_id: int, event_id: str) -> CalendarEvent:
        """One event. Raises NotFoundError."""
        ...

    async def create_private_block(
        self,
        owner_id: int,
        *,
        title: str,
        start: datetime,
        end: datetime,
        description: str | None = None,
    ) -> CalendarEvent:
        """Block time on the owner's own calendar: private, no guests, marked as Chiefly's."""
        ...

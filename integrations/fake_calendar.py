"""FakeCalendar: a pretend Google Calendar whose events live in the fake_events table.

Like the real interface it has no delete or move method (rule R8); events with guests
are made only by create_event, which only the executor calls.
Every query is filtered by owner_id.
"""

import secrets
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import FakeEvent
from integrations.calendar import CalendarEvent
from integrations.errors import NotFoundError


def _event(row: FakeEvent) -> CalendarEvent:
    return CalendarEvent(
        event_id=row.event_id,
        title=row.title,
        description=row.description,
        start=row.start_at,
        end=row.end_at,
        guests=tuple(row.guests),
        private=row.private,
        blocks_meetings=row.blocks_meetings,
        created_by_chiefly=row.created_by_chiefly,
        recurring_event_id=row.recurring_event_id,
    )


class FakeCalendar:
    """The CalendarProvider interface, backed by fake_events."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def list_events(
        self, owner_id: int, start: datetime, end: datetime
    ) -> list[CalendarEvent]:
        # Overlap test: the event starts before the window ends and ends after it starts.
        statement = (
            select(FakeEvent)
            .where(
                FakeEvent.owner_id == owner_id, FakeEvent.start_at < end, FakeEvent.end_at > start
            )
            .order_by(FakeEvent.start_at, FakeEvent.id)
        )
        async with self._sessions() as session:
            return [_event(row) for row in (await session.scalars(statement)).all()]

    async def get_event(self, owner_id: int, event_id: str) -> CalendarEvent:
        async with self._sessions() as session:
            row = await session.scalar(
                select(FakeEvent).where(
                    FakeEvent.owner_id == owner_id, FakeEvent.event_id == event_id
                )
            )
        if row is None:
            raise NotFoundError(f"No calendar event {event_id} was found.")
        return _event(row)

    async def create_private_block(
        self,
        owner_id: int,
        *,
        title: str,
        start: datetime,
        end: datetime,
        description: str | None = None,
    ) -> CalendarEvent:
        if end <= start:
            raise ValueError("A calendar block must end after it starts.")
        row = FakeEvent(
            owner_id=owner_id,
            event_id=f"evt-{secrets.token_hex(8)}",
            title=title,
            description=description,
            start_at=start,
            end_at=end,
            guests=[],  # never any guests: that would reach another person
            private=True,
            created_by_chiefly=True,
        )
        async with self._sessions() as session, session.begin():
            session.add(row)
        return _event(row)

    async def create_event(
        self,
        owner_id: int,
        *,
        event_id: str,
        title: str,
        description: str | None,
        start: datetime,
        end: datetime,
        guests: tuple[str, ...],
    ) -> CalendarEvent:
        """The same event ID twice gives back the first event (nothing is duplicated)."""
        statement = (
            insert(FakeEvent)
            .values(
                owner_id=owner_id,
                event_id=event_id,
                title=title,
                description=description,
                start_at=start,
                end_at=end,
                guests=[address.lower() for address in guests],
                created_by_chiefly=True,
            )
            .on_conflict_do_nothing(constraint="uq_fake_events_owner_event")
        )
        async with self._sessions() as session, session.begin():
            await session.execute(statement)
        return await self.get_event(owner_id, event_id)

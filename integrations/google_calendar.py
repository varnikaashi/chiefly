"""GoogleCalendar: the CalendarProvider interface on the owner's Google Calendar.

Milestone 6 connects with read-only access to events, so this provider lists and
reads events on the owner's main calendar. Private blocks and invitations raise a
plain sentence instead; they arrive in Milestone 7. As with the fake calendar, there
is no delete or move method at all (rule R8).

How Google's events are mapped:
- Repeating events are expanded into their single occurrences (`singleEvents`).
- An all-day event runs from midnight to midnight, India time.
- Guests are the other attendees (not the owner, not meeting rooms).
- `private`: visibility "private" or "confidential".
- `blocks_meetings`: Google's "Focus time" and "Out of office" events, or a title
  containing "no meetings".
- `busy` is False for events marked "free" (e.g. birthdays) and for events the owner
  declined, so they don't hide free slots.
- `created_by_chiefly`: a private marker Chiefly will put on its own events.
"""

from collections.abc import Mapping
from datetime import date, datetime, time
from typing import Any

from core import clock
from integrations.calendar import CalendarEvent
from integrations.errors import NotFoundError, SendError
from integrations.google_client import CALENDAR_READ, GoogleClient, read_only

CALENDAR = "primary"  # the owner's main calendar
MAX_PAGES = 5  # 250 events a page; a 31-day window never needs more
CHIEFLY_MARK = "chiefly"  # extendedProperties.private key on events Chiefly makes


def _moment(value: Mapping[str, str]) -> datetime:
    """A start or end: a date-time, or (all-day events) a date meaning midnight in India."""
    if "dateTime" in value:
        return datetime.fromisoformat(value["dateTime"])
    return datetime.combine(date.fromisoformat(value["date"]), time(0), tzinfo=clock.IST)


def parse_event(raw: Mapping[str, Any]) -> CalendarEvent | None:
    """One Google Calendar event, or None for a cancelled one."""
    if raw.get("status") == "cancelled" or "start" not in raw:
        return None
    attendees = raw.get("attendees", []) or []
    guests = tuple(
        str(person["email"]).lower()
        for person in attendees
        if person.get("email") and not person.get("self") and not person.get("resource")
    )
    declined = any(
        person.get("self") and person.get("responseStatus") == "declined" for person in attendees
    )
    title = str(raw.get("summary") or "(no title)")
    marks = (raw.get("extendedProperties") or {}).get("private") or {}
    return CalendarEvent(
        event_id=str(raw["id"]),
        title=title,
        description=raw.get("description"),
        start=_moment(raw["start"]),
        end=_moment(raw["end"]),
        guests=guests,
        private=raw.get("visibility") in ("private", "confidential"),
        blocks_meetings=raw.get("eventType") in ("focusTime", "outOfOffice")
        or "no meeting" in title.lower(),
        created_by_chiefly=marks.get(CHIEFLY_MARK) == "true",
        recurring_event_id=raw.get("recurringEventId"),
        busy=raw.get("transparency") != "transparent" and not declined,
    )


class GoogleCalendar:
    """The CalendarProvider interface on the owner's main Google Calendar."""

    def __init__(self, client: GoogleClient) -> None:
        self._client = client

    async def _call(self, owner_id: int, make_request: Any) -> Any:
        return await self._client.execute(owner_id, "calendar", "v3", CALENDAR_READ, make_request)

    async def list_events(
        self, owner_id: int, start: datetime, end: datetime
    ) -> list[CalendarEvent]:
        events: list[CalendarEvent] = []
        page: str | None = None
        for _ in range(MAX_PAGES):

            def request(service: Any, page: str | None = page) -> Any:
                return service.events().list(
                    calendarId=CALENDAR,
                    timeMin=start.isoformat(),
                    timeMax=end.isoformat(),
                    singleEvents=True,
                    orderBy="startTime",
                    maxResults=250,
                    pageToken=page,
                )

            answer = await self._call(owner_id, request)
            for raw in answer.get("items", []):
                event = parse_event(raw)
                if event is not None:
                    events.append(event)
            page = answer.get("nextPageToken")
            if not page:
                break
        return sorted(events, key=lambda event: (event.start, event.event_id))

    async def get_event(self, owner_id: int, event_id: str) -> CalendarEvent:
        raw = await self._call(
            owner_id, lambda s: s.events().get(calendarId=CALENDAR, eventId=event_id)
        )
        event = parse_event(raw)
        if event is None:
            raise NotFoundError(f"No calendar event {event_id} was found.")
        return event

    # --- Changes: not allowed with read-only access (Milestone 7) ---

    async def create_private_block(
        self,
        owner_id: int,
        *,
        title: str,
        start: datetime,
        end: datetime,
        description: str | None = None,
    ) -> CalendarEvent:
        raise read_only("block time on the calendar")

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
        raise SendError(
            "Invitations through Google Calendar are not switched on yet (Milestone 7). "
            "Nothing was sent.",
            retryable=False,
        )

"""Pick the mail, calendar and tasks providers from config (PROVIDER_MODE).

Everything else asks here for "the mail provider" and never imports a fake or
Google class directly, so switching between fake and real is one setting:

- PROVIDER_MODE=fake: the pretend mailbox, calendar and task list in Postgres.
- PROVIDER_MODE=google: the owner's real Gmail, Google Calendar and Google Tasks,
  through the connection made on the dashboard (read-only until Milestone 7).

A change of mode needs a restart of the MCP servers and the bot.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.settings import get_settings
from db.session import get_sessionmaker
from integrations.calendar import CalendarProvider
from integrations.fake_calendar import FakeCalendar
from integrations.fake_mail import FakeMail
from integrations.fake_tasks import FakeTasks
from integrations.google_calendar import GoogleCalendar
from integrations.google_client import GoogleClient
from integrations.google_mail import GoogleMail
from integrations.google_tasks import GoogleTasks
from integrations.mail import MailProvider
from integrations.tasks import TasksProvider


def _google() -> bool:
    return get_settings().provider_mode == "google"


def get_mail_provider(sessions: async_sessionmaker[AsyncSession] | None = None) -> MailProvider:
    sessions = sessions or get_sessionmaker()
    return GoogleMail(GoogleClient(sessions)) if _google() else FakeMail(sessions)


def get_calendar_provider(
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> CalendarProvider:
    sessions = sessions or get_sessionmaker()
    return GoogleCalendar(GoogleClient(sessions)) if _google() else FakeCalendar(sessions)


def get_tasks_provider(
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> TasksProvider:
    sessions = sessions or get_sessionmaker()
    return GoogleTasks(GoogleClient(sessions)) if _google() else FakeTasks(sessions)

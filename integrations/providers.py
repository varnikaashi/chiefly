"""Pick the mail, calendar and tasks providers from config (PROVIDER_MODE).

Everything else asks here for "the mail provider" and never imports a fake or
Google class directly, so switching between fake and real is one setting.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.settings import get_settings
from db.session import get_sessionmaker
from integrations.calendar import CalendarProvider
from integrations.fake_calendar import FakeCalendar
from integrations.fake_mail import FakeMail
from integrations.fake_tasks import FakeTasks
from integrations.mail import MailProvider
from integrations.tasks import TasksProvider


def _check_mode() -> None:
    mode = get_settings().provider_mode
    if mode != "fake":
        # The Google providers are built in Milestone 6.
        raise NotImplementedError(
            f"PROVIDER_MODE={mode} is not available yet. Set PROVIDER_MODE=fake in .env."
        )


def get_mail_provider(sessions: async_sessionmaker[AsyncSession] | None = None) -> MailProvider:
    _check_mode()
    return FakeMail(sessions or get_sessionmaker())


def get_calendar_provider(
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> CalendarProvider:
    _check_mode()
    return FakeCalendar(sessions or get_sessionmaker())


def get_tasks_provider(
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> TasksProvider:
    _check_mode()
    return FakeTasks(sessions or get_sessionmaker())

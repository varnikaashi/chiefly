"""The one place Chiefly asks "what time is it?".

Every rule that depends on dates (the 30-day email limit, code expiry,
approval expiry) must use `now()` / `today()` from here, never
`datetime.now()` directly, for two reasons:

1. FIXED_TODAY: in development the calendar date is pinned (e.g. 2026-12-03),
   so seeded emails keep the same age forever. The time of day still moves
   normally, so 10-minute login codes still expire. It only makes sense for the
   fake mailbox: with PROVIDER_MODE=google (real Gmail) it is ignored.
2. Tests can freeze time completely with `frozen_at(...)`, e.g. to check that
   an approval expires after 48 hours without waiting 48 hours.

The owner lives in India, so calendar days are counted in Indian Standard Time.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone

from core.settings import get_settings

# India has no daylight saving, so a fixed offset is exact (and needs no tz database).
IST = timezone(timedelta(hours=5, minutes=30), "IST")

_frozen: datetime | None = None


def _fixed_today() -> date | None:
    settings = get_settings()
    if settings.provider_mode == "google":
        return None  # real email has real dates; a pinned date would hide recent mail
    return settings.fixed_today


def now() -> datetime:
    """Current time as a timezone-aware UTC datetime."""
    if _frozen is not None:
        return _frozen
    real = datetime.now(UTC)
    fixed = _fixed_today()
    if fixed is None:
        return real
    # Keep the real time of day (in India) but put it on the fixed date.
    india_time = real.astimezone(IST).timetz()
    return datetime.combine(fixed, india_time).astimezone(UTC)


def real_now() -> datetime:
    """The real current time, never pinned: only for deadlines set by outside services,
    such as the date a Google sign-in stops working."""
    if _frozen is not None:
        return _frozen
    return datetime.now(UTC)


def today() -> date:
    """Today's date in India."""
    return now().astimezone(IST).date()


def days_since(moment: datetime) -> int:
    """Whole calendar days (in India) from `moment` to today. Same day = 0."""
    return (today() - moment.astimezone(IST).date()).days


@contextmanager
def frozen_at(moment: datetime) -> Iterator[None]:
    """Tests only: make now() return exactly `moment` inside the `with` block."""
    global _frozen
    if moment.tzinfo is None:
        raise ValueError("frozen_at needs a timezone-aware datetime")
    previous = _frozen
    _frozen = moment.astimezone(UTC)
    try:
        yield
    finally:
        _frozen = previous

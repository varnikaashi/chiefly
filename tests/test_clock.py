"""Tests for core.clock: FIXED_TODAY, frozen time and day counting in India time."""

from datetime import UTC, date, datetime, timedelta

import pytest

from core import clock


def test_fixed_today_pins_the_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "_fixed_today", lambda: date(2026, 12, 3))
    assert clock.today() == date(2026, 12, 3)
    now = clock.now()
    assert now.tzinfo is not None
    assert now.astimezone(clock.IST).date() == date(2026, 12, 3)


def test_without_fixed_today_uses_the_real_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "_fixed_today", lambda: None)
    real_now = datetime.now(UTC)
    assert abs(clock.now() - real_now) < timedelta(seconds=5)
    assert clock.today() == real_now.astimezone(clock.IST).date()


def test_fixed_today_keeps_time_moving(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the date is pinned, so 10-minute login codes can still expire."""
    monkeypatch.setattr(clock, "_fixed_today", lambda: date(2026, 12, 3))
    first = clock.now()
    second = clock.now()
    assert second >= first


def test_frozen_at_stops_time() -> None:
    moment = datetime(2026, 12, 6, 9, 0, tzinfo=clock.IST)
    with clock.frozen_at(moment):
        assert clock.now() == moment
        assert clock.today() == date(2026, 12, 6)
    assert clock.now() != moment  # back to normal afterwards


def test_frozen_at_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="timezone-aware"), clock.frozen_at(datetime(2026, 12, 6)):
        pass


def test_days_since_counts_calendar_days_in_india() -> None:
    # 3 Dec, 10:00 in India.
    with clock.frozen_at(datetime(2026, 12, 3, 10, 0, tzinfo=clock.IST)):
        assert clock.days_since(datetime(2026, 12, 3, 1, 0, tzinfo=clock.IST)) == 0
        assert clock.days_since(datetime(2026, 11, 3, 14, 0, tzinfo=clock.IST)) == 30
        # 20:00 UTC on 2 Dec is already 01:30 on 3 Dec in India: same day, not yesterday.
        assert clock.days_since(datetime(2026, 12, 2, 20, 0, tzinfo=UTC)) == 0

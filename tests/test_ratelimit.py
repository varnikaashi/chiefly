"""Tests for the per-minute brake used for Voyage and Gemini."""

import pytest

from core.ratelimit import MinuteLimiter


def test_try_acquire_never_passes_the_limit() -> None:
    limiter = MinuteLimiter(3)
    assert [limiter.try_acquire() for _ in range(4)] == [True, True, True, False]
    assert limiter.free_slots() == 0


def test_slots_come_back_after_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr("core.ratelimit.time.monotonic", lambda: now[0])
    limiter = MinuteLimiter(2)
    assert limiter.try_acquire(2)
    assert not limiter.try_acquire()
    now[0] += 60
    assert limiter.free_slots() == 2


def test_fill_uses_up_every_slot() -> None:
    limiter = MinuteLimiter(3)
    limiter.fill()
    assert limiter.free_slots() == 0 and not limiter.try_acquire()


async def test_acquire_gives_up_when_it_would_wait_too_long() -> None:
    limiter = MinuteLimiter(1)
    assert await limiter.acquire(max_wait_seconds=0.1)
    assert not await limiter.acquire(max_wait_seconds=0.1)


async def test_acquire_waits_for_a_slot() -> None:
    limiter = MinuteLimiter(1, window_seconds=0.05)
    assert await limiter.acquire(max_wait_seconds=1)
    assert await limiter.acquire(max_wait_seconds=1)  # waited about 0.05 s

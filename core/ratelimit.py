"""A simple "at most N requests per minute" brake, kept per process.

Used for outside services with tight free limits:
- Voyage embeddings (3 a minute on the free tier): `try_acquire` never waits. If no
  slot is free, memory search is skipped and Chiefly carries on without it.
- Gemini: `acquire` waits a little for a free slot, so a burst of tool steps slows
  down instead of failing.
"""

import asyncio
import time
from collections import deque


class MinuteLimiter:
    def __init__(self, per_minute: int, window_seconds: float = 60.0) -> None:
        self._per_minute = per_minute
        self._window = window_seconds
        self._sent: deque[float] = deque()  # monotonic times of recent requests
        self._lock = asyncio.Lock()

    def _forget_old(self, now: float) -> None:
        while self._sent and now - self._sent[0] >= self._window:
            self._sent.popleft()

    def free_slots(self) -> int:
        self._forget_old(time.monotonic())
        return self._per_minute - len(self._sent)

    def try_acquire(self, slots: int = 1) -> bool:
        """Take `slots` slots now if they are all free; never waits."""
        now = time.monotonic()
        self._forget_old(now)
        if len(self._sent) + slots > self._per_minute:
            return False
        self._sent.extend([now] * slots)
        return True

    def fill(self) -> None:
        """Treat every slot as used from now on (the service told us to slow down)."""
        now = time.monotonic()
        self._sent = deque([now] * self._per_minute)

    async def acquire(self, max_wait_seconds: float) -> bool:
        """Wait (at most `max_wait_seconds`) for a free slot. False if none came in time."""
        deadline = time.monotonic() + max_wait_seconds
        async with self._lock:  # waiters are served in order
            while True:
                now = time.monotonic()
                self._forget_old(now)
                if len(self._sent) < self._per_minute:
                    self._sent.append(now)
                    return True
                wait = self._sent[0] + self._window - now
                if now + wait > deadline:
                    return False
                await asyncio.sleep(wait)

"""A small, cancellable request budget for the Monta Public API.

Monta documents 10 requests per minute across *all* API applications of a
user. This integration keeps its own, lower budget (default 3/minute) so other
integrations keep room. The limiter never busy-waits: it sleeps until the
oldest request leaves the sliding window, or until a server-imposed pause
(HTTP 429 / Retry-After) has passed.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
import time


class RateLimiter:
    """Sliding-window request budget shared by all users of one Monta login."""

    def __init__(
        self,
        max_requests: int,
        period: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Initialize the limiter."""
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        self._max = max_requests
        self._period = period
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[float] = deque()
        self._paused_until = 0.0
        self._lock = asyncio.Lock()
        self.total_requests = 0
        self.total_wait_seconds = 0.0
        self.pauses = 0

    @property
    def max_requests(self) -> int:
        """Return the number of requests allowed per period."""
        return self._max

    def set_max_requests(self, max_requests: int) -> None:
        """Change the budget (takes effect for the next request)."""
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        self._max = max_requests

    @property
    def paused_for(self) -> float:
        """Seconds left of a server-imposed pause (0 if none)."""
        return max(0.0, self._paused_until - self._clock())

    def pause(self, seconds: float) -> None:
        """Stop sending requests for ``seconds`` (e.g. after HTTP 429)."""
        until = self._clock() + max(0.0, seconds)
        if until > self._paused_until:
            self._paused_until = until
            self.pauses += 1

    def _next_wait(self) -> float:
        now = self._clock()
        if self._paused_until > now:
            return self._paused_until - now
        while self._sent and now - self._sent[0] >= self._period:
            self._sent.popleft()
        if len(self._sent) < self._max:
            return 0.0
        return max(0.0, self._sent[0] + self._period - now)

    async def acquire(self) -> None:
        """Wait until a request may be sent, then reserve it.

        Waiters are served in FIFO order. Cancellation (e.g. on unload)
        propagates immediately.
        """
        async with self._lock:
            while (wait := self._next_wait()) > 0:
                self.total_wait_seconds += wait
                await self._sleep(wait)
            self._sent.append(self._clock())
            self.total_requests += 1

    def as_dict(self) -> dict[str, float | int]:
        """Return non-sensitive statistics (for diagnostics)."""
        return {
            "max_requests_per_minute": self._max,
            "total_requests": self.total_requests,
            "total_wait_seconds": round(self.total_wait_seconds, 1),
            "rate_limit_pauses": self.pauses,
            "paused_for_seconds": round(self.paused_for, 1),
        }

"""One request start per second to ListenBrainz, interactive work first.

Bootstrap creates a single Limiter and shares it with every ListenBrainz
client, so all users and features count against one application limit.
"""

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping

PRIORITIES = ("interactive", "background")
DEFAULT_PAUSE = 10.0
MAX_PAUSE = 3600.0


class Limiter:
    def __init__(
        self,
        interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.interval, self.clock, self.sleep = interval, clock, sleep
        self.next_start = -math.inf
        self.paused_until = -math.inf
        self.queues = {priority: deque() for priority in PRIORITIES}
        self.changed: asyncio.Event | None = None

    def head(self):
        for priority in PRIORITIES:
            if self.queues[priority]:
                return self.queues[priority][0]
        return None

    def notify(self) -> None:
        if self.changed is not None:
            self.changed.set()
            self.changed = None

    async def changes(self) -> None:
        if self.changed is None:
            self.changed = asyncio.Event()
        await self.changed.wait()

    async def turn(self, priority: str) -> None:
        """Wait until this caller may start one ListenBrainz request."""
        queue = self.queues[priority]
        waiter = object()
        queue.append(waiter)
        try:
            while True:
                if self.head() is not waiter:
                    await self.changes()
                    continue
                delay = max(self.next_start, self.paused_until) - self.clock()
                if delay > 0:
                    # A higher-priority caller may arrive meanwhile; the
                    # head is checked again after every wait.
                    await self.sleep(delay)
                    continue
                queue.popleft()
                self.next_start = self.clock() + self.interval
                self.notify()
                return
        except BaseException:
            if waiter in queue:
                queue.remove(waiter)
                self.notify()
            raise

    def observe(self, status: int, headers: Mapping[str, str]) -> None:
        """Pause every caller after a rate-limit answer."""
        values = {str(k).lower(): v for k, v in headers.items()}
        exhausted = values.get("x-ratelimit-remaining", "").strip() == "0"
        if status != 429 and not exhausted:
            return
        try:
            pause = float(values["x-ratelimit-reset-in"])
            if not math.isfinite(pause) or pause < 0:
                raise ValueError
        except KeyError, ValueError:
            pause = DEFAULT_PAUSE
        self.pause(pause)

    def pause(self, seconds: float = DEFAULT_PAUSE) -> None:
        """Start no request for seconds, at most an hour."""
        self.paused_until = max(
            self.paused_until, self.clock() + min(seconds, MAX_PAUSE)
        )
        self.notify()

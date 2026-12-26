"""Virtual time for code that takes injected clock and sleep functions."""

import asyncio
import heapq


class FakeTime:
    """Advance time only when every task is waiting.

    run() lets the given coroutines settle, then wakes the earliest sleeper
    and moves the clock to its wake time. Sleepers with the same wake time
    wake in the order they started sleeping.
    """

    def __init__(self, now: float = 0.0) -> None:
        self.now = now
        self.sleepers = []
        self.order = 0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        target = self.now + max(0.0, seconds)
        heapq.heappush(self.sleepers, (target, self.order, future))
        self.order += 1
        await future

    async def settle(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0)

    async def advance(self) -> bool:
        """Wake the earliest live sleeper; False when nobody sleeps."""
        await self.settle()
        while self.sleepers:
            target, _, future = heapq.heappop(self.sleepers)
            if future.done():
                continue
            self.now = max(self.now, target)
            future.set_result(None)
            await self.settle()
            return True
        return False

    async def run(self, *tasks: asyncio.Future) -> None:
        """Advance until every task is done; fail on a deadlock."""
        while not all(task.done() for task in tasks):
            if not await self.advance() and not all(
                task.done() for task in tasks
            ):
                raise AssertionError("tasks wait without a sleeper")
        for task in tasks:
            if not task.cancelled():
                task.result()

"""Search lookups that finish only when a test opens their query's gate."""

import asyncio
import time

from support.catalog import FakeProvider


class GatedSearchProvider:
    def __init__(self, slots=2):
        # Mirrors MetadataProvider's shared worker capacity.
        self.slots = asyncio.Semaphore(slots)
        self.gates = {}
        self.calls = []
        self.started = []
        self.cancelled = []
        self.finished = []
        self.running = 0
        self.peak = 0

    def gate(self, query):
        return self.gates.setdefault(query, asyncio.Event())

    def release(self, *queries):
        for query in queries:
            self.gate(query).set()

    def release_all(self):
        self.release(*{call["query"] for call in self.calls})

    async def fetch(self, payload):
        self.calls.append(payload)
        query = payload["query"]
        async with self.slots:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.started.append(query)
            try:
                await self.gate(query).wait()
            except asyncio.CancelledError:
                self.cancelled.append(query)
                raise
            finally:
                self.running -= 1
        self.finished.append(query)
        return await FakeProvider().fetch(payload)


async def settle(condition, timeout=1.0):
    """Let other tasks run until condition() holds or the timeout passes."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def wait_until(condition, timeout=2.0):
    """Thread-side polling for state changed by the application loop."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True

"""Search lookups that finish only when a test opens their query's gate."""

import asyncio
import copy
import time

from support.catalog import SONG, FakeProvider


class PagedSearchProvider:
    """Plain search rows read up to the payload's limit, like the worker."""

    def __init__(self, songs, *, report_exhausted=True):
        self.songs = [
            SONG | {"videoId": f"track{i:06d}", "title": f"Track {i}"}
            for i in range(songs)
        ]
        self.report_exhausted = report_exhausted
        self.calls = []

    async def fetch(self, payload):
        self.calls.append(payload)
        limit = payload.get("limit", 100)
        available = {
            kind: self.songs if kind == "songs" else []
            for kind in payload["kinds"]
        }
        result = {k: copy.deepcopy(v[:limit]) for k, v in available.items()}
        if self.report_exhausted:
            result["exhausted"] = [
                k for k, v in available.items() if len(v) < limit
            ]
        return result


class GatedSearchProvider:
    def __init__(self, slots=2):
        # Mirrors MetadataProvider's shared worker capacity.
        self.slots = asyncio.Semaphore(slots)
        self.gates = {}
        self.errors = {}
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

    def fail(self, query, error):
        """Release query's lookup with error instead of results."""
        self.errors[query] = error
        self.release(query)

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
        if query in self.errors:
            raise self.errors[query]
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

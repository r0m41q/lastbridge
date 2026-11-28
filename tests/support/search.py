"""Provider lookups that finish only when a test opens their gate."""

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
    """Searches are gated by query; album and artist lookups by source."""

    def __init__(self, slots=2):
        # Mirrors MetadataProvider's shared worker capacity.
        self.slots = asyncio.Semaphore(slots)
        self.gates = {}
        self.errors = {}
        self.single_errors = {}
        self.calls = []
        self.started = []
        self.cancelled = []
        self.finished = []
        self.running = 0
        self.peak = 0

    @staticmethod
    def key(payload):
        if payload["operation"] == "search":
            return payload["query"]
        return payload["source"]

    def gate(self, key):
        return self.gates.setdefault(key, asyncio.Event())

    def release(self, *keys):
        for key in keys:
            self.gate(key).set()

    def fail(self, key, error):
        """Release key's lookups with error instead of results."""
        self.errors[key] = error
        self.release(key)

    def fail_once(self, key, error):
        """Release key's next lookup with error; later ones succeed."""
        self.single_errors[key] = error
        self.release(key)

    def release_all(self):
        self.release(*{self.key(call) for call in self.calls})

    async def fetch(self, payload):
        self.calls.append(payload)
        key = self.key(payload)
        async with self.slots:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.started.append(key)
            try:
                await self.gate(key).wait()
            except asyncio.CancelledError:
                self.cancelled.append(key)
                raise
            finally:
                self.running -= 1
        if key in self.single_errors:
            raise self.single_errors.pop(key)
        if key in self.errors:
            raise self.errors[key]
        self.finished.append(key)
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

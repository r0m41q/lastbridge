"""The mix filler on fake time, with an in-memory mix store and a catalog
whose song lookups are scripted and timed. No network calls."""

import asyncio
import copy
import json
from dataclasses import dataclass

import pytest

from lbbridge.config import Settings
from lbbridge.features.discovery.application.filler import Filler
from lbbridge.features.discovery.domain.models import TasteSample
from lbbridge.features.discovery.domain.policy import COOLDOWN, DAY
from support.clock import FakeTime
from support.listenbrainz import FakeListenBrainz

START = 1_000_000.0
NOTHING_KNOWN = TasteSample([], set(), set(), set())


def song_id(artist, title):
    return f"song:{artist}/{title}"


class FakeMixStore:
    """The MixStore methods the filler uses, kept as JSON like the
    database. Each row also records what was shown after every write."""

    def __init__(self, clock):
        self.clock = clock
        self.rows, self.users, self.samples = {}, {}, {}
        self.writes = []  # (user_id, snapshot) after each write

    def add(self, user_id, name, snapshot=None, profile=None, sample=None):
        self.users[user_id] = {"id": user_id, "listenbrainz_name": name}
        self.rows[user_id] = {
            "user_id": user_id,
            "target": name.casefold(),
            "revision": 0,
            "running": 0,
            "next_attempt": 0,
            "updated": 0,
            "error": None,
            "profile": json.dumps(profile or {}),
            "snapshot": json.dumps(snapshot or {}),
        }
        self.samples[user_id] = sample or NOTHING_KNOWN

    def relink(self, user_id, name):
        """The user linked another ListenBrainz account."""
        self.users[user_id]["listenbrainz_name"] = name
        row = self.rows[user_id]
        row["target"], row["revision"] = name.casefold(), row["revision"] + 1

    def snapshot(self, user_id):
        return json.loads(self.rows[user_id]["snapshot"])

    def profile(self, user_id):
        return json.loads(self.rows[user_id]["profile"])

    def active(self, job):
        row = self.rows[job["user_id"]]
        return (row["revision"], row["target"]) == (
            job["revision"],
            job["target"],
        )

    def claim(self, inactive_ttl):
        due = sorted(
            (row["next_attempt"], user_id)
            for user_id, row in self.rows.items()
            if not row["running"] and row["next_attempt"] <= self.clock()
        )
        if not due:
            return None
        row = self.rows[due[0][1]]
        row["running"], row["error"] = 1, None
        return {
            name: row[name]
            for name in ("user_id", "target", "revision", "profile")
        } | {"snapshot": row["snapshot"]}

    def user(self, user_id):
        return copy.deepcopy(self.users.get(user_id))

    def local(self, user_id, target):
        return self.samples[user_id]

    def write(self, job, profile, snapshot):
        row = self.rows[job["user_id"]]
        row["profile"] = json.dumps(profile)
        row["snapshot"] = json.dumps(snapshot)
        self.writes.append((job["user_id"], json.loads(row["snapshot"])))

    def progress(self, job, profile, snapshot):
        if not self.active(job):
            self.rows[job["user_id"]]["running"] = 0
            return False
        self.write(job, profile, snapshot)
        return True

    def publish(self, job, profile, snapshot, refresh_interval):
        row = self.rows[job["user_id"]]
        row["running"] = 0
        if self.active(job):
            self.write(job, profile, snapshot)
            row["updated"] = self.clock()
            row["next_attempt"] = self.clock() + refresh_interval

    def failed(self, job):
        row = self.rows[job["user_id"]]
        row["running"] = 0
        if self.active(job):
            row["next_attempt"] = self.clock() + COOLDOWN
            row["error"] = "Refresh unavailable"

    def recover(self):
        for row in self.rows.values():
            if row["running"]:
                row["running"] = 0
                row["next_attempt"] = self.clock() + COOLDOWN


class FakeMixCatalog:
    """Every (artist, title) matches the song of that name, unless an
    outcome is scripted: a song document or an exception. Releases match
    the songs listed in `albums`. Each lookup records its start time."""

    def __init__(self, clock):
        self.clock = clock
        self.songs = {}
        self.outcomes = {}
        self.albums = {}
        self.failure = None  # raised by every lookup when set
        self.lookups = []  # (time, "song" or "album", artist, title)
        self.first_artists = {}  # (artist, title) -> first artist given

    def song(self, artist, title, **changes):
        document = {
            "id": song_id(artist, title),
            "title": title,
            "artist": artist,
            "album": "Album",
            "duration": 200,
        } | changes
        self.songs[document["id"]] = document
        return copy.deepcopy(document)

    def read(self, item_id, kind=None):
        return {"document": copy.deepcopy(self.songs[item_id])}

    async def detail(self, item_id, kind):
        raise AssertionError("mixes need no details")

    def outcome(self, kind, artist, title):
        self.lookups.append((self.clock(), kind, artist, title))
        if self.failure is not None:
            raise copy.copy(self.failure)
        result = self.outcomes.get((artist, title))
        if isinstance(result, BaseException):
            raise copy.copy(result)
        return result

    async def match_loved(self, artist, title, first_artist=None):
        self.first_artists[artist, title] = first_artist
        result = self.outcome("song", artist, title)
        return self.song(artist, title) if result is None else result

    async def match_album(self, artist, title):
        result = self.outcome("album", artist, title)
        if result is not None:
            return result
        return [self.song(*pair) for pair in self.albums[(artist, title)]]


class FakeListenAuth:
    def __init__(self):
        self.calls = []

    async def bearer(self, user_id):
        self.calls.append(user_id)
        return f"token-{user_id}"


@dataclass
class FillerSetup:
    time: FakeTime
    store: FakeMixStore
    catalog: FakeMixCatalog
    listens: FakeListenBrainz
    auth: FakeListenAuth
    filler: Filler

    def fill(self, until=None, lookups=None):
        """Run the filler until the clock reaches `until`, `lookups` songs
        were looked up in all, or nothing is left to do."""

        async def work():
            while (until is None or self.time.clock() < until) and (
                lookups is None or len(self.catalog.lookups) < lookups
            ):
                if not await self.filler.step():
                    return

        async def scenario():
            await self.time.run(asyncio.ensure_future(work()))

        asyncio.run(scenario())


@pytest.fixture
def mix_filler():
    time = FakeTime(START)
    store = FakeMixStore(time.clock)
    catalog = FakeMixCatalog(time.clock)
    listens = FakeListenBrainz()
    auth = FakeListenAuth()
    filler = Filler(
        store,
        catalog,
        listens,
        auth,
        lookup_interval=Settings(_env_file=None).mix_lookup_seconds,
        refresh_interval=DAY,
        clock=time.clock,
        sleep=time.sleep,
    )
    return FillerSetup(time, store, catalog, listens, auth, filler)

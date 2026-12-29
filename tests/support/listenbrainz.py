"""Scripted ListenBrainz client for feature tests; no network calls."""

import copy
import inspect
from dataclasses import dataclass, field

import pytest


@dataclass(frozen=True)
class Call:
    method: str
    args: tuple
    kwargs: dict
    priority: str


@dataclass
class Script:
    calls: list = field(default_factory=list)
    queued: dict = field(default_factory=dict)
    defaults: dict = field(
        default_factory=lambda: {
            "submit_listen": None,
            "lookup": None,
            "set_feedback": None,
            "loves": ([], 0),
            "listens": [],
            "created_for": [],
            "playlist": [],
            "recommendations": [],
            "recordings_metadata": {},
            "top_artists": [],
            "top_recordings": [],
            "similar_users": [],
            "fresh_releases": [],
            "radio_artist": [],
        }
    )


class FakeListenBrainz:
    """Same methods as ListenBrainz. Results come from respond() queues,
    then from defaults. A result may be a value, an exception (raised) or
    a function of the call's arguments, which may be async."""

    def __init__(self, priority="background", script=None):
        self.priority = priority
        self.script = script or Script()

    def at(self, priority):
        """A client with another priority sharing this script and log."""
        return FakeListenBrainz(priority, self.script)

    @property
    def calls(self):
        return self.script.calls

    def methods(self, name):
        return [call for call in self.calls if call.method == name]

    def respond(self, method, *results):
        if method not in self.script.defaults:
            raise KeyError(method)
        self.script.queued.setdefault(method, []).extend(results)

    def default(self, method, result):
        if method not in self.script.defaults:
            raise KeyError(method)
        self.script.defaults[method] = result

    async def answer(self, method, *args, **kwargs):
        self.calls.append(Call(method, args, kwargs, self.priority))
        queued = self.script.queued.get(method)
        result = queued.pop(0) if queued else self.script.defaults[method]
        if isinstance(result, BaseException):
            raise copy.copy(result)
        if callable(result):
            result = result(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, BaseException):
                raise result
        return copy.deepcopy(result)

    async def submit_listen(self, token, listen):
        return await self.answer("submit_listen", token, listen)

    async def lookup(self, token, artist, title, album=None):
        return await self.answer("lookup", token, artist, title, album)

    async def set_feedback(
        self, token, score, *, recording_mbid=None, recording_msid=None
    ):
        return await self.answer(
            "set_feedback",
            token,
            score,
            recording_mbid=recording_mbid,
            recording_msid=recording_msid,
        )

    async def loves(self, name, page):
        return await self.answer("loves", name, page)

    async def listens(self, name, max_ts, count=5):
        return await self.answer("listens", name, max_ts, count)

    async def created_for(self, name):
        return await self.answer("created_for", name)

    async def playlist(self, playlist_mbid):
        return await self.answer("playlist", playlist_mbid)

    async def recommendations(self, name, count=200):
        return await self.answer("recommendations", name, count)

    async def recordings_metadata(self, recording_mbids):
        return await self.answer("recordings_metadata", list(recording_mbids))

    async def top_artists(self, name, period="half_yearly", count=3):
        return await self.answer("top_artists", name, period, count)

    async def top_recordings(self, name, period="all_time", count=1000):
        return await self.answer("top_recordings", name, period, count)

    async def similar_users(self, name):
        return await self.answer("similar_users", name)

    async def fresh_releases(self, name, days=14):
        return await self.answer("fresh_releases", name, days)

    async def radio_artist(
        self,
        token,
        artist_mbid,
        mode,
        max_similar_artists,
        max_recordings_per_artist,
        pop_begin,
        pop_end,
    ):
        return await self.answer(
            "radio_artist",
            token,
            artist_mbid,
            mode,
            max_similar_artists,
            max_recordings_per_artist,
            pop_begin,
            pop_end,
        )


@pytest.fixture
def fake_listenbrainz():
    return FakeListenBrainz()

"""Fills every linked user's mixes, one paced song lookup at a time.

A refresh reads the user's ListenBrainz sources, then matches each mix's
candidates to playable songs in order. Song lookups load the YouTube
workers, so one gate for the whole server starts a lookup at most every
`lookup_interval` seconds. Users take turns, and so do each user's mixes.
A candidate looked up before comes from the match cache in the user's mix
profile, without a lookup.

An empty mix shows each song as soon as it is matched. A mix with songs
keeps them until its own refresh is finished, with 50 songs or no
candidates left. When nothing matched although there were candidates, the
previous songs stay: the audio provider may have been down. A source that
ListenBrainz did not answer keeps its mix as it was.
"""

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field

from lastbridge.features.discovery.application import sources
from lastbridge.features.discovery.application.ports import (
    CatalogAccess,
    ListenAuth,
    ListenProvider,
    MixStore,
)
from lastbridge.features.discovery.domain.models import Known, TasteSample
from lastbridge.features.discovery.domain.policy import DAY, key
from lastbridge.shared.errors import CatalogError, ProviderError, StorageError
from lastbridge.shared.listening import ListenError

logger = logging.getLogger(__name__)

MIX_SONGS = 50
DISCOVERY = (
    "recommended",
    "similar-artists",
    "similar-listeners",
    "fresh-releases",
)
KINDS = (*sources.JAMS, *DISCOVERY)
# Lookup answers that will not change soon: no single playable song.
MISSES = frozenset({"no_match", "ambiguous_match"})
IDLE = 1.0


def cache_key(kind, candidate):
    """A release and a song with the same name are different lookups."""
    identity = key(candidate)
    return "release " + identity if kind == "fresh-releases" else identity


def missing(failure):
    """Whether a failed lookup means there is no song to find, rather than
    an unavailable provider."""
    if isinstance(failure, ProviderError):
        return str(failure) in MISSES
    return isinstance(failure, CatalogError) and failure.code == 70


@dataclass
class Mix:
    """One mix's refresh: its candidates and the songs matched so far."""

    kind: str
    candidates: list
    live: bool  # Empty before this refresh: songs are shown as they come.
    position: int = 0
    songs: list = field(default_factory=list)
    seen: set = field(default_factory=set)  # the songs' recording keys

    @property
    def done(self):
        full = len(self.songs) >= MIX_SONGS
        return full or self.position >= len(self.candidates)


@dataclass
class Refresh:
    job: dict
    sample: TasteSample
    known: Known | None  # read for discovery mixes only
    profile: dict
    snapshot: dict
    cache: dict
    wanted: set  # cache keys of every candidate read in this refresh
    complete: bool  # every source answered
    mixes: deque = field(default_factory=deque)  # unfinished, in turn order
    lookups: int = 0


class Filler:
    def __init__(
        self,
        store: MixStore,
        catalog: CatalogAccess,
        listens: ListenProvider,
        auth: ListenAuth,
        *,
        lookup_interval=120,
        refresh_interval=DAY,
        inactive_ttl=7 * DAY,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ):
        self.store, self.catalog, self.listens, self.auth = (
            store,
            catalog,
            listens,
            auth,
        )
        self.lookup_interval = lookup_interval
        self.refresh_interval, self.inactive_ttl = (
            refresh_interval,
            inactive_ttl,
        )
        self.clock, self.sleep = clock, sleep
        self.refreshes = deque()  # running refreshes, in turn order
        self.next_lookup = -math.inf
        self.wake = asyncio.Event()

    async def run(self):
        while True:
            self.wake.clear()
            try:
                busy = await self.step()
            except StorageError, OSError:
                logger.warning("Mix storage unavailable; retrying later")
                # Released claims start again later, from the match cache.
                self.refreshes.clear()
                with contextlib.suppress(StorageError, OSError):
                    self.store.recover()
                busy = False
            if not busy:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), IDLE)

    async def step(self):
        """Start a refresh that is due, then look up one song; False when
        there was nothing to do."""
        claimed = await self.claim()
        if not self.refreshes:
            return claimed
        refresh, mix = self.refreshes[0], self.refreshes[0].mixes[0]
        self.refreshes.rotate(-1)
        refresh.mixes.rotate(-1)
        await self.gate()
        await self.lookup(refresh, mix)
        return True

    async def gate(self):
        """Wait until the next song lookup may start."""
        delay = self.next_lookup - self.clock()
        if delay > 0:
            await self.sleep(delay)
        self.next_lookup = self.clock() + self.lookup_interval

    async def claim(self):
        job = self.store.claim(self.inactive_ttl)
        if job is None:
            return False
        if job:
            await self.start(job)
        return True

    async def start(self, job):
        user_id, target = job["user_id"], job["target"]
        name = (self.store.user(user_id) or {}).get("listenbrainz_name")
        if not name or name.casefold() != target:
            # The link changed since the claim; the store sees it too.
            self.store.failed(job)
            return
        sample = self.store.local(user_id, target)
        profile = json.loads(job["profile"])
        found, jams, known = await self.read(user_id, name, sample, profile)
        if all(candidates is None for candidates in found.values()):
            logger.warning(
                "Mix refresh unavailable user_id=%s; previous playlists "
                "kept, retry in five minutes",
                user_id,
            )
            self.store.failed(job)
            return
        snapshot = json.loads(job["snapshot"])
        refresh = Refresh(
            job,
            sample,
            known,
            {"jams": jams},
            snapshot,
            profile.get("cache", {}),
            {
                cache_key(kind, candidate)
                for kind, candidates in found.items()
                for candidate in candidates or ()
            },
            None not in found.values(),
        )
        for kind, candidates in found.items():
            if candidates is not None:
                mix = Mix(
                    kind,
                    [tuple(candidate) for candidate in candidates],
                    not snapshot.get(kind),
                )
                refresh.mixes.append(mix)
        self.settle(refresh)
        if not refresh.mixes:
            self.complete(refresh)
        elif self.store.progress(*self.state(refresh)):
            self.refreshes.appendleft(refresh)

    async def read(self, user_id, name, sample, profile):
        """Each mix's candidates, or None where ListenBrainz did not answer;
        the playlists behind the jams; and the songs the user knows."""

        async def attempt(source, reader):
            try:
                return await reader()
            except ListenError as failure:
                logger.warning(
                    "Mix source unavailable user_id=%s source=%s state=%s "
                    "code=%s; its playlist is kept",
                    user_id,
                    source,
                    failure.state,
                    failure.code,
                )
                return None

        found = dict.fromkeys(KINDS)
        previous = profile.get("jams", {})
        jams = await attempt(
            "jams", lambda: sources.jams(self.listens, name, previous)
        )
        if jams is not None:
            for kind in sources.JAMS:
                found[kind] = jams.get(kind, {"tracks": []})["tracks"]
        known = await attempt(
            "known", lambda: sources.known_songs(self.listens, name, sample)
        )
        if known is not None:
            found["recommended"] = await attempt(
                "recommended",
                lambda: sources.recommended(self.listens, name, known),
            )
            token = await attempt("token", lambda: self.auth.bearer(user_id))
            if token is not None:
                found["similar-artists"] = await attempt(
                    "similar-artists",
                    lambda: sources.similar_artists(
                        self.listens, name, token, known
                    ),
                )
            found["similar-listeners"] = await attempt(
                "similar-listeners",
                lambda: sources.similar_listeners(self.listens, name, known),
            )
            found["fresh-releases"] = await attempt(
                "fresh-releases",
                lambda: sources.fresh_releases(self.listens, name),
            )
        return found, previous if jams is None else jams, known

    async def lookup(self, refresh, mix):
        candidate = mix.candidates[mix.position]
        mix.position += 1
        refresh.lookups += 1
        try:
            songs = await sources.match(self.catalog, mix.kind, candidate)
        except (ProviderError, CatalogError, TimeoutError) as failure:
            # An unavailable provider is asked again in the next refresh.
            songs = [] if missing(failure) else None
        if songs is not None:
            refresh.cache[cache_key(mix.kind, candidate)] = [
                song["id"] for song in songs
            ]
            self.take(refresh, mix, songs)
        self.settle(refresh)
        if not refresh.mixes:
            self.refreshes.remove(refresh)
            self.complete(refresh)
        elif not self.store.progress(*self.state(refresh)):
            # The user's link changed; their next refresh starts afresh.
            self.refreshes.remove(refresh)

    def settle(self, refresh):
        """Take every candidate that needs no lookup, and finish the mixes
        that are done. Each other mix then waits at a new candidate."""
        for mix in list(refresh.mixes):
            while not mix.done:
                ids = refresh.cache.get(
                    cache_key(mix.kind, mix.candidates[mix.position])
                )
                if ids is None:
                    break
                mix.position += 1
                self.take(
                    refresh,
                    mix,
                    [self.catalog.read(i, "song")["document"] for i in ids],
                )
            if mix.done:
                refresh.mixes.remove(mix)
                if mix.songs or not mix.candidates:
                    refresh.snapshot[mix.kind] = list(mix.songs)

    def take(self, refresh, mix, songs):
        """Add the songs this mix may hold, in order, up to its limit."""
        for song in songs:
            if len(mix.songs) >= MIX_SONGS:
                break
            actual = key((song.get("artist", ""), song["title"]))
            if (
                song["id"] in refresh.sample.removed_ids
                or actual in refresh.sample.removed
                or (mix.kind in DISCOVERY and actual in refresh.known.songs)
                or actual in mix.seen
            ):
                continue
            mix.seen.add(actual)
            mix.songs.append(song["id"])
            if mix.live:
                refresh.snapshot[mix.kind] = list(mix.songs)

    def state(self, refresh, cache=None):
        """The store's arguments: the job, the profile and the snapshot."""
        if cache is None:
            cache = refresh.cache
        profile = refresh.profile | {"cache": cache}
        return refresh.job, profile, refresh.snapshot

    def complete(self, refresh):
        """Publish a finished refresh; the next one is due after the refresh
        interval. Matches of songs no longer offered are forgotten, unless
        a source did not answer and may offer them again."""
        cache = refresh.cache
        if refresh.complete:
            cache = {k: v for k, v in cache.items() if k in refresh.wanted}
        self.store.publish(*self.state(refresh, cache), self.refresh_interval)
        logger.info(
            "Mix refresh finished user_id=%s lookups=%s %s",
            refresh.job["user_id"],
            refresh.lookups,
            " ".join(
                f"{kind}={len(refresh.snapshot.get(kind, []))}"
                for kind in KINDS
            ),
        )

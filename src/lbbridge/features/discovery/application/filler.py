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
ListenBrainz did not answer keeps its mix as it was. After a temporary
failure it is read again five minutes later, while the other mixes keep
filling; if the refresh ends first, the next one is due then.
"""

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field

from lbbridge.features.discovery.application import sources
from lbbridge.features.discovery.application.ports import (
    CatalogAccess,
    ListenAuth,
    ListenProvider,
    MixStore,
)
from lbbridge.features.discovery.domain.models import Known, TasteSample
from lbbridge.features.discovery.domain.policy import (
    COOLDOWN,
    DAY,
    DISCOVERY,
    JAMS,
    key,
)
from lbbridge.shared.errors import CatalogError, ProviderError, StorageError
from lbbridge.shared.listening import ListenError

logger = logging.getLogger(__name__)

MIX_SONGS = 50
KINDS = (*JAMS, *DISCOVERY)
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
    name: str  # the ListenBrainz user whose sources are read
    sample: TasteSample
    profile: dict
    snapshot: dict
    cache: dict
    known: Known | None = None  # read for discovery mixes only
    wanted: set = field(default_factory=set)  # cache keys of candidates read
    unread: set = field(default_factory=lambda: set(KINDS))  # no answer yet
    retry: set = field(default_factory=set)  # unread kinds to read again
    retry_at: float = math.inf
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
        await self.gate()
        if not self.refreshes:  # reading a source again ended the last one
            return True
        refresh, mix = self.refreshes[0], self.refreshes[0].mixes[0]
        self.refreshes.rotate(-1)
        refresh.mixes.rotate(-1)
        self.next_lookup = self.clock() + self.lookup_interval
        await self.lookup(refresh, mix)
        return True

    async def gate(self):
        """Wait until the next song lookup may start, reading failed
        sources again as they fall due."""
        while True:
            await self.read_again()
            now = self.clock()
            if not self.refreshes or now >= self.next_lookup:
                return
            due = min(refresh.retry_at for refresh in self.refreshes)
            await self.sleep(min(self.next_lookup, due) - now)

    async def read_again(self):
        for refresh in list(self.refreshes):
            if refresh.retry_at <= self.clock():
                await self.read(refresh, refresh.retry)
                self.settle(refresh)
                self.show(refresh)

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
        profile = json.loads(job["profile"])
        refresh = Refresh(
            job,
            name,
            self.store.local(user_id, target),
            {"jams": profile.get("jams", {})},
            json.loads(job["snapshot"]),
            profile.get("cache", {}),
        )
        await self.read(refresh, set(KINDS))
        if refresh.unread == set(KINDS):
            logger.warning(
                "Mix refresh unavailable user_id=%s; previous playlists "
                "kept, retry in five minutes",
                user_id,
            )
            self.store.failed(job)
            return
        self.settle(refresh)
        if not refresh.mixes:
            self.complete(refresh)
        elif self.store.progress(*self.state(refresh)):
            self.refreshes.appendleft(refresh)

    async def read(self, refresh, kinds):
        """Read these mixes' sources and queue the candidates of each that
        answered. A mix whose source did not keeps its songs; after a
        temporary failure its source is due again in five minutes."""
        user_id, name = refresh.job["user_id"], refresh.name
        again = set()

        async def attempt(source, reader, affected=()):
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
                if failure.state == "pending":
                    again.update(affected or {source})
                return None

        found = {}
        if kinds & set(JAMS):
            jams = await attempt(
                "jams",
                lambda: sources.jams(
                    self.listens, name, refresh.profile["jams"]
                ),
                JAMS,
            )
            if jams is not None:
                refresh.profile["jams"] = jams
                for kind in JAMS:
                    found[kind] = jams.get(kind, {"tracks": []})["tracks"]
        if kinds & set(DISCOVERY) and refresh.known is None:
            refresh.known = await attempt(
                "known",
                lambda: sources.known_songs(
                    self.listens, name, refresh.sample
                ),
                kinds & set(DISCOVERY),
            )
        known = refresh.known
        if known is not None:
            if "recommended" in kinds:
                found["recommended"] = await attempt(
                    "recommended",
                    lambda: sources.recommended(self.listens, name, known),
                )
            if "similar-artists" in kinds:
                token = await attempt(
                    "token",
                    lambda: self.auth.bearer(user_id),
                    {"similar-artists"},
                )
                if token is not None:
                    found["similar-artists"] = await attempt(
                        "similar-artists",
                        lambda: sources.similar_artists(
                            self.listens, name, token, known
                        ),
                    )
            if "similar-listeners" in kinds:
                found["similar-listeners"] = await attempt(
                    "similar-listeners",
                    lambda: sources.similar_listeners(
                        self.listens, name, known
                    ),
                )
            if "fresh-releases" in kinds:
                found["fresh-releases"] = await attempt(
                    "fresh-releases",
                    lambda: sources.fresh_releases(self.listens, name),
                )

        for kind, candidates in found.items():
            if candidates is None:
                continue
            refresh.unread.discard(kind)
            refresh.wanted.update(cache_key(kind, c) for c in candidates)
            refresh.mixes.append(
                Mix(
                    kind,
                    [tuple(candidate) for candidate in candidates],
                    not refresh.snapshot.get(kind),
                )
            )
        refresh.retry = again
        refresh.retry_at = self.clock() + COOLDOWN if again else math.inf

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
        self.show(refresh)

    def show(self, refresh):
        """Keep what a running refresh has, or finish it."""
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
        interval, or in five minutes while a source is still failing.
        Matches of songs no longer offered are forgotten, unless a source
        did not answer and may offer them again."""
        cache = refresh.cache
        if not refresh.unread:
            cache = {k: v for k, v in cache.items() if k in refresh.wanted}
        interval = COOLDOWN if refresh.retry else self.refresh_interval
        self.store.publish(*self.state(refresh, cache), interval)
        logger.info(
            "Mix refresh finished user_id=%s lookups=%s %s",
            refresh.job["user_id"],
            refresh.lookups,
            " ".join(
                f"{kind}={len(refresh.snapshot.get(kind, []))}"
                for kind in KINDS
            ),
        )

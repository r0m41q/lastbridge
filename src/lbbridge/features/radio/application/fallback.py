import asyncio
from random import shuffle

from lbbridge.features.radio.application.ports import (
    CatalogAccess,
    ListenAuth,
    ListenProvider,
)
from lbbridge.shared.errors import CatalogError, ProviderError
from lbbridge.shared.listening import ListenError
from lbbridge.shared.recordings import recording_key

FALLBACK_DEADLINE = 12
LOOKUPS = 10
# The more popular half of each artist's songs; 100 is the most popular.
POPULARITY = (50, 100)


class SimilarTracks:
    def __init__(
        self,
        catalog: CatalogAccess,
        listens: ListenProvider,
        auth: ListenAuth,
    ):
        self.catalog, self.listens, self.auth = catalog, listens, auth

    async def fallback(self, user_id, source):
        """Songs by the seed's artist and similar artists, strictly matched
        to playable audio; partial work is kept.

        None means this user's link could not be used, so nothing was
        learned about the seed. No failure is logged: ListenBrainz details
        stay out of the logs.
        """
        seed = self.catalog.song_by_source(source)
        if not seed.get("artist"):
            return []
        songs = []
        try:
            async with asyncio.timeout(FALLBACK_DEADLINE):
                try:
                    token = await self.auth.bearer(user_id)
                except ListenError:
                    return None
                await self.match(seed, await self.offer(token, seed), songs)
        except ListenError as failure:
            if failure.state in ("relink", "blocked"):
                return None
        except TimeoutError:
            pass
        return songs

    async def offer(self, token, seed):
        """(artist, title, first listed artist or None) of the artist
        radio's recordings, shuffled and without the seed's own one."""
        found = await self.listens.lookup(token, seed["artist"], seed["title"])
        if not found or not found["artist_mbids"]:
            return []
        rows = await self.listens.radio_artist(
            token, found["artist_mbids"][0], "easy", 5, 4, *POPULARITY
        )
        wanted = [
            row["recording_mbid"]
            for row in rows
            if row["recording_mbid"] != found["recording_mbid"]
        ]
        names = await self.listens.recordings_metadata(wanted)
        pairs = [
            (
                names[mbid]["artist"],
                names[mbid]["title"],
                names[mbid].get("first_artist"),
            )
            for mbid in wanted
            if mbid in names
        ]
        shuffle(pairs)
        return pairs

    async def match(self, seed, pairs, songs):
        """Add the playable songs of the first LOOKUPS other names."""
        seen = {recording_key(seed["artist"], seed["title"])}
        attempts = 0
        for artist, title, first_artist in pairs:
            key = recording_key(artist, title)
            if key in seen:
                continue
            seen.add(key)
            if attempts >= LOOKUPS:
                break
            attempts += 1
            try:
                async with asyncio.timeout(2):
                    song = await self.catalog.match_loved(
                        artist, title, first_artist
                    )
            except ProviderError, TimeoutError:
                continue
            except CatalogError as error:
                if error.code != 70:
                    break
                continue
            songs.append(song)
            await asyncio.sleep(0.25)

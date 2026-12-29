"""Artist info and top songs from YouTube Music's artist page."""

import asyncio
import time
from collections import OrderedDict
from weakref import WeakValueDictionary

from lastbridge.features.catalog.application.ports import (
    ArtistExtrasStore,
    CatalogStore,
    DocumentMapping,
    MetadataPort,
)
from lastbridge.features.catalog.domain.documents import artwork_url
from lastbridge.shared.errors import CatalogError

DAY = 86400
INFO_REUSE = 7 * DAY
TOPS_REUSE = DAY
# How old a top-songs list may be while YouTube Music is unreachable.
TOPS_OUTAGE = 7 * DAY
# Seconds. A client may hold its whole artist page for these optional parts.
INFO_TIMEOUT = 8
TOPS_TIMEOUT = 25
RETRY = 300


def stored(row, name, reuse):
    """The stored part of a row if it is at most `reuse` seconds old."""
    if not row or row[name] is None:
        return None
    age = time.time() - row[name + "_fetched"]
    return row[name] if 0 <= age < reuse else None


class ArtistExtras:
    def __init__(
        self,
        provider: MetadataPort,
        documents: DocumentMapping,
        catalog: CatalogStore,
        store: ArtistExtrasStore,
    ):
        self.provider = provider
        self.documents = documents
        self.catalog = catalog
        self.store = store
        # Recent failures: when to try again, and songs to serve until then.
        self.failures = OrderedDict()
        self.locks = WeakValueDictionary()

    def lock(self, part, source):
        return self.locks.setdefault((part, source), asyncio.Lock())

    def failed(self, part, source, songs=None):
        self.failures[part, source] = (time.monotonic() + RETRY, songs)
        self.failures.move_to_end((part, source))
        while len(self.failures) > 256:
            self.failures.popitem(last=False)

    def failure(self, part, source):
        failure = self.failures.get((part, source))
        return failure if failure and failure[0] > time.monotonic() else None

    def save_page(self, source, row):
        """Keep the info on an artist page that was just looked up."""
        info = self.documents.artist_info(row)
        self.store.save_info(source, info, time.time())
        return info

    async def page(self, source, reload=False):
        """Reusable stored info, or that of one artist lookup and its row."""
        # Info and top songs asked for together share one lookup.
        async with self.lock("page", source):
            info = stored(self.store.read(source), "info", INFO_REUSE)
            if info is not None and not reload:
                return info, None
            row = await self.provider.fetch(
                {"operation": "artist", "source": source}
            )
            return self.save_page(source, row), row

    async def find_songs(self, artist):
        """The artist's top songs, and whether to keep them."""
        tried = None
        for reload in (False, True):
            info, row = await self.page(artist["source"], reload)
            listed = info["topSongs"]
            if listed and listed != tried:
                try:
                    result = await self.provider.fetch(
                        {"operation": "top_songs", "source": listed}
                    )
                    return self.documents.top_songs(
                        artist, result.get("tracks")
                    ), True
                except CatalogError:
                    # An outage or a list that is gone. The artist page
                    # tells which, and holds the preview.
                    tried = listed
            if row is not None:
                break
        preview = row.get("songs")
        songs = self.documents.top_songs(
            artist,
            (preview.get("results") if isinstance(preview, dict) else None)
            or [],
        )
        if listed and not songs:
            raise CatalogError()
        return songs, not listed

    async def top_songs(self, artist, *, fetch=True):
        source = artist["source"]
        ids = stored(self.store.read(source), "tops", TOPS_REUSE)
        if ids is not None:
            return self.catalog.documents(ids)
        if not fetch:
            return []
        async with self.lock("tops", source):
            row = self.store.read(source)
            ids = stored(row, "tops", TOPS_REUSE)
            if ids is not None:
                return self.catalog.documents(ids)
            if not self.failure("tops", source):
                try:
                    async with asyncio.timeout(TOPS_TIMEOUT):
                        songs, keep = await self.find_songs(artist)
                    if keep:
                        self.store.save_tops(
                            source, [s["id"] for s in songs], time.time()
                        )
                        return songs
                    self.failed("tops", source, songs)
                except CatalogError, TimeoutError:
                    self.failed("tops", source)
            ids = stored(row, "tops", TOPS_OUTAGE)
            if ids is not None:
                return self.catalog.documents(ids)
            _, songs = self.failures["tops", source]
            if songs is None:
                raise CatalogError()
            return songs

    async def info(self, artist, *, fetch=True):
        source = artist["source"]
        async with self.lock("info", source):
            row = self.store.read(source)
            info = (row and row["info"]) or {}
            if (
                fetch
                and stored(row, "info", INFO_REUSE) is None
                and not self.failure("info", source)
            ):
                try:
                    async with asyncio.timeout(INFO_TIMEOUT):
                        info, _ = await self.page(source)
                except CatalogError, TimeoutError:
                    # Artist info is optional: keep the last known one.
                    self.failed("info", source)
        result = {}
        if info.get("biography"):
            result["biography"] = info["biography"]
        if image := artwork_url(artist.get("image")):
            result |= dict.fromkeys(
                ("smallImageUrl", "mediumImageUrl", "largeImageUrl"), image
            )
        return result, info.get("similar", [])

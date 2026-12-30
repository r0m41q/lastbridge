import asyncio
import time
from collections import OrderedDict
from weakref import WeakValueDictionary

from lbbridge.features.catalog.application.artist_extras import ArtistExtras
from lbbridge.features.catalog.application.ports import (
    ArtistExtrasStore,
    CatalogStore,
    DocumentMapping,
    MetadataPort,
)
from lbbridge.features.catalog.domain.documents import thumbnail
from lbbridge.shared.errors import CatalogError


class Catalog:
    def __init__(
        self,
        repository: CatalogStore,
        provider: MetadataPort,
        documents: DocumentMapping,
        artwork_lookup,
        artist_extras: ArtistExtrasStore,
    ):
        self.repository = repository
        self.provider = provider
        self.documents = documents
        self.artwork_lookup = artwork_lookup
        self.searches = OrderedDict()
        # Unfinished provider searches shared by identical requests.
        self.search_lookups = {}
        # Per searcher: its current query and that query's waiting requests.
        self.searchers = {}
        self.extras = ArtistExtras(
            provider, documents, repository, artist_extras
        )
        # One provider lookup per (kind, id) at a time; waiters reuse it.
        self.detail_locks = WeakValueDictionary()
        self.artist_retries = OrderedDict()

    def read(self, item_id, kind=None):
        return self.repository.read(item_id, kind)

    def read_source(self, source, kind):
        return self.repository.read_source(source, kind)

    def song_named(self, artist, title):
        return self.repository.song_named(artist, title)

    def put(self, *args, **kwargs):
        return self.repository.put(*args, **kwargs)

    def artist(self, row):
        return self.documents.artist(row)

    def album(self, row):
        return self.documents.album(row)

    def song(self, row, album=None, position=None):
        return self.documents.song(row, album, position)

    async def top_songs(self, user_id, item_id=None, name=None, *, fetch=True):
        if item_id is not None:
            artist = self.read(item_id, "artist")
        else:
            if not isinstance(name, str) or not 0 < len(name.strip()) <= 256:
                raise CatalogError(10, "Required parameter: artist")
            name = name.strip().casefold()
            candidates = self.repository.artists_named(name)
            if not candidates and fetch:
                result = await self.search(user_id, name, ["artists"])
                candidates = [
                    self.read(a["id"], "artist")
                    for a in result["artist"]
                    if a["name"].strip().casefold() == name
                ]
            if len(candidates) > 1:
                raise CatalogError(70, "Artist name is ambiguous; use its ID")
            if not candidates:
                return []
            artist = candidates[0]
        # Name lookup returns the same normalized document contract as ID.
        artist = self.read(artist["id"], "artist")
        return await self.extras.top_songs(artist, fetch=fetch)

    async def artist_info(self, item_id, *, fetch=True):
        artist = self.read(item_id)
        if artist["kind"] != "artist":
            parent = artist["document"].get("artistId")
            if not parent:
                raise CatalogError(70, "Artist unavailable")
            artist = self.read(parent, "artist")
        return await self.extras.info(artist, fetch=fetch)

    def similar_artists(self, item_ids, count):
        return [
            {k: v for k, v in document.items() if k != "album"}
            for document in self.repository.documents(item_ids[:count])
        ]

    async def search(
        self, user_id, query, kinds, depth=100, needed=None, searcher=None
    ):
        """Search the provider, reading `depth` rows per kind.

        `needed` maps a kind to the last row position the caller will read
        (offset + count); kinds missing from it need the full `depth`.
        `searcher` names a search-as-you-type client: its search for another
        query supersedes its unfinished older searches, which then raise
        CatalogError code 0. Internal callers leave it None.
        """
        if searcher is None or not query:
            return await self.read_search(user_id, query, kinds, depth, needed)
        record = self.searchers.get(searcher)
        if record is None or record["query"] != query:
            for event in record["waiters"] if record else ():
                event.set()
            record = self.searchers[searcher] = {
                "query": query,
                "waiters": set(),
            }
        superseded = asyncio.Event()
        record["waiters"].add(superseded)
        try:
            return await self.read_search(
                user_id, query, kinds, depth, needed, superseded
            )
        finally:
            waiters = record["waiters"]
            waiters.discard(superseded)
            # A superseded record was already replaced in the registry.
            if not waiters and self.searchers.get(searcher) is record:
                del self.searchers[searcher]

    async def read_search(
        self, user_id, query, kinds, depth, needed, superseded=None
    ):
        key = (user_id, query, tuple(kinds))
        now = time.monotonic()
        for expired in [
            k for k, v in self.searches.items() if v["expires"] <= now
        ]:
            del self.searches[expired]
        snapshot = self.searches.get(key)
        if snapshot and all(
            (needed or {}).get(kind, depth) <= snapshot["depth"]
            or kind in snapshot["exhausted"]
            for kind in kinds
        ):
            self.searches.move_to_end(key)
            return snapshot["result"]
        flight = (*key, depth)
        lookup = self.search_lookups.get(flight)
        if lookup is None:
            lookup = self.search_lookups[flight] = {"waiters": 0}
            lookup["task"] = asyncio.create_task(
                self.search_lookup(flight, query, kinds, depth)
            )
        lookup["waiters"] += 1
        # Shielded: one waiter leaving must not cancel the others' lookup.
        shared = asyncio.shield(lookup["task"])
        stop = superseded and asyncio.create_task(superseded.wait())
        try:
            if not stop:
                return await shared
            await asyncio.wait(
                (shared, stop), return_when=asyncio.FIRST_COMPLETED
            )
            if shared.done():
                return shared.result()
            raise CatalogError(0, "Search superseded by a newer search")
        finally:
            for future in (shared, stop):
                if future:
                    future.cancel()
            lookup["waiters"] -= 1
            if not lookup["waiters"]:
                # A task cancelled before its first step skips its finally.
                if self.search_lookups.get(flight) is lookup:
                    del self.search_lookups[flight]
                lookup["task"].cancel()

    async def search_lookup(self, flight, query, kinds, depth):
        try:
            rows = await self.provider.fetch(
                {
                    "operation": "search",
                    "query": query,
                    "kinds": kinds,
                    "limit": depth,
                }
            )
            return self.store_search(flight, kinds, depth, rows)
        finally:
            lookup = self.search_lookups.get(flight)
            if lookup and lookup["task"] is asyncio.current_task():
                del self.search_lookups[flight]

    def store_search(self, flight, kinds, depth, rows):
        result = {"artist": [], "album": [], "song": []}
        for plural, kind in (
            ("artists", "artist"),
            ("albums", "album"),
            ("songs", "song"),
        ):
            seen = set()
            for row in rows.get(plural, [])[:100]:
                document = getattr(self, kind)(row)
                if document and document["id"] not in seen:
                    result[kind].append(
                        {
                            k: v
                            for k, v in document.items()
                            if k not in ("album", "song") or isinstance(v, str)
                        }
                    )
                    seen.add(document["id"])
        exhausted = rows.get("exhausted")
        key = flight[:-1]
        # A deeper lookup replaces a shallower snapshot of the same search.
        self.searches[key] = {
            "expires": time.monotonic() + 60,
            "depth": depth,
            # Missing or malformed: assume more rows exist (extra lookup).
            "exhausted": frozenset(
                kind
                for kind in (exhausted if isinstance(exhausted, list) else [])
                if kind in kinds
            ),
            "result": result,
        }
        self.searches.move_to_end(key)
        while len(self.searches) > 32:
            self.searches.popitem(last=False)
        return result

    async def match_loved(self, artist, title, first_artist=None):
        rows = await self.provider.fetch(
            {
                "operation": "search",
                "query": f"{artist} {title}",
                "kinds": ["songs"],
            }
        )
        return self.documents.match_loved(rows, artist, title, first_artist)

    async def match_album(self, artist, title):
        """The playable songs of the one album with this artist and title."""
        rows = await self.provider.fetch(
            {
                "operation": "search",
                "query": f"{artist} {title}",
                "kinds": ["albums"],
            }
        )
        album = self.documents.match_album(rows, artist, title)
        return (await self.detail(album["id"], "album"))["song"]

    async def radio(self, source):
        rows = await self.provider.fetch(
            {"operation": "radio", "source": source}
        )
        return self.documents.radio(rows)

    async def detail(self, item_id, kind):
        if kind == "song":
            return self.read(item_id, kind)["document"]
        lock = self.detail_locks.setdefault((kind, item_id), asyncio.Lock())
        async with lock:
            if kind == "artist":
                return await self.artist_detail(item_id)
            return await self.album_detail(item_id)

    async def album_detail(self, item_id):
        # Read under the album's lock: a waiter finds the tracks stored by
        # the lookup it waited for. A failed or cancelled lookup stores
        # nothing, so the next waiter runs its own.
        stored = self.read(item_id, "album")
        if stored["complete"]:
            return stored["document"]
        row = await self.provider.fetch(
            {"operation": "album", "source": stored["source"]}
        )
        row["browseId"] = stored["source"]
        album = self.album(row)
        if not album:
            raise CatalogError(70, "Album unavailable")
        songs = []
        for i, track in enumerate(row.get("tracks", [])[:1000], 1):
            if song := self.song(track, album, i):
                songs.append(song)
        document = album | {
            "song": songs,
            "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
        }
        return self.put(
            "album", stored["source"], document, thumbnail(row), complete=True
        )

    async def artist_detail(self, item_id):
        stored = self.read(item_id, "artist")
        document = stored["document"]
        snapshot = stored.get("snapshot") or {}
        ttl = 86400 if snapshot.get("complete") else 300
        if (
            snapshot.get("version") == 1
            and 0 <= time.time() - snapshot.get("refreshed_at", 0) < ttl
        ) or self.artist_retries.get(item_id, 0) > time.monotonic():
            return document
        try:
            row = await self.provider.fetch(
                {
                    "operation": "artist",
                    "source": stored["source"],
                    "releases": True,
                }
            )
            if not isinstance(row.get("name"), str) or not row["name"]:
                raise CatalogError()
            self.extras.save_page(stored["source"], row)
            albums, seen = [], set()
            complete = row.get("discography_complete") is True
            for group in ("albums", "singles"):
                shelf = row.get(group) or {}
                if not isinstance(shelf, dict):
                    raise CatalogError()
                releases = shelf.get("results", [])
                if not isinstance(releases, list):
                    raise CatalogError()
                for release in releases[:1000]:
                    if not isinstance(release, dict):
                        complete = False
                        continue
                    credits = release.get("artists")
                    if not isinstance(credits, list) or not any(
                        isinstance(a, dict) and a.get("name") for a in credits
                    ):
                        credits = [
                            {"id": stored["source"], "name": row["name"]}
                        ]
                    album = self.album(
                        release
                        | {
                            "artists": credits,
                            "type": release.get("type")
                            or ("Album" if group == "albums" else "Single"),
                        }
                    )
                    if album and album["id"] not in seen:
                        albums.append(album)
                        seen.add(album["id"])
                    elif album is None:
                        complete = False
            if not complete:
                albums.extend(
                    a for a in document.get("album", []) if a["id"] not in seen
                )
            document = document | {
                "name": row["name"],
                "album": [
                    {k: v for k, v in a.items() if k != "song"} for a in albums
                ],
                "albumCount": len(albums),
            }
            self.artist_retries.pop(item_id, None)
            return self.put(
                "artist",
                stored["source"],
                document,
                thumbnail(row),
                complete=True,
                snapshot={
                    "version": 1,
                    "complete": complete,
                    "refreshed_at": time.time(),
                },
            )
        except CatalogError:
            if "album" not in document:
                raise
            self.artist_retries[item_id] = time.monotonic() + 300
            self.artist_retries.move_to_end(item_id)
            while len(self.artist_retries) > 128:
                self.artist_retries.popitem(last=False)
            return document

    async def artwork(self, client, item_id):
        return await self.artwork_lookup.fetch(client, item_id)

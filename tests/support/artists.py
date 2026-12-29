import asyncio
import copy
import time

import pytest

from lastbridge.shared.errors import CatalogError
from support.catalog import ALBUM, ARTIST, CREDITS, SONG, THUMBNAILS


class ArtistProvider:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.page = {
            "name": "Artist",
            "discography_complete": True,
            "albums": {
                "results": [
                    {"browseId": ALBUM, "title": "Album", "year": "2020"},
                    {"browseId": "MPRE_edition", "title": "Album"},
                ]
            },
            "singles": {
                "results": [
                    {"browseId": "MPRE_single", "title": "Single"},
                    {
                        "browseId": "MPRE_ep",
                        "title": "EP",
                        "type": "EP",
                        "artists": [
                            {"id": "UC_other", "name": "Other"},
                            {"id": ARTIST, "name": "Artist"},
                        ],
                    },
                ]
            },
        }

    async def fetch(self, payload):
        self.calls.append(payload)
        if self.fail:
            raise CatalogError()
        return copy.deepcopy(self.page)


def expire_artist(catalog, item_id):
    with catalog.repository.database.transaction() as connection:
        connection.execute(
            "UPDATE catalog SET document=json_set(document, "
            "'$._artist_snapshot.refreshed_at', 0) WHERE id=?",
            (item_id,),
        )


TOP_LIST = "VLOLAK5uy_top_songs"


def track(index, **changes):
    """One official recording of the artist, as the worker returns it."""
    return (
        SONG
        | {"videoId": f"track{index:06d}", "title": f"Song {index}"}
        | changes
    )


class ArtistPageProvider:
    """An artist page and its "Top songs" list; the rest goes to `other`."""

    def __init__(self, other):
        self.other = other
        self.calls = []
        # Operations that fail now, as in an outage.
        self.failing = set()
        self.page = {
            "name": CREDITS[0]["name"],
            "thumbnails": THUMBNAILS,
            "discography_complete": True,
            "description": "A French duo.\n\nFrom Wikipedia.",
            "related": [
                {"id": "UC_one", "name": "One", "thumbnails": THUMBNAILS},
                {"id": "UC_two", "name": "Two", "thumbnails": None},
            ],
            "topSongsBrowseId": TOP_LIST,
            "songs": {
                "browseId": TOP_LIST,
                "results": [track(i) for i in range(5)],
            },
        }
        self.lists = {TOP_LIST: [track(i) for i in range(150)]}

    @property
    def lookups(self):
        return [call["operation"] for call in self.calls]

    async def fetch(self, payload):
        operation = payload["operation"]
        if operation not in ("artist", "top_songs"):
            return await self.other.fetch(payload)
        self.calls.append(payload)
        # Like a worker, let simultaneous requests overlap.
        await asyncio.sleep(0.01)
        if operation in self.failing:
            raise CatalogError()
        if operation == "artist":
            return copy.deepcopy(self.page)
        if payload["source"] not in self.lists:
            raise CatalogError()
        return {"tracks": copy.deepcopy(self.lists[payload["source"]])}


@pytest.fixture
def artist_pages(catalog_service):
    """The catalog service, its artist page provider and one artist's ID."""
    catalog = catalog_service[1].state.services.catalog
    provider = ArtistPageProvider(catalog.provider)
    catalog.provider = catalog.extras.provider = provider
    artist = catalog.artist(
        {
            "id": ARTIST,
            "name": CREDITS[0]["name"],
            "thumbnails": THUMBNAILS,
        }
    )
    return catalog_service, provider, artist["id"]


def age_extras(catalog, part, seconds):
    """Make the artist's stored `info` or `tops` that old."""
    with catalog.repository.database.transaction() as connection:
        changed = connection.execute(
            f"UPDATE artist_extras SET {part}_fetched=? WHERE source=?",
            (time.time() - seconds, ARTIST),
        )
        assert changed.rowcount == 1

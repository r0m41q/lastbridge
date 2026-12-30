from typing import Protocol

from lbbridge.features.radio.domain.models import Exclusions


class CatalogAccess(Protocol):
    def read(self, item_id: str, kind: str | None = None) -> dict: ...
    async def detail(self, item_id: str, kind: str) -> dict: ...
    def song_by_source(self, source: str) -> dict: ...
    async def radio(self, source: str) -> list[dict]: ...

    async def match_loved(
        self, artist: str, title: str, first_artist: str | None = None
    ) -> dict: ...


class LibraryAccess(Protocol):
    def decorate(self, user_id: int, document): ...
    def recording(self, user_id: int, item_id: str, kind: str) -> dict: ...


class ListenAuth(Protocol):
    async def bearer(self, user_id: int) -> str: ...


class ListenProvider(Protocol):
    async def lookup(
        self, token: str, artist: str, title: str
    ) -> dict | None: ...

    async def radio_artist(
        self,
        token: str,
        artist_mbid: str,
        mode: str,
        max_similar_artists: int,
        max_recordings_per_artist: int,
        pop_begin: int,
        pop_end: int,
    ) -> list[dict]: ...

    async def recordings_metadata(
        self, recording_mbids: list[str]
    ) -> dict[str, dict]: ...


class RadioStore(Protocol):
    def snapshot(self, user: dict) -> dict | None: ...
    def publish(self, user: dict, seed: dict, songs: list[dict]): ...
    def exclusions(self, user: dict) -> Exclusions: ...
    def artist_song(self, item_id: str) -> str | None: ...

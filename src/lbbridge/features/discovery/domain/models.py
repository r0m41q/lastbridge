"""A local taste projection used by generation and list rendering."""

from typing import NamedTuple


class TasteSample(NamedTuple):
    loved: list[dict]
    known: set[str]
    removed: set[str]
    removed_ids: set[str]


class Known(NamedTuple):
    """Songs that discovery mixes leave out."""

    songs: set[str]  # recording keys
    recordings: set[str]  # MusicBrainz recording IDs

"""Explicit test composition using the production service and adapters."""

from lbbridge.features.lyrics.adapters.lrclib.provider import Lrclib
from lbbridge.features.lyrics.adapters.sqlite.repository import (
    LyricsRepository,
)
from lbbridge.features.lyrics.application.service import (
    Lyrics as LyricsService,
)


def make_lyrics(accounts, catalog, client):
    return LyricsService(
        LyricsRepository(accounts.repository.database), catalog, Lrclib(client)
    )

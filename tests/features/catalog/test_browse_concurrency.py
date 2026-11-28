import asyncio

import pytest
from support.catalog import ALBUM, ARTIST
from support.search import GatedSearchProvider, settle

from lastbridge.shared.errors import CatalogError

OTHER = "MPRE_other_album"


def browse(provider, operation, source):
    return asyncio.create_task(
        provider.fetch({"operation": operation, "source": source})
    )


def test_gated_provider_gates_album_and_artist_lookups_by_source():
    async def run():
        provider = GatedSearchProvider()
        album = browse(provider, "album", ALBUM)
        artist = browse(provider, "artist", ARTIST)
        other = browse(provider, "album", OTHER)
        assert await settle(lambda: provider.started == [ALBUM, ARTIST])
        await asyncio.sleep(0.05)
        assert provider.started == [ALBUM, ARTIST]
        assert provider.running == 2

        provider.release(ARTIST)
        assert (await artist)["albums"]["results"]
        assert await settle(lambda: OTHER in provider.started)
        assert not album.done()

        provider.release(ALBUM)
        assert (await album)["tracks"]

        other.cancel()
        with pytest.raises(asyncio.CancelledError):
            await other
        assert provider.cancelled == [OTHER]
        assert provider.finished == [ARTIST, ALBUM]
        assert provider.peak == 2
        assert provider.running == 0 and provider.slots._value == 2

    asyncio.run(run())


def test_gated_provider_fails_a_source_once():
    async def run():
        provider = GatedSearchProvider()
        first = browse(provider, "album", ALBUM)
        assert await settle(lambda: provider.started == [ALBUM])
        provider.fail_once(
            ALBUM, CatalogError(0, "Metadata provider unavailable")
        )
        with pytest.raises(CatalogError):
            await first

        assert (await browse(provider, "album", ALBUM))["tracks"]
        assert provider.started == [ALBUM, ALBUM]
        assert provider.finished == [ALBUM]
        assert provider.slots._value == 2

    asyncio.run(run())


def test_release_all_opens_search_and_source_gates():
    async def run():
        provider = GatedSearchProvider()
        search = asyncio.create_task(
            provider.fetch(
                {"operation": "search", "query": "daft", "kinds": ["songs"]}
            )
        )
        artist = browse(provider, "artist", ARTIST)
        assert await settle(lambda: len(provider.started) == 2)

        provider.release_all()
        assert (await search)["songs"]
        assert (await artist)["name"]
        assert set(provider.finished) == {"daft", ARTIST}

    asyncio.run(run())

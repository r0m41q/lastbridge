import asyncio
import gc
from types import SimpleNamespace

import pytest
from support.catalog import ALBUM, ARTIST
from support.library import make_store
from support.search import GatedSearchProvider, settle

from lastbridge.shared.errors import CatalogError

OTHER = "MPRE_other_album"

UNAVAILABLE = "Metadata provider unavailable"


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


def shared_album(tmp_path, scenario):
    """Run scenario(case) for an unhydrated album and a gated provider."""

    async def run():
        accounts, catalog, library, audio, _ = make_store(tmp_path)
        provider = GatedSearchProvider()
        catalog.provider = provider
        case = SimpleNamespace(
            accounts=accounts,
            catalog=catalog,
            library=library,
            provider=provider,
            album=catalog.read_source(ALBUM, "album")["id"],
        )

        def read(album_id=case.album):
            return asyncio.create_task(catalog.detail(album_id, "album"))

        case.read = read
        try:
            await scenario(case)
        finally:
            provider.release_all()
            assert await settle(lambda: provider.running == 0)
            await audio.close()
        assert provider.slots._value == 2
        return catalog

    catalog = asyncio.run(run())
    # A failed caller's traceback holds its lock until the loop has run
    # the callbacks that still reference the finished task.
    gc.collect()
    assert len(catalog.detail_locks) == 0


def test_concurrent_album_reads_share_one_lookup(tmp_path):
    async def scenario(case):
        reads = [case.read() for _ in range(3)]
        assert await settle(lambda: case.provider.calls)
        await asyncio.sleep(0.05)
        assert case.provider.started == [ALBUM]
        case.provider.release(ALBUM)
        albums = await asyncio.gather(*reads)
        assert albums[0] == albums[1] == albums[2]
        assert albums[0]["songCount"] == 2 and len(albums[0]["song"]) == 2
        assert len(case.provider.calls) == 1

    shared_album(tmp_path, scenario)


def test_different_albums_are_looked_up_at_once(tmp_path):
    async def scenario(case):
        other = case.catalog.album({"browseId": OTHER, "title": "Other"})
        reads = [case.read(), case.read(other["id"])]
        assert await settle(lambda: len(case.provider.started) == 2)
        assert set(case.provider.started) == {ALBUM, OTHER}
        case.provider.release(ALBUM, OTHER)
        first, second = await asyncio.gather(*reads)
        assert first["id"] == case.album and second["id"] == other["id"]

    shared_album(tmp_path, scenario)


def test_failed_album_lookup_is_retried_by_a_waiting_read(tmp_path):
    async def scenario(case):
        first, second = case.read(), case.read()
        assert await settle(lambda: case.provider.calls)
        await asyncio.sleep(0.05)
        assert case.provider.started == [ALBUM]
        case.provider.fail_once(ALBUM, CatalogError(0, UNAVAILABLE))
        with pytest.raises(CatalogError, match=UNAVAILABLE):
            await first
        assert (await second)["song"]
        assert case.provider.started == [ALBUM, ALBUM]
        assert case.provider.finished == [ALBUM]

    shared_album(tmp_path, scenario)


def test_waiting_album_read_continues_when_holder_is_cancelled(tmp_path):
    async def scenario(case):
        leaving, staying = case.read(), case.read()
        assert await settle(lambda: case.provider.calls)
        await asyncio.sleep(0.05)
        assert case.provider.started == [ALBUM]
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        assert case.provider.cancelled == [ALBUM]
        assert await settle(lambda: len(case.provider.started) == 2)
        case.provider.release(ALBUM)
        assert (await staying)["song"]
        assert case.provider.finished == [ALBUM]

    shared_album(tmp_path, scenario)


def test_starring_an_album_shares_its_running_lookup(tmp_path):
    async def scenario(case):
        reading = case.read()
        assert await settle(lambda: case.provider.started == [ALBUM])
        user = case.accounts.user("admin")["id"]
        starring = asyncio.create_task(
            case.library.change(user, [(case.album, None)], True)
        )
        await asyncio.sleep(0.05)
        assert len(case.provider.calls) == 1 and not starring.done()
        case.provider.release(ALBUM)
        assert (await reading)["song"]
        assert await starring is True
        assert case.album in case.library.stars(user)
        assert len(case.provider.calls) == 1

    shared_album(tmp_path, scenario)

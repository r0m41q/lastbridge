import asyncio
from types import SimpleNamespace

import pytest
from support.artists import TOP_LIST
from support.asgi import SubsonicCall
from support.catalog import ALBUM, ARTIST, CREDITS
from support.search import GatedSearchProvider, settle


class StopsSlowly:
    """Finishes stopping a cancelled lookup 50 ms after its cancellation,
    as the real provider does while it drains its killed worker."""

    def __init__(self, provider):
        self.provider = provider
        self.stopped = []
        self.running = 0

    async def fetch(self, payload):
        self.running += 1
        try:
            return await self.provider.fetch(payload)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            self.stopped.append(self.provider.key(payload))
            raise
        finally:
            self.running -= 1


def disconnects(catalog_service, monkeypatch, scenario):
    """Run scenario(case) on the app's loop with a gated metadata provider."""
    client, app, _, keys = catalog_service
    services = app.state.services
    touched = []
    monkeypatch.setattr(services.mixes, "touch", touched.append)

    async def run():
        provider = GatedSearchProvider()
        wrapper = StopsSlowly(provider)
        # Artist info and top songs look up through the catalog's extras.
        services.catalog.provider = wrapper
        services.catalog.extras.provider = wrapper
        calls = []

        def call(method, *, post=False, **params):
            calls.append(
                SubsonicCall(app, keys["admin"], method, post=post, **params)
            )
            return calls[-1]

        catalog = services.catalog
        case = SimpleNamespace(
            call=call,
            catalog=catalog,
            library=services.library,
            provider=provider,
            stopped=wrapper.stopped,
            touched=touched,
            user=services.accounts.user("admin")["id"],
            album=catalog.album(
                {"browseId": ALBUM, "title": "RAM", "artists": CREDITS}
            )["id"],
            artist=catalog.artist({"id": ARTIST, "name": "Artist"})["id"],
        )
        try:
            await scenario(case)
        finally:
            provider.release_all()
            if calls:
                await asyncio.wait([c.task for c in calls], timeout=1)
            # A cancelled search lookup may still be stopping.
            assert await settle(lambda: wrapper.running == 0)
        assert all(c.task.done() for c in calls)
        assert provider.slots._value == 2

    client.portal.call(run)


def test_subsonic_call_sends_get_and_post_form_requests(
    catalog_service, monkeypatch
):
    async def scenario(case):
        case.provider.release(ALBUM)
        ping = await case.call("ping").finished()
        form = case.call("getAlbum", post=True, id=case.album)
        album = await form.finished()
        assert ping.status == album.status == 200
        assert ping.subsonic()["status"] == "ok"
        assert album.subsonic()["status"] == "ok"
        assert len(album.subsonic()["album"]["song"]) == 2
        # getAlbum counts as activity and ping does not.
        assert case.touched == [case.user]

    disconnects(catalog_service, monkeypatch, scenario)


@pytest.mark.parametrize(
    ("method", "kind", "post"),
    [
        ("getAlbum", "album", False),
        ("getAlbum", "album", True),
        ("getMusicDirectory", "album", False),
        ("getMusicDirectory", "artist", False),
    ],
    ids=["getAlbum", "getAlbum-post", "album-directory", "artist-directory"],
)
def test_disconnect_cancels_the_requests_lookup(
    catalog_service, monkeypatch, method, kind, post
):
    async def scenario(case):
        source = ALBUM if kind == "album" else ARTIST
        request = case.call(method, post=post, id=getattr(case, kind))
        assert await settle(lambda: case.provider.started == [source])
        request.disconnect()
        await request.finished()
        # The lookup has stopped before the app returned its response.
        assert case.stopped == [source]
        assert case.provider.cancelled == [source]
        assert case.provider.running == 0
        assert case.provider.slots._value == 2
        assert request.status == 499 and request.content == b""
        assert case.touched == []

    disconnects(catalog_service, monkeypatch, scenario)


def test_shared_album_lookup_continues_for_the_remaining_request(
    catalog_service, monkeypatch
):
    async def scenario(case):
        leaving = case.call("getAlbum", id=case.album)
        assert await settle(lambda: case.provider.started == [ALBUM])
        staying = case.call("getAlbum", id=case.album)
        await asyncio.sleep(0.05)
        assert len(case.provider.calls) == 1
        leaving.disconnect()
        assert (await leaving.finished()).status == 499
        assert case.provider.cancelled == [ALBUM]
        # The waiting request runs its own lookup.
        assert await settle(lambda: len(case.provider.started) == 2)
        case.provider.release(ALBUM)
        album = (await staying.finished()).subsonic()["album"]
        assert len(album["song"]) == 2
        assert case.touched == [case.user]

    disconnects(catalog_service, monkeypatch, scenario)


def test_disconnected_artist_request_frees_its_worker(
    catalog_service, monkeypatch
):
    async def scenario(case):
        leaving = case.call("getArtist", id=case.artist)
        assert await settle(lambda: case.provider.started == [ARTIST])
        leaving.disconnect()
        assert (await leaving.finished()).status == 499
        assert case.provider.cancelled == [ARTIST]
        assert case.provider.running == 0
        assert case.provider.slots._value == 2
        assert case.touched == []

        later = case.call("getArtist", id=case.artist)
        assert await settle(lambda: len(case.provider.started) == 2)
        case.provider.release(ARTIST)
        artist = (await later.finished()).subsonic()["artist"]
        assert [a["name"] for a in artist["album"]] == ["RAM"]
        assert case.touched == [case.user]

    disconnects(catalog_service, monkeypatch, scenario)


def test_star_finishes_after_its_client_disconnects(
    catalog_service, monkeypatch
):
    async def scenario(case):
        request = case.call("star", albumId=case.album)
        assert await settle(lambda: case.provider.started == [ALBUM])
        request.disconnect()
        await asyncio.sleep(0.05)
        assert not request.task.done() and case.provider.cancelled == []
        case.provider.release(ALBUM)
        assert (await request.finished()).status == 200
        assert case.album in case.library.stars(case.user)
        assert case.touched == [case.user]

    disconnects(catalog_service, monkeypatch, scenario)


def test_disconnect_stops_the_top_songs_lookup(catalog_service, monkeypatch):
    async def scenario(case):
        catalog = case.catalog
        # A known artist page names the list, so only its lookup runs.
        catalog.extras.save_page(ARTIST, {"topSongsBrowseId": TOP_LIST})
        request = case.call("getTopSongs", id=case.artist)
        assert await settle(lambda: case.provider.started == [TOP_LIST])
        assert case.provider.calls == [
            {"operation": "top_songs", "source": TOP_LIST}
        ]
        request.disconnect()
        await request.finished()
        # The lookup has stopped before the app returned its response.
        assert case.stopped == [TOP_LIST]
        assert case.provider.cancelled == [TOP_LIST]
        assert case.provider.slots._value == 2
        assert request.status == 499
        assert case.touched == []
        # A stopped request is not an outage, and nothing is stored.
        assert not catalog.extras.failures
        assert catalog.extras.store.read(ARTIST)["tops"] is None

    disconnects(catalog_service, monkeypatch, scenario)


def test_top_songs_continue_for_the_remaining_request(
    catalog_service, monkeypatch
):
    async def scenario(case):
        leaving = case.call("getTopSongs", id=case.artist)
        assert await settle(lambda: case.provider.started == [ARTIST])
        staying = case.call("getTopSongs", id=case.artist)
        await asyncio.sleep(0.05)
        leaving.disconnect()
        assert (await leaving.finished()).status == 499
        case.provider.release(ARTIST)
        reply = (await staying.finished()).subsonic()
        assert reply["status"] == "ok"
        assert case.provider.cancelled == [ARTIST]
        assert case.provider.finished == [ARTIST]
        assert case.touched == [case.user]

    disconnects(catalog_service, monkeypatch, scenario)


@pytest.mark.parametrize("method", ["search2", "search3"])
def test_disconnected_search_frees_its_worker(
    catalog_service, monkeypatch, method
):
    async def scenario(case):
        request = case.call(method, query="daft")
        assert await settle(lambda: case.provider.started == ["daft"])
        request.disconnect()
        assert (await request.finished()).status == 499
        assert case.catalog.search_lookups == {}
        assert case.catalog.searchers == {}
        assert case.touched == []
        # The request does not await the shared lookup task it cancelled.
        assert await settle(lambda: case.stopped == ["daft"])
        assert case.provider.cancelled == ["daft"]
        assert case.provider.slots._value == 2

    disconnects(catalog_service, monkeypatch, scenario)


def test_shared_search_continues_for_the_remaining_request(
    catalog_service, monkeypatch
):
    async def scenario(case):
        leaving = case.call("search3", query="daft")
        assert await settle(lambda: case.provider.started == ["daft"])
        staying = case.call("search3", query="daft")
        lookups = case.catalog.search_lookups
        assert await settle(
            lambda: [lookup["waiters"] for lookup in lookups.values()] == [2]
        )
        leaving.disconnect()
        assert (await leaving.finished()).status == 499
        await asyncio.sleep(0.05)
        assert case.provider.cancelled == []
        case.provider.release("daft")
        result = (await staying.finished()).subsonic()["searchResult3"]
        assert result["song"]
        assert len(case.provider.calls) == 1
        assert case.touched == [case.user]
        assert case.catalog.search_lookups == {}
        assert case.catalog.searchers == {}

    disconnects(catalog_service, monkeypatch, scenario)


@pytest.mark.parametrize("method", ["getArtistInfo", "getArtistInfo2"])
def test_disconnect_stops_artist_info(catalog_service, monkeypatch, method):
    async def scenario(case):
        request = case.call(method, id=case.artist)
        assert await settle(lambda: case.provider.started == [ARTIST])
        assert case.provider.calls == [
            {"operation": "artist", "source": ARTIST}
        ]
        request.disconnect()
        assert (await request.finished()).status == 499
        assert case.stopped == case.provider.cancelled == [ARTIST]
        assert case.provider.slots._value == 2
        assert case.touched == []
        # A stopped request is not an outage, and nothing is stored.
        extras = case.catalog.extras
        assert not extras.failures
        assert extras.store.read(ARTIST) is None

    disconnects(catalog_service, monkeypatch, scenario)

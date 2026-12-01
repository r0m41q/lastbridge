import asyncio
from types import SimpleNamespace

import pytest
from support.asgi import SubsonicCall
from support.catalog import ALBUM, ARTIST, CREDITS
from support.search import GatedSearchProvider, settle


def disconnects(catalog_service, monkeypatch, scenario):
    """Run scenario(case) on the app's loop with a gated metadata provider."""
    client, app, _, keys = catalog_service
    services = app.state.services
    touched = []
    monkeypatch.setattr(services.mixes, "touch", touched.append)

    async def run():
        provider = GatedSearchProvider()
        services.catalog.provider = provider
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
            assert await settle(lambda: provider.running == 0)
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
        gated, stopped = case.provider, []

        async def fetch(payload):
            # Like the real provider, which drains its killed worker, finish
            # stopping a cancelled lookup a few loop turns later.
            try:
                return await gated.fetch(payload)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)
                stopped.append(gated.key(payload))
                raise

        case.catalog.provider = SimpleNamespace(fetch=fetch)
        source = ALBUM if kind == "album" else ARTIST
        request = case.call(method, post=post, id=getattr(case, kind))
        assert await settle(lambda: case.provider.started == [source])
        request.disconnect()
        await request.finished()
        # The lookup has stopped before the app returned its response.
        assert stopped == [source]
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

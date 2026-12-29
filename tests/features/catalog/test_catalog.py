import asyncio
import json
import sys
from dataclasses import replace
from xml.etree.ElementTree import fromstring

import httpx
import pytest
from support.accounts import drop_sync_tables
from support.build_accounts import make_accounts
from support.build_catalog import make_catalog
from support.catalog import (
    ART,
    SONG,
    VIDEO,
    body,
    get,
    search,
)
from support.search import PagedSearchProvider, settle

from lastbridge.features.catalog.adapters.youtube.provider import (
    MetadataProvider,
)
from lastbridge.features.catalog.domain.documents import (
    artwork_url,
    identity,
    image_url,
)
from lastbridge.shared.errors import CatalogError


def test_public_extensions_only_advertise_implemented_features(
    catalog_service,
):
    client = catalog_service[0]
    data = body(client.get("/rest/getOpenSubsonicExtensions.view?f=json"))
    assert data["openSubsonicExtensions"] == [
        {"name": "apiKeyAuthentication", "versions": [1]},
        {"name": "formPost", "versions": [1]},
        {"name": "songLyrics", "versions": [1]},
        {"name": "topSongsByArtistId", "versions": [1]},
    ]
    root = fromstring(client.get("/rest/getOpenSubsonicExtensions").content)
    ns = {"s": "http://subsonic.org/restapi"}
    assert root.find("s:openSubsonicExtensions/s:versions", ns).text == "1"


def test_relations_artists_albums_songs_and_restart(catalog_service):
    _, app, provider, _ = catalog_service
    result = search(catalog_service)
    assert len(result["song"]) == 1  # deduplicated; video rejected
    song, album, artist = (result[k][0] for k in ("song", "album", "artist"))
    assert song["albumId"] == album["id"]
    assert song["parent"] == album["id"]
    assert song["artistId"] == album["artistId"] == artist["id"]
    assert song["id"] != album["id"] != artist["id"]
    detail = body(get(catalog_service, "getAlbum", id=album["id"]))["album"]
    assert detail["songCount"] == 2
    assert detail["duration"] == 674
    assert [s["track"] for s in detail["song"]] == [1, 2]
    assert detail["song"][0]["id"] == song["id"]
    assert (
        body(get(catalog_service, "getSong", id=song["id"]))["song"]["year"]
        == 2013
    )
    artist_detail = body(get(catalog_service, "getArtist", id=artist["id"]))[
        "artist"
    ]
    assert artist_detail["album"][0]["id"] == album["id"]
    assert artist_detail["id"] == artist["id"]
    store = make_accounts(app.state.config.data_dir)
    restored = make_catalog(store, provider)
    # Artist enumeration adds the previously unknown release type without
    # losing the hydrated album's tracks or changing its identity.
    assert asyncio.run(restored.detail(album["id"], "album")) == (
        detail | {"releaseTypes": ["album"]}
    )
    assert restored.read(song["id"])["source"] == VIDEO
    # Sparse subsequent search data must preserve hydrated track/year/ordering.
    restored.song(SONG)
    assert restored.read(song["id"])["document"]["track"] == 1
    assert "http" not in json.dumps(result)


@pytest.mark.parametrize(
    "method,field",
    [("search2", "searchResult2"), ("search3", "searchResult3")],
)
def test_xml_json_equivalence_and_escaped_text(catalog_service, method, field):
    data = body(get(catalog_service, method, query="Daft Punk"))[field]
    response = get(
        catalog_service, method + ".view", query="Daft Punk", f="xml"
    )
    root = fromstring(response.content)
    ns = {"s": "http://subsonic.org/restapi"}
    song = root.find(f"s:{field}/s:song", ns)
    assert song.attrib["title"] == data["song"][0]["title"]
    assert song.attrib["isDir"] == "false"
    assert song.attrib["id"] == data["song"][0]["id"]
    album = root.find(f"s:{field}/s:album", ns)
    assert album.attrib["id"] == data["album"][0]["id"]
    if method == "search2":
        assert album.attrib["title"] == "RAM"
        assert album.attrib["isDir"] == "true"


def test_search_never_populates_saved_library_or_cross_user_state(
    catalog_service,
):
    _, _, provider, keys = catalog_service
    search(catalog_service)
    count = len(provider.calls)
    for key in (keys["admin"], keys["alice"]):
        for query in ("", '""', "   "):
            result = body(
                get(catalog_service, "search3", apiKey=key, query=query)
            )
            assert result["searchResult3"] == {
                "artist": [],
                "album": [],
                "song": [],
            }
        assert (
            body(get(catalog_service, "getArtists", apiKey=key))["artists"][
                "index"
            ]
            == []
        )
        assert (
            body(
                get(
                    catalog_service, "getAlbumList2", apiKey=key, type="newest"
                )
            )["albumList2"]["album"]
            == []
        )
        assert (
            body(get(catalog_service, "getStarred2", apiKey=key))["starred2"][
                "song"
            ]
            == []
        )
    assert len(provider.calls) == count
    # Public provider metadata is retrievable by another linked user. This
    # permission does not expose private saved-library membership or queries.
    song = identity("song", VIDEO)
    assert (
        body(get(catalog_service, "getSong", apiKey=keys["alice"], id=song))[
            "song"
        ]["id"]
        == song
    )


def test_search_paging_snapshot_and_zero_counts(catalog_service):
    _, app, provider, _ = catalog_service
    first = search(catalog_service)
    second = body(
        get(catalog_service, "search3", query="Daft Punk", songOffset=1)
    )
    assert second["searchResult3"]["song"] == []
    assert len(provider.calls) == 1
    assert first["song"]
    result = body(
        get(
            catalog_service,
            "search3",
            query="another",
            artistCount=0,
            albumCount=0,
            songCount=0,
        )
    )
    assert result["searchResult3"]["song"] == []
    assert len(provider.calls) == 1
    for i in range(35):
        asyncio.run(app.state.services.catalog.search(i, "query", ["songs"]))
    assert len(app.state.services.catalog.searches) == 32


@pytest.mark.parametrize("method", ["search2", "search3"])
@pytest.mark.parametrize(
    "params,limit",
    [
        # Navic: searchID3 defaults to 20 of each kind at offset 0.
        ({"artistCount": 20, "albumCount": 20, "songCount": 20}, 20),
        ({}, 20),
        ({"songOffset": 20}, 100),
        ({"artistCount": 0, "albumCount": 0, "songCount": 21}, 100),
    ],
)
def test_search_reads_only_needed_provider_depth(
    catalog_service, method, params, limit
):
    provider = catalog_service[2]
    response = body(get(catalog_service, method, query="Daft", **params))
    assert response["status"] == "ok"
    assert [c["limit"] for c in provider.calls] == [limit]


def test_search_pages_past_provider_cap_reuse_deep_snapshot(
    catalog_service, monkeypatch
):
    provider = PagedSearchProvider(150)
    monkeypatch.setattr(
        catalog_service[1].state.services.catalog, "provider", provider
    )
    params = {"query": "Daft", "artistCount": 0, "albumCount": 0}
    for offset in (0, 20, 40, 90, 90):
        songs = body(
            get(
                catalog_service,
                "search3",
                songOffset=offset,
                songCount=20,
                **params,
            )
        )["searchResult3"]["song"]
        assert len(songs) == (10 if offset == 90 else 20)
    assert [c["limit"] for c in provider.calls] == [20, 100]


@pytest.mark.parametrize(
    "method,params,code",
    [
        ("search3", {}, 10),
        ("search3", {"query": "x", "songCount": -1}, 10),
        ("search3", {"query": "x", "albumOffset": "bad"}, 10),
        ("search3", {"query": "x", "songCount": "all"}, 10),
        ("search3", {"query": "x" * 257}, 10),
        ("search3", {"query": "x", "musicFolderId": 2}, 70),
        ("getSong", {}, 10),
        ("getSong", {"id": "missing"}, 70),
        ("getAlbumList2", {"type": "not-real"}, 10),
        ("getCoverArt", {"id": "missing"}, 70),
        ("getCoverArt", {"id": "x", "size": 9000}, 10),
        ("getPlaylist", {"id": "missing"}, 70),
        ("stream", {"id": "missing"}, 70),
    ],
)
def test_errors(catalog_service, method, params, code):
    assert (
        body(get(catalog_service, method, **params))["error"]["code"] == code
    )


def test_wrong_type_missing_and_provider_outage(catalog_service):
    _, _, provider, _ = catalog_service
    result = search(catalog_service)
    song = result["song"][0]
    assert (
        body(get(catalog_service, "getArtist", id=song["id"]))["error"]["code"]
        == 70
    )
    provider.fail = True
    assert body(get(catalog_service, "getSong", id=song["id"]))["song"] == song
    error = body(get(catalog_service, "getAlbum", id=song["albumId"]))["error"]
    assert error == {"code": 0, "message": "Metadata provider unavailable"}
    assert (
        body(get(catalog_service, "search3", query="uncached"))["status"]
        == "failed"
    )
    assert catalog_service[0].get("/health/ready").status_code == 200


def test_authentication_required_for_all_catalog_and_artwork(catalog_service):
    client, _, provider, keys = catalog_service
    for method in (
        "search3",
        "getCoverArt",
        "getAlbum",
        "getArtist",
        "getSong",
        "getMusicFolders",
        "getTopSongs",
    ):
        assert (
            body(client.get("/rest/" + method + "?f=json"))["error"]["code"]
            == 40
        )
        assert (
            body(get(catalog_service, method, apiKey=keys["unlinked"]))[
                "error"
            ]["code"]
            == 50
        )
    assert provider.calls == []


def test_radio_metadata_does_not_wait_for_album_browsing(monkeypatch):
    provider = MetadataProvider()

    class Process:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def spawn(*args, **kwargs):
        return Process()

    async def exchange(process, payload):
        return b'{"data":{"tracks":[]}}'

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(provider, "exchange", exchange)

    async def exercise():
        await provider.slots.acquire()
        await provider.slots.acquire()
        try:
            result = await provider.fetch({"operation": "radio"})
            assert result == {"tracks": []}
        finally:
            provider.slots.release()
            provider.slots.release()

    asyncio.run(exercise())


def test_profile_roles_and_browsing_post(catalog_service):
    client, _, _, keys = catalog_service
    user = body(get(catalog_service, "getUser", username="admin"))["user"]
    assert user["folder"] == [1]
    assert user["streamRole"] is True
    assert user["downloadRole"] is True
    assert user["scrobblingEnabled"] is False
    assert "listenbrainz_name" not in user
    assert (
        body(get(catalog_service, "getUser", username="alice"))["error"][
            "code"
        ]
        == 50
    )
    assert (
        body(get(catalog_service, "getPlaylists", username="alice"))["error"][
            "code"
        ]
        == 50
    )
    response = client.post(
        "/rest/getMusicFolders.view",
        data={
            "apiKey": keys["admin"],
            "v": "1.16.1",
            "c": "test",
            "f": "json",
        },
    )
    assert body(response)["musicFolders"]["musicFolder"][0]["id"] == 1
    assert (
        body(get(catalog_service, "getMusicDirectory", id="1"))["directory"][
            "child"
        ]
        == []
    )
    result = search(catalog_service)
    artist_dir = body(
        get(catalog_service, "getMusicDirectory", id=result["artist"][0]["id"])
    )["directory"]
    assert artist_dir["child"][0]["isDir"] is True
    album_dir = body(
        get(catalog_service, "getMusicDirectory", id=result["album"][0]["id"])
    )["directory"]
    assert album_dir["child"][0]["isDir"] is False


@pytest.mark.parametrize(
    "url",
    [
        "http://lh3.googleusercontent.com/a",
        "https://localhost/a",
        "https://lh3.googleusercontent.com.attacker.test/a",
        "https://lh3.googleusercontent.com@127.0.0.1/a",
        "https://lh3.googleusercontent.com:8443/a",
        "file:///etc/passwd",
        "https://lh3.googleusercontent.com:bad/a",
    ],
)
def test_artwork_host_restrictions(url):
    assert image_url(url) is None


def test_artwork_proxy_bounded_and_no_redirects(catalog_service):
    _, app, _, _ = catalog_service
    song = search(catalog_service)["song"][0]
    seen = []

    async def run(status=200, headers=None, data=b"image fixture"):
        def handle(request):
            seen.append(request)
            assert str(request.url) in (artwork_url(ART), ART)
            assert "apiKey" not in str(request.url)
            return httpx.Response(
                status,
                headers=headers or {"content-type": "image/jpeg"},
                content=data,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle)
        ) as client:
            return await app.state.services.catalog.artwork(client, song["id"])

    assert asyncio.run(run()) == (b"image fixture", "image/jpeg")
    with pytest.raises(CatalogError, match="provider unavailable"):
        asyncio.run(run(302, {"location": "http://127.0.0.1/private"}))
    assert len(seen) == 3
    with pytest.raises(CatalogError, match="Artwork unavailable"):
        asyncio.run(run(headers={"content-type": "text/html"}))
    with pytest.raises(CatalogError, match="size limit"):
        asyncio.run(run(data=b"x" * (2 * 1024 * 1024 + 1)))


def test_migration_from_v1_preserves_accounts(tmp_path):
    store = make_accounts(tmp_path)
    store.create_user("admin", "a sufficiently long password", bootstrap=True)
    with store.repository.database.transaction() as connection:
        drop_sync_tables(connection)
        connection.execute("DROP TABLE favorite_tracks")
        connection.execute("DROP TABLE favorites")
        connection.execute("DROP TABLE save_jobs")
        connection.execute("DROP TABLE media_files")
        connection.execute("ALTER TABLE users DROP COLUMN library_changed")
        connection.execute("DROP TABLE catalog")
        connection.execute("PRAGMA user_version=1")
    migrated = make_accounts(tmp_path)
    assert migrated.user("admin")["admin"] == 1
    with migrated.repository.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 28
        assert (
            connection.execute("SELECT count(*) FROM catalog").fetchone()[0]
            == 0
        )


def test_provider_timeout_kills_worker_and_releases_slot(monkeypatch):
    original = asyncio.create_subprocess_exec
    processes = []

    async def slow(*args, **kwargs):
        process = await original(
            sys.executable, "-c", "import time; time.sleep(30)", **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow)

    async def run():
        provider = MetadataProvider(timeout=0.05)
        with pytest.raises(CatalogError):
            await provider.fetch({"operation": "search"})
        assert processes[0].returncode is not None
        assert provider.slots._value == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "script,match",
    [
        ("import sys; sys.stdin.read(); print('x'*9000000)", "size limit"),
        ("import sys; sys.stdin.read(); print('[]')", "unavailable"),
        ("import sys; sys.stdin.read(); print('not json')", "unavailable"),
    ],
)
def test_worker_response_limits_and_cleanup(monkeypatch, script, match):
    original = asyncio.create_subprocess_exec
    processes = []

    async def worker(*args, **kwargs):
        process = await original(sys.executable, "-c", script, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", worker)

    async def run():
        provider = MetadataProvider(timeout=3)
        with pytest.raises(CatalogError, match=match):
            await provider.fetch({"operation": "search"})
        assert processes[0].returncode is not None
        assert provider.slots._value == 2

    asyncio.run(run())


def test_worker_concurrency_waits_for_third_search_category(monkeypatch):
    original = asyncio.create_subprocess_exec
    processes = []

    async def worker(*args, **kwargs):
        process = await original(
            sys.executable,
            "-c",
            "import json, sys, time; "
            "payload = json.load(sys.stdin); time.sleep(1.1); "
            "print(json.dumps({'data': {payload['kinds'][0]: []}}))",
            **kwargs,
        )
        processes.append(process)
        assert sum(p.returncode is None for p in processes) <= 2
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", worker)

    async def run():
        provider = MetadataProvider(timeout=5)
        kinds = ["albums", "artists", "songs"]
        results = await asyncio.gather(
            *(
                provider.fetch(
                    {"operation": "search", "query": "hotel", "kinds": [k]}
                )
                for k in kinds
            )
        )
        assert results == [{k: []} for k in kinds]
        assert len(processes) == 3
        assert all(p.returncode == 0 for p in processes)
        assert provider.slots._value == 2

    asyncio.run(run())


def test_worker_concurrency_rejects_waiters_at_deadline(monkeypatch):
    async def unexpected(*args, **kwargs):
        raise AssertionError("No subprocess should be started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected)

    async def run():
        provider = MetadataProvider(timeout=0.05)
        await provider.slots.acquire()
        await provider.slots.acquire()
        with pytest.raises(CatalogError, match="busy"):
            await provider.fetch({})
        provider.slots.release()
        provider.slots.release()

    asyncio.run(run())


def test_cancelled_waiter_does_not_take_worker_slot(monkeypatch):
    async def unexpected(*args, **kwargs):
        raise AssertionError("No subprocess should be started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected)

    async def run():
        provider = MetadataProvider()
        await provider.slots.acquire()
        await provider.slots.acquire()
        waiting = asyncio.create_task(provider.fetch({}))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        provider.slots.release()
        provider.slots.release()
        assert provider.slots._value == 2

    asyncio.run(run())


def sleeping_worker(monkeypatch, processes):
    original = asyncio.create_subprocess_exec

    async def worker(*args, **kwargs):
        process = await original(
            sys.executable, "-c", "import time; time.sleep(30)", **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", worker)


def test_cancelled_worker_is_stopped_and_releases_slot(monkeypatch):
    processes = []
    sleeping_worker(monkeypatch, processes)

    async def run():
        provider = MetadataProvider()
        lookup = asyncio.create_task(provider.fetch({"operation": "search"}))
        assert await settle(lambda: processes)
        lookup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lookup
        assert processes[0].returncode is not None
        assert provider.slots._value == 2

    asyncio.run(run())


def test_repeated_cancel_during_worker_cleanup_releases_slot(monkeypatch):
    processes = []
    sleeping_worker(monkeypatch, processes)

    async def run():
        provider = MetadataProvider()
        draining = asyncio.Event()

        async def stalled_drain():
            # Cleanup drains the killed worker; hold it there until the
            # lookup is cancelled a second time.
            draining.set()
            await asyncio.Event().wait()

        lookup = asyncio.create_task(provider.fetch({"operation": "search"}))
        assert await settle(lambda: processes)
        process = processes[0]
        drain = process.communicate
        process.communicate = stalled_drain
        lookup.cancel()
        assert await settle(draining.is_set)
        lookup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lookup
        assert provider.slots._value == 2
        await drain()
        assert process.returncode is not None

    asyncio.run(run())


def record_started(monkeypatch, provider):
    """Sources whose lookup reached a worker, in start order."""
    started = []
    exchange = provider.exchange

    async def record(process, payload):
        started.append(payload["source"])
        return await exchange(process, payload)

    monkeypatch.setattr(provider, "exchange", record)
    return started


def browse(provider, operation, source, **extra):
    return asyncio.create_task(
        provider.fetch({"operation": operation, "source": source} | extra)
    )


async def stop_all(provider, lookups, processes):
    for lookup in lookups:
        lookup.cancel()
    await asyncio.gather(*lookups, return_exceptions=True)
    assert all(process.returncode is not None for process in processes)
    assert provider.slots._value == 2
    assert provider.artist_slots._value == 2


def test_artist_lookup_does_not_wait_for_album_lookups(monkeypatch):
    processes = []
    sleeping_worker(monkeypatch, processes)

    async def run():
        provider = MetadataProvider()
        started = record_started(monkeypatch, provider)
        lookups = [browse(provider, "album", s) for s in ("a1", "a2", "a3")]
        assert await settle(lambda: started == ["a1", "a2"])
        await asyncio.sleep(0.05)
        assert started == ["a1", "a2"]

        lookups.append(browse(provider, "artist", "r1", releases=True))
        assert await settle(lambda: started == ["a1", "a2", "r1"])
        await stop_all(provider, lookups, processes)

    asyncio.run(run())


def test_artist_capacity_is_bounded_and_not_used_by_albums(monkeypatch):
    processes = []
    sleeping_worker(monkeypatch, processes)

    async def run():
        provider = MetadataProvider()
        started = record_started(monkeypatch, provider)
        lookups = [
            browse(provider, "artist", s, releases=True)
            for s in ("r1", "r2", "r3")
        ]
        assert await settle(lambda: started == ["r1", "r2"])
        await asyncio.sleep(0.05)
        assert started == ["r1", "r2"]

        lookups.append(browse(provider, "album", "a1"))
        assert await settle(lambda: started == ["r1", "r2", "a1"])

        lookups[0].cancel()
        assert await settle(lambda: started == ["r1", "r2", "a1", "r3"])
        await stop_all(provider, lookups, processes)

    asyncio.run(run())


def test_top_songs_and_info_lookups_never_use_artist_capacity(monkeypatch):
    processes = []
    sleeping_worker(monkeypatch, processes)

    async def run():
        provider = MetadataProvider()
        started = record_started(monkeypatch, provider)
        lookups = [
            browse(provider, "top_songs", "t1"),
            browse(provider, "artist", "info"),
            browse(provider, "top_songs", "t2"),
        ]
        assert await settle(lambda: started == ["t1", "info"])
        await asyncio.sleep(0.05)
        # The third waits for a general worker, not for a free artist one.
        assert started == ["t1", "info"]
        assert provider.artist_slots._value == 2
        assert provider.playlist_slots._value == 1

        lookups.append(browse(provider, "artist", "r1", releases=True))
        assert await settle(lambda: started == ["t1", "info", "r1"])
        await stop_all(provider, lookups, processes)

    asyncio.run(run())


def test_artist_lookup_wait_counts_toward_deadline(monkeypatch):
    async def unexpected(*args, **kwargs):
        raise AssertionError("No subprocess should be started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected)

    async def run():
        provider = MetadataProvider(timeout=0.05)
        await provider.artist_slots.acquire()
        await provider.artist_slots.acquire()
        with pytest.raises(CatalogError, match="busy"):
            await provider.fetch(
                {"operation": "artist", "source": "r3", "releases": True}
            )
        provider.artist_slots.release()
        provider.artist_slots.release()
        assert provider.artist_slots._value == 2
        assert provider.slots._value == 2

    asyncio.run(run())


def test_album_required_fields_and_created_date_survive_updates(
    catalog_service,
):
    result = search(catalog_service)
    album = result["album"][0]
    assert (
        set(("id", "name", "songCount", "duration", "created")) <= album.keys()
    )
    detailed = body(get(catalog_service, "getAlbum", id=album["id"]))["album"]
    assert detailed["created"] == album["created"]


def test_artwork_http_response_and_xml_profile(catalog_service):
    client, app, _, _ = catalog_service
    item = search(catalog_service)["song"][0]
    original = app.state.services.http_client
    mock = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                headers={"content-type": "image/jpeg"},
                content=b"image fixture",
            )
        )
    )
    app.state.services = replace(app.state.services, http_client=mock)
    try:
        response = get(
            catalog_service, "getCoverArt.view", id=item["id"], size=200
        )
        assert response.content == b"image fixture"
        assert response.headers["content-type"] == "image/jpeg"
        assert "location" not in response.headers
    finally:
        app.state.services = replace(app.state.services, http_client=original)
        asyncio.run(mock.aclose())
    root = fromstring(
        get(catalog_service, "getUser", username="admin", f="xml").content
    )
    user = root.find("{http://subsonic.org/restapi}user")
    assert user.attrib["scrobblingEnabled"] == "false"
    assert user.find("{http://subsonic.org/restapi}folder").text == "1"


def test_unresolved_tracks_have_generic_content_type_for_feishin(
    catalog_service,
):
    result = search(catalog_service)
    song = result["song"][0]
    assert song["contentType"] == "application/octet-stream"
    album = body(get(catalog_service, "getAlbum", id=song["albumId"]))["album"]
    assert all(
        s["contentType"] == "application/octet-stream" for s in album["song"]
    )
    assert all("bitRate" not in s and "suffix" not in s for s in album["song"])


def test_cached_album_and_song_content_type_without_metadata_refetch(
    catalog_service,
):
    _, app, provider, _ = catalog_service
    result = search(catalog_service)
    song = result["song"][0]
    album = body(get(catalog_service, "getAlbum", id=song["albumId"]))["album"]
    # Reproduce existing persisted metadata from before the compatibility fix.
    with app.state.services.database.transaction() as connection:
        rows = connection.execute("SELECT id,document FROM catalog").fetchall()
        for row in rows:
            document = json.loads(row["document"])
            document.pop("contentType", None)
            for entry in document.get("song", []):
                entry.pop("contentType", None)
            connection.execute(
                "UPDATE catalog SET document=? WHERE id=?",
                (json.dumps(document), row["id"]),
            )
    provider.fail = True
    fetched = body(get(catalog_service, "getAlbum", id=album["id"]))["album"]
    assert all(
        s["contentType"] == "application/octet-stream" for s in fetched["song"]
    )
    fetched_song = body(get(catalog_service, "getSong", id=song["id"]))["song"]
    assert fetched_song["contentType"] == "application/octet-stream"
    assert fetched_song["id"] == song["id"]
    # Folder-style browsing must supply the same contract, including XML.
    root = fromstring(
        get(
            catalog_service, "getMusicDirectory", id=album["id"], f="xml"
        ).content
    )
    child = root.find(
        "{http://subsonic.org/restapi}directory/"
        "{http://subsonic.org/restapi}child"
    )
    assert child.attrib["contentType"] == "application/octet-stream"


@pytest.mark.parametrize("method", ["search2", "search3"])
@pytest.mark.parametrize("count", [101, 500, 2**31 - 1])
def test_large_client_search_counts_are_accepted(
    catalog_service, method, count
):
    _, _, provider, _ = catalog_service
    for query in ("", "Daft Punk"):
        response = body(
            get(
                catalog_service,
                method,
                query=query,
                artistCount=count,
                albumCount=count,
                songCount=count,
            )
        )
        assert response["status"] == "ok"
        result = response[
            "searchResult2" if method == "search2" else "searchResult3"
        ]
        assert all(len(rows) <= 100 for rows in result.values())
        if not query:
            assert provider.calls == []
        else:
            assert result["song"]


def test_feishin_form_post_song_count_500_on_empty_library(catalog_service):
    client, _, provider, keys = catalog_service
    result = body(
        client.post(
            "/rest/search3.view",
            data={
                "apiKey": keys["admin"],
                "v": "1.13.0",
                "c": "Feishin",
                "f": "json",
                "query": "",
                "artistCount": 0,
                "albumCount": 0,
                "songCount": 500,
            },
        )
    )
    assert result["status"] == "ok"
    assert result["searchResult3"] == {"artist": [], "album": [], "song": []}
    assert provider.calls == []


def test_large_requested_song_page_remains_bounded(catalog_service):
    _, _, provider, _ = catalog_service

    async def many(payload):
        provider.calls.append(payload)
        return {"songs": [SONG | {"videoId": f"{i:011d}"} for i in range(150)]}

    provider.fetch = many
    result = body(
        get(
            catalog_service,
            "search3",
            query="many tracks",
            artistCount=0,
            albumCount=0,
            songCount=500,
        )
    )
    assert result["status"] == "ok"
    assert len(result["searchResult3"]["song"]) == 100
    assert len(provider.calls) == 1
    end = body(
        get(
            catalog_service,
            "search3",
            query="many tracks",
            artistCount=0,
            albumCount=0,
            songCount=500,
            songOffset=100,
        )
    )
    assert end["searchResult3"]["song"] == []
    assert len(provider.calls) == 1


@pytest.mark.parametrize("explicit", [True, False, None, "false"])
def test_song_persists_explicit_status_only_when_known(
    catalog_service, explicit
):
    catalog = catalog_service[1].state.services.catalog
    song = catalog.song(SONG | {"isExplicit": explicit})
    restored = catalog.read(song["id"])["document"]
    if type(explicit) is bool:
        assert restored["isExplicit"] is explicit
        # Sparse old payloads cannot erase an established version flag.
        catalog.song(SONG)
        assert catalog.read(song["id"])["document"]["isExplicit"] is explicit
    else:
        assert "isExplicit" not in restored


def test_paginated_playlist_has_its_own_metadata_deadline(monkeypatch):
    original = asyncio.create_subprocess_exec
    processes = []

    async def worker(*args, **kwargs):
        process = await original(
            sys.executable,
            "-c",
            "import json, sys, time; json.load(sys.stdin); "
            "time.sleep(0.15); print(json.dumps({'data': {'tracks': []}}))",
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", worker)

    async def scenario():
        provider = MetadataProvider(timeout=0.03, playlist_timeout=2)
        result = await provider.fetch({"operation": "playlist"})
        assert result == {"tracks": []}
        with pytest.raises(CatalogError):
            await provider.fetch({"operation": "search"})
        assert all(process.returncode is not None for process in processes)
        assert provider.playlist_slots._value == 1
        assert provider.slots._value == 2

    asyncio.run(scenario())

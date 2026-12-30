"""Radio fallback through ListenBrainz radio (spec radio-fallback)."""

import asyncio
import logging
import time

import httpx
import pytest
from support.catalog import SONG, body, get, search
from support.mix_offer import mbid
from support.radio import request, selected, track
from support.sync import rows, run, uid

import lbbridge.features.radio.application.fallback as fallback_module
import lbbridge.features.radio.application.service as radio_module
from lbbridge.providers.listenbrainz.client import ListenBrainz
from lbbridge.providers.listenbrainz.limiter import Limiter
from lbbridge.shared.errors import CatalogError
from lbbridge.shared.listening import ListenError

SEED_ARTIST, SEED_RECORDING = mbid(90_001), mbid(90_002)
SEED_ARTISTS = (SEED_ARTIST, mbid(90_003))  # The main artist first.
ARTIST = SONG["artists"][0]["name"]
RADIO = [
    (ARTIST, SONG["title"]),
    (ARTIST, "Track 1"),
    (ARTIST, "Track 1"),
    (ARTIST, "Track 2"),
    ("Wrong Artist", "Track 3"),
]


def found(artists=SEED_ARTISTS):
    """What ListenBrainz identifies the seed as."""
    return {
        "recording_mbid": SEED_RECORDING,
        "artist_mbids": list(artists),
        "title": SONG["title"],
        "artist": ARTIST,
        "album": None,
    }


def offer(fake, songs, recordings=None):
    """ListenBrainz knows the seed, and its artist radio holds the songs."""
    recordings = recordings or [mbid(i) for i in range(1, len(songs) + 1)]
    names = {
        recording: {
            "artist": artist,
            "title": title,
            "album": None,
            "artist_mbids": [SEED_ARTIST],
            "first_artist": first[0] if first else None,
        }
        for recording, (artist, title, *first) in zip(
            recordings, songs, strict=True
        )
    }
    fake.default("lookup", found())
    fake.default(
        "radio_artist",
        [
            {
                "recording_mbid": recording,
                "artist_mbid": SEED_ARTIST,
                "artist": name["artist"],
                "listen_count": 1,
            }
            for recording, name in names.items()
        ],
    )
    fake.default(
        "recordings_metadata",
        lambda wanted: {key: names[key] for key in wanted if key in names},
    )


def asked(fake, method=None):
    """The fallback's requests: the only interactive ones."""
    return [
        (call.method, call.args)
        for call in fake.calls
        if call.priority == "interactive" and method in (None, call.method)
    ]


def titles(songs):
    return [song["title"] for song in songs]


@pytest.fixture
def fallback_service(radio_service, monkeypatch, fake_listenbrainz):
    """YouTube radio is empty and ListenBrainz radio offers RADIO, in the
    order given."""
    service, _ = radio_service
    app = service[1]
    original = app.state.services.catalog.provider.fetch

    async def fetch(payload):
        if payload["operation"] == "radio":
            return {"tracks": []}
        if payload["operation"] == "search" and payload["kinds"] == ["songs"]:
            return {"songs": [track(i) for i in range(1, 4)]}
        return await original(payload)

    monkeypatch.setattr(app.state.services.catalog.provider, "fetch", fetch)
    monkeypatch.setattr(fallback_module, "shuffle", lambda pairs: None)
    offer(fake_listenbrainz, RADIO)
    return service, fake_listenbrainz


def unlink(service, name):
    """MetaBrainz no longer accepts the user's link."""
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_tokens=NULL,link_status='relink' "
            "WHERE id=?",
            (uid(service, name),),
        )


def primary_radio(monkeypatch, service, behaviour):
    monkeypatch.setattr(service[1].state.services.catalog, "radio", behaviour)


@pytest.mark.parametrize("failure", ["empty", "error", "timeout", "filtered"])
def test_fallback_on_empty_failed_slow_or_exhausted_primary(
    fallback_service, monkeypatch, failure
):
    service, fake = fallback_service
    app = service[1]
    seed = search(service)["song"][0]

    async def primary(source):
        if failure == "error":
            raise CatalogError()
        if failure == "timeout":
            await asyncio.Event().wait()
        return [seed] if failure == "filtered" else []

    primary_radio(monkeypatch, service, primary)
    monkeypatch.setattr(radio_module, "PRIMARY_DEADLINE", 0.01)
    songs = selected(request(service))
    assert titles(songs) == ["Track 1", "Track 2"]
    requests = [
        ("lookup", ("admin-access", seed["artist"], seed["title"], None)),
        (
            "radio_artist",
            ("admin-access", SEED_ARTIST, "easy", 5, 4, 50, 100),
        ),
        ("recordings_metadata", ([mbid(i) for i in range(1, 6)],)),
    ]
    assert asked(fake) == requests
    assert selected(request(service)) == songs
    assert asked(fake) == requests
    playlist = app.state.services.radio.playlist_id(uid(service))
    response = get(service, "getPlaylist", id=playlist)
    assert body(response)["playlist"]["entry"] == songs
    assert not rows(service, "favorites")
    assert not rows(service, "save_jobs")
    assert not app.state.services.audio.entries


def test_healthy_primary_does_not_ask_listenbrainz(
    fallback_service, monkeypatch
):
    service, fake = fallback_service
    song = service[1].state.services.catalog.song(track(9))

    async def primary(source):
        return [song]

    primary_radio(monkeypatch, service, primary)
    assert selected(request(service))[0]["id"] == song["id"]
    assert not asked(fake)


def test_the_seed_and_repeated_names_are_not_looked_up(
    fallback_service, monkeypatch
):
    service, _ = fallback_service
    catalog = service[1].state.services.catalog
    original = catalog.match_loved
    looked_up = []

    async def match(artist, title, first_artist=None):
        looked_up.append(title)
        return await original(artist, title, first_artist)

    monkeypatch.setattr(catalog, "match_loved", match)
    selected(request(service))
    assert looked_up == ["Track 1", "Track 2", "Track 3"]


def test_a_song_by_the_first_of_several_artists_is_found(fallback_service):
    service, fake = fallback_service
    offer(fake, [(ARTIST + " & Guest", "Track 1", ARTIST)])
    assert titles(selected(request(service))) == ["Track 1"]


def test_seed_recording_is_not_repeated_under_another_name(fallback_service):
    service, fake = fallback_service
    offer(
        fake,
        [(ARTIST, "Track 1"), (ARTIST, "Track 2")],
        [SEED_RECORDING, mbid(2)],
    )
    assert titles(selected(request(service))) == ["Track 2"]


def test_radio_is_shuffled(fallback_service, monkeypatch):
    service, _ = fallback_service
    monkeypatch.setattr(fallback_module, "shuffle", list.reverse)
    assert titles(selected(request(service))) == ["Track 2", "Track 1"]


def test_shared_fallback_keeps_private_exclusions(fallback_service):
    service, fake = fallback_service
    songs = selected(request(service))
    get(service, "unstar", id=songs[0]["id"])
    get(service, "scrobble", id=songs[1]["id"], submission="false")
    assert body(request(service))["status"] == "failed"
    assert selected(request(service, apiKey=service[3]["alice"])) == songs
    assert len(asked(fake, "lookup")) == 1


@pytest.mark.parametrize("state", ["pending", "failed", "blocked", "relink"])
def test_failed_fallback_keeps_the_same_seed_radio(fallback_service, state):
    service, fake = fallback_service
    songs = selected(request(service))
    app = service[1]
    app.state.services.radio.cache.clear()
    fake.default("lookup", ListenError(state))
    assert selected(request(service)) == songs
    other = app.state.services.catalog.song(track(9))
    assert selected(get(service, "getSimilarSongs", id=other["id"])) == []


@pytest.mark.parametrize(
    "failure",
    [
        "lookup 503",
        "radio 503",
        "names 503",
        "unknown seed",
        "unknown artist",
        "empty radio",
        "revoked link",
        "slow lookup",
    ],
)
def test_radio_is_empty_rather_than_an_error(
    fallback_service, monkeypatch, caplog, failure
):
    service, fake = fallback_service
    unavailable = ListenError("pending", 503)
    if failure == "lookup 503":
        fake.default("lookup", unavailable)
    elif failure == "radio 503":
        fake.default("radio_artist", unavailable)
    elif failure == "names 503":
        fake.default("recordings_metadata", unavailable)
    elif failure == "unknown seed":
        fake.default("lookup", None)
    elif failure == "unknown artist":
        fake.default("lookup", found(artists=()))
    elif failure == "empty radio":
        fake.default("radio_artist", [])
    elif failure == "revoked link":
        unlink(service, "admin")
    else:

        async def slow(*args):
            await asyncio.Event().wait()

        fake.default("lookup", slow)
        monkeypatch.setattr(fallback_module, "FALLBACK_DEADLINE", 0.05)
    caplog.set_level(logging.DEBUG)
    response = request(service)
    assert body(response)["status"] == "ok"
    assert selected(response) == []
    assert not rows(service, "radio")
    assert "ListenBrainz" not in caplog.text
    assert "listenbrainz" not in caplog.text
    assert "admin-access" not in caplog.text


def test_youtube_failure_with_nothing_to_offer_is_still_an_error(
    fallback_service, monkeypatch
):
    service, fake = fallback_service
    fake.default("lookup", None)

    async def primary(source):
        raise CatalogError()

    primary_radio(monkeypatch, service, primary)
    assert body(request(service))["error"]["code"] == 0


def test_fallback_lookup_limit_and_partial_deadline(
    fallback_service, monkeypatch
):
    service, fake = fallback_service
    app = service[1]
    offer(fake, [(ARTIST, f"Track {i}") for i in range(50)])
    matches = []
    song = app.state.services.catalog.song(track(1))

    async def match(artist, title, first_artist=None):
        matches.append(title)
        if title == "Track 0":
            return song
        raise CatalogError(70, "Unavailable")

    monkeypatch.setattr(app.state.services.catalog, "match_loved", match)
    assert selected(request(service)) == [song]
    assert len(matches) == 10
    app.state.services.radio.cache.clear()
    matches.clear()

    async def slow_match(artist, title, first_artist=None):
        matches.append(title)
        if len(matches) == 1:
            return song
        await asyncio.Event().wait()

    monkeypatch.setattr(app.state.services.catalog, "match_loved", slow_match)
    assert fallback_module.FALLBACK_DEADLINE == 12
    monkeypatch.setattr(fallback_module, "FALLBACK_DEADLINE", 0.3)
    # Another user, so that no saved radio can stand in for the matches.
    alice = request(service, apiKey=service[3]["alice"])
    assert selected(alice) == [song]
    assert len(matches) == 2


def test_empty_fallback_is_cooled_down(fallback_service):
    service, fake = fallback_service
    fake.default("lookup", None)
    assert selected(request(service)) == []
    assert selected(request(service)) == []
    assert len(asked(fake, "lookup")) == 1
    cache = service[1].state.services.radio.cache
    cache[("fallback", SONG["videoId"])] = (time.monotonic() - 61, [])
    assert selected(request(service)) == []
    assert len(asked(fake, "lookup")) == 2


def test_fallback_waiters_share_work_and_survive_disconnect(
    fallback_service,
):
    service, fake = fallback_service
    app = service[1]
    seed = search(service)["song"][0]

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(*args):
            entered.set()
            await release.wait()
            return found()

        fake.default("lookup", slow)
        user = app.state.services.accounts.user("admin")
        radio = app.state.services.radio
        first = asyncio.create_task(radio.songs(user, seed["id"], 50))
        await entered.wait()
        second = asyncio.create_task(radio.songs(user, seed["id"], 50))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        release.set()
        assert titles(await second) == ["Track 1", "Track 2"]
        assert len(asked(fake, "lookup")) == 1
        assert not radio.generations

    run(service, scenario)


def test_one_users_refused_link_does_not_empty_anothers_radio(
    fallback_service,
):
    service, fake = fallback_service
    app = service[1]
    seed = search(service)["song"][0]

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def lookup(token, *args):
            if token == "admin-access":
                entered.set()
                await release.wait()
                raise ListenError("relink", 401)
            return found()

        fake.default("lookup", lookup)
        radio = app.state.services.radio
        accounts = app.state.services.accounts
        refused = asyncio.create_task(
            radio.songs(accounts.user("admin"), seed["id"], 50)
        )
        await entered.wait()
        songs = await radio.songs(accounts.user("alice"), seed["id"], 50)
        assert titles(songs) == ["Track 1", "Track 2"]
        release.set()
        assert await refused == []

    run(service, scenario)


@pytest.mark.parametrize("failure", ["no tokens", "relink", "blocked"])
def test_unusable_link_is_not_remembered_for_other_users(
    fallback_service, failure
):
    service, fake = fallback_service
    if failure == "no tokens":
        unlink(service, "admin")
    else:
        # MetaBrainz's token still looks valid; ListenBrainz refuses it.
        fake.respond("lookup", ListenError(failure, 401))
    assert selected(request(service)) == []
    alice = request(service, apiKey=service[3]["alice"])
    assert titles(selected(alice)) == ["Track 1", "Track 2"]
    assert asked(fake, "lookup")[-1][1][0] == "alice-access"


def through_client(service, handler, scenario):
    """Runs scenario with the fallback on the real ListenBrainz client."""

    async def run_scenario():
        radio = service[1].state.services.radio
        fake = radio.similar.listens
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            background = ListenBrainz(client, Limiter(interval=0.1))
            radio.similar.listens = background.at("interactive")
            try:
                await scenario(radio, background)
            finally:
                radio.similar.listens = fake

    run(service, run_scenario)


def answer(upstream):
    """ListenBrainz's answers as it sends them."""
    path = upstream.url.path
    token = upstream.headers.get("authorization")
    if path == "/1/metadata/lookup/":
        assert token == "Bearer admin-access"
        return httpx.Response(
            200,
            json={
                "recording_mbid": SEED_RECORDING,
                "artist_mbids": [SEED_ARTIST],
                "recording_name": SONG["title"],
                "artist_credit_name": ARTIST,
            },
        )
    if path == f"/1/lb-radio/artist/{SEED_ARTIST}":
        assert token == "Bearer admin-access"
        assert dict(upstream.url.params) == {
            "mode": "easy",
            "max_similar_artists": "5",
            "max_recordings_per_artist": "4",
            "pop_begin": "50",
            "pop_end": "100",
        }
        recording = {
            "recording_mbid": mbid(1),
            "similar_artist_mbid": SEED_ARTIST,
            "similar_artist_name": ARTIST,
            "total_listen_count": 7,
        }
        return httpx.Response(200, json={SEED_ARTIST: [recording]})
    if path == "/1/metadata/recording/":
        assert token is None
        return httpx.Response(
            200,
            json={
                mbid(1): {
                    "recording": {"name": "Track 1"},
                    "artist": {"name": ARTIST, "artists": []},
                }
            },
        )
    assert path == "/1/user/alice-lb/playlists/createdfor"
    return httpx.Response(200, json={"playlists": []})


def test_fallback_requests_go_before_queued_background_work(
    fallback_service,
):
    service, _ = fallback_service
    seed = search(service)["song"][0]
    paths = []

    def handler(upstream):
        paths.append(upstream.url.path)
        return answer(upstream)

    async def scenario(radio, background):
        background.limiter.pause(0.2)  # Everything below queues meanwhile.
        work = [
            asyncio.create_task(background.created_for("alice-lb"))
            for _ in range(4)
        ]
        await asyncio.sleep(0)
        user = service[1].state.services.accounts.user("admin")
        songs = await radio.songs(user, seed["id"], 50)
        assert titles(songs) == ["Track 1"]
        await asyncio.gather(*work)

    through_client(service, handler, scenario)
    assert paths == [
        "/1/metadata/lookup/",
        f"/1/lb-radio/artist/{SEED_ARTIST}",
        "/1/metadata/recording/",
        *["/1/user/alice-lb/playlists/createdfor"] * 4,
    ]


def test_http_503_gives_an_empty_queue(fallback_service, caplog):
    service, _ = fallback_service
    seed = search(service)["song"][0]
    caplog.set_level(logging.DEBUG, logger="lbbridge")

    async def scenario(radio, background):
        user = service[1].state.services.accounts.user("admin")
        assert await radio.songs(user, seed["id"], 50) == []

    through_client(service, lambda _: httpx.Response(503), scenario)
    assert "ListenBrainz" not in caplog.text
    assert "api.listenbrainz.org" not in caplog.text


def test_zero_and_head_do_not_start_fallback(fallback_service):
    service, fake = fallback_service
    seed = search(service)["song"][0]
    assert selected(request(service, count=0)) == []
    response = service[0].head(
        "/rest/getSimilarSongs",
        params={
            "id": seed["id"],
            "apiKey": service[3]["admin"],
            "v": "1.16.1",
            "c": "test",
            "f": "json",
        },
    )
    assert response.status_code == 200
    assert not asked(fake)
    assert not service[1].state.services.radio.tasks

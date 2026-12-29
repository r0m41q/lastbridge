import asyncio
from xml.etree.ElementTree import fromstring

import pytest
from support.artists import TOP_LIST, age_extras, track
from support.build_catalog import make_catalog
from support.catalog import ALBUM, ARTIST, CREDITS, body, get

from lastbridge.shared.errors import CatalogError

HOUR, DAY = 3600, 86400


def top_songs(service, **params):
    return body(get(service, "getTopSongs", **params))["topSongs"]["song"]


def titles(service, **params):
    return [song["title"] for song in top_songs(service, **params)]


def let_retry(catalog):
    """End the pause that follows a failed lookup."""
    for key, (_, songs) in catalog.extras.failures.items():
        catalog.extras.failures[key] = (0, songs)


def test_full_list_is_served_in_order_without_searches(artist_pages):
    service, provider, artist = artist_pages
    songs = top_songs(service, id=artist)
    assert [s["title"] for s in songs] == [f"Song {i}" for i in range(50)]
    assert all(s["artistId"] == artist for s in songs)
    assert all(s["contentType"] for s in songs)
    assert provider.calls == [
        {"operation": "artist", "source": ARTIST},
        {"operation": "top_songs", "source": TOP_LIST},
    ]
    # Other counts, the artist's name and XML read the same stored list.
    assert top_songs(service, id=artist, count=2) == songs[:2]
    assert top_songs(service, id=artist, count=500) == songs
    assert top_songs(service, artist=CREDITS[0]["name"]) == songs
    xml = get(service, "getTopSongs", id=artist, artist="Wrong", f="xml")
    found = fromstring(xml.content).findall("{*}topSongs/{*}song")
    assert [song.attrib["id"] for song in found] == [s["id"] for s in songs]
    assert len(provider.calls) == 2
    assert not provider.other.calls
    database = service[1].state.services.database
    with database.connection() as connection:
        for table in ("favorites", "save_jobs", "scrobbles", "love_outbox"):
            rows = connection.execute(f"SELECT 1 FROM {table}").fetchall()
            assert not rows


def test_unsaved_artist_name_needs_one_artist_search(artist_pages):
    service, provider, _ = artist_pages
    with service[1].state.services.database.transaction() as connection:
        connection.execute("DELETE FROM catalog")
    assert len(top_songs(service, artist=CREDITS[0]["name"])) == 50
    assert [call["kinds"] for call in provider.other.calls] == [["artists"]]


def test_repeated_titles_keep_their_first_position(artist_pages):
    service, provider, artist = artist_pages
    provider.lists[TOP_LIST] = [
        track(1, title="Angel"),
        track(2, title="Teardrop"),
        track(3, title="Teardrop", album={"id": "MPRE_other", "name": "Hits"}),
        track(4, title="teardrop (feat. Someone)"),
        track(5, title="Teardrop (Live)"),
        track(6, title="???"),
        track(7, title="!!!"),
    ]
    songs = top_songs(service, id=artist)
    assert [s["title"] for s in songs] == [
        "Angel",
        "Teardrop",
        "Teardrop (Live)",
        "???",
        "!!!",
    ]
    assert songs[1]["album"] == "RAM"


@pytest.mark.parametrize(
    "changes",
    [
        {"isAvailable": False},
        {"videoType": "MUSIC_VIDEO_TYPE_UGC"},
        {"videoType": "MUSIC_VIDEO_TYPE_OMV"},
        {"artists": [{"name": CREDITS[0]["name"], "id": "UC_other"}]},
        {"artists": [*CREDITS, "malformed"]},
        {"artists": None},
        {"album": None},
        {"album": {"id": "not an album", "name": "Album"}},
        {"videoId": None},
        {"videoId": "short"},
        {"title": ""},
    ],
)
def test_only_playable_official_audio_by_the_artist_is_served(
    artist_pages, changes
):
    service, provider, artist = artist_pages
    # A dropped row neither takes a place nor blocks a later good one.
    rows = provider.lists[TOP_LIST]
    rows[:0] = [track(0, videoId="droppedrow0") | changes, None]
    songs = top_songs(service, id=artist)
    assert [s["title"] for s in songs] == [f"Song {i}" for i in range(50)]
    catalog = service[1].state.services.catalog
    assert catalog.read(songs[0]["id"])["source"] == "track000000"


def test_duration_text_is_used_when_seconds_are_missing(artist_pages):
    service, provider, artist = artist_pages
    provider.lists[TOP_LIST] = [
        track(1, duration_seconds=None, duration="3:04"),
        track(2, duration_seconds=None, duration="1:02:03"),
    ]
    assert [s["duration"] for s in top_songs(service, id=artist)] == [
        184,
        3723,
    ]


def test_artist_without_a_full_list_uses_the_page_preview(artist_pages):
    service, provider, artist = artist_pages
    provider.page["topSongsBrowseId"] = None
    preview = [f"Song {i}" for i in range(5)]
    assert titles(service, id=artist) == preview
    assert titles(service, id=artist) == preview
    assert provider.lookups == ["artist"]
    # The page is asked again even though its info is still reusable.
    age_extras(service[1].state.services.catalog, "tops", DAY + 1)
    provider.page["topSongsBrowseId"] = TOP_LIST
    assert len(titles(service, id=artist)) == 50
    assert provider.lookups == ["artist", "artist", "top_songs"]


@pytest.mark.parametrize("source", [5, "not a list ID", ""])
def test_invalid_list_id_counts_as_no_list(artist_pages, source):
    service, provider, artist = artist_pages
    provider.page["topSongsBrowseId"] = source
    for _ in range(2):
        assert len(titles(service, id=artist)) == 5
    assert provider.lookups == ["artist"]


@pytest.mark.parametrize("songs", [None, {}, {"results": []}, "broken"])
def test_artist_without_any_top_songs_is_an_empty_result(artist_pages, songs):
    service, provider, artist = artist_pages
    provider.page |= {"topSongsBrowseId": None, "songs": songs}
    for _ in range(2):
        assert titles(service, id=artist) == []
    assert provider.lookups == ["artist"]


def test_result_is_reused_for_a_day_and_across_restarts(artist_pages):
    service, provider, artist = artist_pages
    services = service[1].state.services
    songs = top_songs(service, id=artist)
    age_extras(services.catalog, "tops", 23 * HOUR)
    assert top_songs(service, id=artist) == songs
    restored = make_catalog(services.accounts, provider)
    again = asyncio.run(restored.top_songs(1, artist))
    assert [s["id"] for s in again] == [s["id"] for s in songs]
    assert len(provider.calls) == 2

    age_extras(services.catalog, "tops", DAY + 1)
    provider.lists[TOP_LIST].reverse()
    assert titles(service, id=artist)[0] == "Song 149"
    # Reusable info already names the list: no second artist lookup.
    assert provider.lookups == ["artist", "top_songs", "top_songs"]


def test_outage_serves_a_result_up_to_seven_days_old(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    songs = top_songs(service, id=artist)
    provider.failing = {"artist", "top_songs"}
    age_extras(catalog, "tops", 3 * DAY)
    assert top_songs(service, id=artist) == songs
    looked_up = len(provider.calls)
    # The outage is not probed again right away.
    assert top_songs(service, id=artist) == songs
    assert len(provider.calls) == looked_up

    age_extras(catalog, "tops", 7 * DAY + 1)
    for _ in range(2):
        error = body(get(service, "getTopSongs", id=artist))["error"]
        assert error["code"] == 0
        assert error["message"] == "Metadata provider unavailable"
    assert len(provider.calls) == looked_up

    provider.failing = set()
    let_retry(catalog)
    assert top_songs(service, id=artist) == songs


def test_outage_without_an_older_result_fails(artist_pages):
    service, provider, artist = artist_pages
    provider.failing = {"artist"}
    for _ in range(2):
        error = body(get(service, "getTopSongs", id=artist))["error"]
        assert error["code"] == 0
    assert provider.lookups == ["artist"]


def test_failing_list_falls_back_to_the_preview_for_a_while(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    provider.failing = {"top_songs"}
    preview = [f"Song {i}" for i in range(5)]
    for _ in range(2):
        assert titles(service, id=artist) == preview
    assert provider.lookups == ["artist", "top_songs"]
    provider.failing = set()
    let_retry(catalog)
    assert len(titles(service, id=artist)) == 50
    # An older full list is better than the preview.
    provider.failing = {"top_songs"}
    age_extras(catalog, "tops", 3 * DAY)
    provider.calls.clear()
    assert len(titles(service, id=artist)) == 50
    # The artist page still names the failed list, which is not retried.
    assert provider.lookups == ["top_songs", "artist"]


def test_failing_list_without_a_preview_is_an_error(artist_pages):
    service, provider, artist = artist_pages
    provider.failing = {"top_songs"}
    provider.page["songs"] = {"browseId": TOP_LIST}
    response = body(get(service, "getTopSongs", id=artist))
    assert response["error"]["code"] == 0


def test_replaced_list_is_found_through_the_artist_page(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    top_songs(service, id=artist)
    age_extras(catalog, "tops", DAY + 1)
    provider.lists = {"VLnew": [track(7)]}
    provider.page["topSongsBrowseId"] = "VLnew"
    assert titles(service, id=artist) == ["Song 7"]
    assert [call["source"] for call in provider.calls[2:]] == [
        TOP_LIST,
        ARTIST,
        "VLnew",
    ]


def test_slow_list_ends_at_the_time_limit(artist_pages, monkeypatch):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    stopped, fetch = [], provider.fetch

    async def hang(payload):
        if payload["operation"] == "top_songs":
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(True)
        return await fetch(payload)

    catalog.extras.provider = type(
        "Hanging", (), {"fetch": staticmethod(hang)}
    )
    monkeypatch.setattr(
        "lastbridge.features.catalog.application.artist_extras.TOPS_TIMEOUT",
        0.05,
    )
    error = body(get(service, "getTopSongs", id=artist))["error"]
    assert error["code"] == 0 and stopped == [True]


def test_simultaneous_requests_share_their_lookups(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog

    async def scenario():
        return await asyncio.gather(
            catalog.top_songs(1, artist),
            catalog.artist_info(artist),
            catalog.top_songs(2, artist),
            catalog.artist_info(artist),
        )

    first, info, second, _ = service[0].portal.call(scenario)
    assert len(first) == 50 and info[0]["biography"]
    assert [s["id"] for s in first] == [s["id"] for s in second]
    assert sorted(provider.lookups) == ["artist", "top_songs"]


def test_simultaneous_requests_share_one_failed_lookup(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    provider.failing = {"artist"}

    async def scenario(read):
        return await asyncio.gather(
            read(), read(), read(), return_exceptions=True
        )

    results = service[0].portal.call(
        scenario, lambda: catalog.top_songs(1, artist)
    )
    assert [type(r) for r in results] == [CatalogError] * 3
    assert provider.lookups == ["artist"]
    results = service[0].portal.call(
        scenario, lambda: catalog.artist_info(artist)
    )
    assert all("biography" not in info for info, _ in results)
    assert provider.lookups == ["artist", "artist"]


def test_result_from_the_future_is_not_reused(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    top_songs(service, id=artist)
    # The server's clock was moved back.
    for part in ("info", "tops"):
        age_extras(catalog, part, -DAY)
    assert len(top_songs(service, id=artist)) == 50
    assert provider.lookups == ["artist", "top_songs"] * 2


def test_stars_in_top_songs_stay_private(artist_pages):
    service, provider, artist = artist_pages
    song = top_songs(service, id=artist)[0]
    get(service, "star", id=song["id"])
    other = service[3]["alice"]
    assert top_songs(service, id=artist)[0]["starred"]
    assert "starred" not in top_songs(service, id=artist, apiKey=other)[0]
    assert len(provider.calls) == 2


def test_stored_songs_follow_their_catalog_entries(artist_pages):
    service, _, artist = artist_pages
    song = top_songs(service, id=artist)[0]
    catalog = service[1].state.services.catalog
    album = catalog.album({"browseId": ALBUM, "title": "RAM", "year": "2013"})
    catalog.song(track(0), album, 4)
    updated = top_songs(service, id=artist)[0]
    assert updated["id"] == song["id"]
    assert (updated["track"], updated["year"]) == (4, 2013)
    # An entry that is gone is left out instead of failing the request.
    with service[1].state.services.database.transaction() as connection:
        connection.execute("DELETE FROM catalog WHERE id=?", (song["id"],))
    assert titles(service, id=artist) == [f"Song {i}" for i in range(1, 50)]


@pytest.mark.parametrize(
    "params,code",
    [
        ({}, 10),
        ({"id": ""}, 10),
        ({"artist": " "}, 10),
        ({"id": "unknown"}, 70),
        ({"artist": "Name", "count": -1}, 10),
    ],
)
def test_bad_parameters(artist_pages, params, code):
    response = body(get(artist_pages[0], "getTopSongs", **params))
    assert response["error"]["code"] == code


def test_zero_count_and_head_look_nothing_up(artist_pages):
    service, provider, artist = artist_pages
    assert top_songs(service, id=artist, count=0) == []
    head = service[0].head(
        "/rest/getTopSongs",
        params={
            "apiKey": service[3]["admin"],
            "v": "1",
            "c": "test",
            "id": artist,
        },
    )
    assert head.status_code == 200
    assert provider.calls == []

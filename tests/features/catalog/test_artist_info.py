import asyncio
from xml.etree.ElementTree import fromstring

import pytest
from support.artists import age_extras
from support.build_catalog import make_catalog
from support.catalog import ALBUM, ARTIST, CREDITS, SONG, body, get

HOUR, DAY = 3600, 86400


def artist_info(service, **params):
    return body(get(service, "getArtistInfo2", **params))["artistInfo2"]


@pytest.mark.parametrize(
    "method,field",
    [("getArtistInfo", "artistInfo"), ("getArtistInfo2", "artistInfo2")],
)
def test_info_has_description_related_artists_and_artwork(
    artist_pages, method, field
):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    info = body(get(service, method, id=artist))[field]
    assert info["biography"] == "A French duo.\n\nFrom Wikipedia."
    assert [a["name"] for a in info["similarArtist"]] == ["One", "Two"]
    assert info["largeImageUrl"].endswith("=w1080-h1080-p-l90-rj")
    assert set(info) == {
        "biography",
        "similarArtist",
        "smallImageUrl",
        "mediumImageUrl",
        "largeImageUrl",
    }
    # An album's or a song's ID leads to its artist.
    album = catalog.album(
        {"browseId": ALBUM, "title": "RAM", "artists": CREDITS}
    )
    for item in (album, catalog.song(SONG)):
        assert body(get(service, method, id=item["id"]))[field] == info
    for count in (0, 1):
        some = body(get(service, method, id=artist, count=count))[field]
        assert some["similarArtist"] == info["similarArtist"][:count]
    present = body(get(service, method, id=artist, includeNotPresent="true"))
    assert present[field] == info

    xml = fromstring(get(service, method, id=artist, f="xml").content)
    element = xml.find("{*}" + field)
    assert element.find("{*}biography").text == info["biography"]
    assert element.find("{*}largeImageUrl").text == info["largeImageUrl"]
    assert [a.attrib["id"] for a in element.findall("{*}similarArtist")] == [
        a["id"] for a in info["similarArtist"]
    ]
    post = service[0].post(
        "/rest/" + method + ".view",
        data={
            "apiKey": service[3]["admin"],
            "v": "1.16.1",
            "c": "test",
            "f": "json",
            "id": artist,
        },
    )
    assert body(post)[field] == info
    assert provider.calls == [{"operation": "artist", "source": ARTIST}]


def test_similar_artists_open_with_get_artist(artist_pages):
    service, provider, artist = artist_pages
    similar = artist_info(service, id=artist)["similarArtist"][0]
    assert similar["coverArt"] == similar["id"]
    provider.page["name"] = "One"
    provider.page["albums"] = {
        "results": [{"browseId": "MPRE_one", "title": "First"}]
    }
    opened = body(get(service, "getArtist", id=similar["id"]))["artist"]
    assert (opened["id"], opened["name"]) == (similar["id"], "One")
    assert [a["name"] for a in opened["album"]] == ["First"]
    assert provider.calls[-1]["source"] == "UC_one"
    # An opened artist's albums are not repeated in later info.
    assert "album" not in artist_info(service, id=artist)["similarArtist"][0]


def test_biography_is_escaped_plain_text_of_limited_length(artist_pages):
    service, provider, artist = artist_pages
    provider.page["description"] = (
        " <script>alert('x')</script> & friends " + "a" * 9000
    )
    text = artist_info(service, id=artist)["biography"]
    assert text.startswith("&lt;script&gt;alert(")
    assert "&lt;/script&gt; &amp; friends aaa" in text
    assert "<" not in text and ">" not in text
    start = len("<script>alert('x')</script> & friends ")
    assert text.count("a" * (8000 - start)) == 1
    assert "a" * (8001 - start) not in text


@pytest.mark.parametrize("description", [None, "", "  ", 5])
def test_artist_without_a_description_has_no_biography(
    artist_pages, description
):
    service, provider, artist = artist_pages
    provider.page["description"] = description
    info = artist_info(service, id=artist)
    assert "biography" not in info
    assert len(info["similarArtist"]) == 2


def test_malformed_and_repeated_related_artists_are_left_out(artist_pages):
    service, provider, artist = artist_pages
    good = {"id": "UC_good", "name": "Good"}
    provider.page["related"] = [
        None,
        {"id": None, "name": "No ID"},
        {"id": "not an ID", "name": "Bad ID"},
        {"id": "UC_blank", "name": "  "},
        {"id": "UC_long", "name": "n" * 257},
        {"id": "UC_number", "name": 5},
        good,
        good,
    ]
    similar = artist_info(service, id=artist)["similarArtist"]
    assert [a["name"] for a in similar] == ["Good"]


def test_info_is_reused_for_seven_days_and_across_restarts(artist_pages):
    service, provider, artist = artist_pages
    services = service[1].state.services
    info = artist_info(service, id=artist)
    age_extras(services.catalog, "info", HOUR)
    for key in ("admin", "alice", "admin"):
        assert artist_info(service, id=artist, apiKey=service[3][key]) == info
    age_extras(services.catalog, "info", 7 * DAY - HOUR)
    restored = make_catalog(services.accounts, provider)
    again, similar = asyncio.run(restored.artist_info(artist))
    assert again["biography"] == info["biography"]
    assert similar == [a["id"] for a in info["similarArtist"]]
    assert len(provider.calls) == 1

    age_extras(services.catalog, "info", 7 * DAY + 1)
    provider.page["description"] = "Newer."
    for _ in range(2):
        assert artist_info(service, id=artist)["biography"] == "Newer."
    assert len(provider.calls) == 2


def test_get_artist_refreshes_info_and_the_top_songs_list(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    artist_info(service, id=artist)
    age_extras(catalog, "info", 8 * DAY)
    provider.page["description"] = "From the artist page."
    get(service, "getArtist", id=artist)
    info = artist_info(service, id=artist)
    assert info["biography"] == "From the artist page."
    assert len(info["similarArtist"]) == 2
    songs = body(get(service, "getTopSongs", id=artist))["topSongs"]["song"]
    assert len(songs) == 50
    assert provider.lookups == ["artist", "artist", "top_songs"]
    assert [c.get("releases") for c in provider.calls] == [None, True, None]


def test_outage_keeps_the_last_info_and_is_not_probed_at_once(artist_pages):
    service, provider, artist = artist_pages
    catalog = service[1].state.services.catalog
    info = artist_info(service, id=artist)
    age_extras(catalog, "info", 30 * DAY)
    provider.failing = {"artist"}
    for _ in range(3):
        assert artist_info(service, id=artist) == info
    assert len(provider.calls) == 2
    provider.failing = set()
    provider.page["description"] = "Back."
    catalog.extras.failures.clear()
    assert artist_info(service, id=artist)["biography"] == "Back."


def test_outage_without_known_info_returns_artwork_only(artist_pages):
    service, provider, artist = artist_pages
    provider.failing = {"artist"}
    for _ in range(2):
        info = artist_info(service, id=artist)
        assert info.pop("similarArtist") == []
        assert set(info) == {
            "smallImageUrl",
            "mediumImageUrl",
            "largeImageUrl",
        }
    assert len(provider.calls) == 1


def test_slow_lookup_ends_at_the_time_limit(artist_pages, monkeypatch):
    service, _, artist = artist_pages
    stopped = []

    class Hanging:
        async def fetch(self, payload):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(True)

    service[1].state.services.catalog.extras.provider = Hanging()
    monkeypatch.setattr(
        "lastbridge.features.catalog.application.artist_extras.INFO_TIMEOUT",
        0.05,
    )
    assert "biography" not in artist_info(service, id=artist)
    assert stopped == [True]


def test_head_looks_nothing_up(artist_pages):
    service, provider, artist = artist_pages
    head = service[0].head(
        "/rest/getArtistInfo2",
        params={
            "apiKey": service[3]["admin"],
            "v": "1",
            "c": "test",
            "id": artist,
        },
    )
    assert head.status_code == 200
    assert provider.calls == []


def test_stars_on_similar_artists_stay_private(artist_pages):
    service, _, artist = artist_pages
    similar = artist_info(service, id=artist)["similarArtist"][0]
    get(service, "star", artistId=similar["id"])
    other = artist_info(service, id=artist, apiKey=service[3]["alice"])
    own = artist_info(service, id=artist)
    assert "starred" in own["similarArtist"][0]
    assert "starred" not in other["similarArtist"][0]


@pytest.mark.parametrize(
    "params,code",
    [
        ({"id": ""}, 10),
        ({"id": "unknown"}, 70),
        ({"count": "bad"}, 10),
        ({"count": "-1"}, 10),
        ({"includeNotPresent": "yes"}, 10),
    ],
)
def test_bad_parameters(artist_pages, params, code):
    service, provider, artist = artist_pages
    response = body(get(service, "getArtistInfo2", **{"id": artist, **params}))
    assert response["error"]["code"] == code
    assert not provider.calls

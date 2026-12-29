import copy

import pytest
from support.catalog import ALBUM, CREDITS, SONG

from lastbridge.shared.errors import CatalogError, ProviderError

ARTIST_NAME = CREDITS[0]["name"]


def album(**changes):
    return {
        "browseId": ALBUM,
        "title": "RAM",
        "artists": CREDITS,
        "type": "Album",
    } | changes


class AlbumSearch:
    """Album searches find `rows`; other operations go to the shared fake."""

    def __init__(self, other):
        self.other = other
        self.calls = []
        self.rows = [album()]

    async def fetch(self, payload):
        self.calls.append(payload)
        if payload["operation"] == "search":
            return {"albums": copy.deepcopy(self.rows), "exhausted": []}
        return await self.other.fetch(payload)


@pytest.fixture
def albums(catalog_service):
    """A function matching one album, and the provider behind it."""
    client, app, _, _ = catalog_service
    catalog = app.state.services.catalog
    provider = catalog.provider = AlbumSearch(catalog.provider)

    def match(artist=ARTIST_NAME, title="RAM"):
        return client.portal.call(catalog.match_album, artist, title)

    return match, provider, catalog


def test_exact_album_gives_its_playable_tracks_in_order(albums):
    match, provider, catalog = albums
    provider.rows = [
        album(browseId="MPRE_other_title", title="Discovery"),
        album(browseId="MPRE_deluxe", title="RAM (Deluxe)"),
        album(browseId="MPRE_cover", artists=[{"name": "Someone Else"}]),
        album(),
        # The same album listed twice is still one album.
        album(),
    ]
    songs = match()
    # The third track of the album is unavailable.
    assert [s["title"] for s in songs] == [SONG["title"], "Other"]
    assert [s["track"] for s in songs] == [1, 2]
    assert {s["album"] for s in songs} == {"RAM"}
    assert all(catalog.read(s["id"], "song") for s in songs)
    assert provider.calls == [
        {
            "operation": "search",
            "query": f"{ARTIST_NAME} RAM",
            "kinds": ["albums"],
        },
        {"operation": "album", "source": ALBUM},
    ]
    # An album that is already stored needs no second album lookup.
    assert match() == songs
    assert [c["operation"] for c in provider.calls[2:]] == ["search"]


@pytest.mark.parametrize(
    "listed,artist,title",
    [
        ({}, "daft punk  &  FRIENDS", "ram"),
        ({"title": "RAM (feat. Someone)"}, ARTIST_NAME, "RAM"),
        ({}, ARTIST_NAME, "RAM [ft. Someone]"),
        # One credited artist, or everyone credited.
        ({"artists": [{"name": "One"}, {"name": "Two"}]}, "Two", "RAM"),
        ({"artists": [{"name": "One"}, {"name": "Two"}]}, "One & Two", "RAM"),
        # Names without letters or digits are compared as written.
        ({"title": "+", "artists": [{"name": "†††"}]}, "†††", "+"),
    ],
)
def test_names_match_without_case_punctuation_or_guest_credits(
    albums, listed, artist, title
):
    match, provider, _ = albums
    provider.rows = [album(**listed)]
    assert len(match(artist, title)) == 2


@pytest.mark.parametrize(
    "listed",
    [
        {"title": "RAM (Live)"},
        {"title": "RAM Remixes"},
        {"title": "R.A.M."},
        {"artists": [{"name": "Daft Punk"}]},
        {"artists": [{"name": "Daft Punk"}, {"name": "enemies"}]},
        {"artists": []},
        {"artists": None},
        {"artists": [None, {"name": None}]},
        {"title": None},
        {"browseId": None},
        {"browseId": "UC_not_an_album"},
        {"browseId": "MPRE not/an id"},
    ],
)
def test_other_or_malformed_albums_do_not_match(albums, listed):
    match, provider, _ = albums
    provider.rows = [album(**listed), None, "row"]
    with pytest.raises(ProviderError, match="^no_match$"):
        match()
    assert [c["operation"] for c in provider.calls] == ["search"]


def test_nothing_found_does_not_match(albums):
    match, provider, _ = albums
    provider.rows = []
    with pytest.raises(ProviderError, match="^no_match$"):
        match()


@pytest.mark.parametrize("listed,wanted", [("+", "-"), ("†††", "!!!")])
def test_symbol_names_do_not_match_each_other(albums, listed, wanted):
    match, provider, _ = albums
    provider.rows = [album(title=listed)]
    with pytest.raises(ProviderError, match="^no_match$"):
        match(ARTIST_NAME, wanted)
    provider.rows = [album(artists=[{"name": listed}])]
    with pytest.raises(ProviderError, match="^no_match$"):
        match(wanted, "RAM")


def test_two_equal_albums_are_ambiguous(albums):
    match, provider, _ = albums
    # An explicit and a clean edition, or an album and its title single.
    provider.rows = [album(), album(browseId="MPRE_second", type="Single")]
    with pytest.raises(ProviderError, match="^ambiguous_match$"):
        match()
    assert [c["operation"] for c in provider.calls] == ["search"]


def test_provider_outage_is_not_a_missing_album(albums):
    match, provider, _ = albums
    provider.other.fail = True
    with pytest.raises(CatalogError) as failure:
        match()
    assert failure.value.code == 0
    # The failed album lookup is not stored as an album without songs.
    provider.other.fail = False
    assert len(match()) == 2

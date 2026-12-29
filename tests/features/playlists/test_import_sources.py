"""Only YouTube playlists can be imported."""

import pytest
from support.imports import URL, browser, user
from support.library import run

from lastbridge.features.playlists.domain.imports import playlist_source
from lastbridge.shared.errors import CatalogError

RETIRED = "Last.fm playlists can no longer be imported"
LASTFM_URL = "https://www.last.fm/user/someone/playlists/12345"


@pytest.mark.parametrize(
    "value",
    [
        LASTFM_URL,
        LASTFM_URL + "?utm_source=test#tracks",
        "http://www.last.fm/user/someone/playlists/12345",
        "https://last.fm/de/user/another/playlists/12345/",
        "12354876",
        " 0012354876 ",
        "1" * 40,
    ],
)
def test_last_fm_sources_are_refused(value):
    with pytest.raises(CatalogError, match=RETIRED) as failure:
        playlist_source(value)
    assert failure.value.code == 10


@pytest.mark.parametrize(
    "value,source",
    [
        (URL, "PL_test_playlist123"),
        ("PL_test_playlist123", "PL_test_playlist123"),
        ("  OLAK5uy_abcdefgh1234  ", "OLAK5uy_abcdefgh1234"),
        ("RDCLAK5uy_abcdefgh1234", "RDCLAK5uy_abcdefgh1234"),
    ],
)
def test_youtube_urls_and_ids_are_accepted(value, source):
    assert playlist_source(value) == source


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-1",
        "١٤٦٢٨٠٧٦",
        "PLshort",
        "PL_test_playlist123/../secret",
        "https://www.last.fm.evil/user/someone/playlists/12345",
        "https://evil.test/user/someone/playlists/12345",
        "https://[broken",
        None,
    ],
)
def test_other_input_is_not_a_source(value):
    with pytest.raises(CatalogError, match="Enter a YouTube playlist"):
        playlist_source(value)


@pytest.mark.parametrize("value", [LASTFM_URL, "12354876"])
def test_refused_source_creates_no_import(imported_service, value):
    service, imports, _, calls = imported_service
    client = service[0]
    token = browser(service)
    response = client.post(
        "/playlist-imports/preview", data={"csrf": token, "url": value}
    )
    assert response.status_code == 400
    assert response.json() == {"detail": RETIRED}
    assert imports.queue(user(service)) == []
    assert not calls


@pytest.mark.parametrize("value", [URL, "PL_test_playlist123"])
def test_form_queues_a_youtube_playlist(imported_service, value):
    service, imports, _, _ = imported_service
    client = service[0]
    token = browser(service)
    page = client.get("/playlists").text
    assert "Playlist URL or ID" in page
    assert "Last.fm" not in page
    response = client.post(
        "/playlist-imports/preview", data={"csrf": token, "url": value}
    )
    assert response.status_code == 200
    item_id = response.url.path.rsplit("/", 1)[1]
    assert imports.get(user(service), item_id)["state"] == "queued"
    assert run(service, imports.refresh_one)
    report = client.get(response.url).text
    assert "list=PL_test_playlist123" in report
    imports.confirm(user(service), item_id)
    assert [row["id"] for row in imports.rows(user(service))] == [item_id]

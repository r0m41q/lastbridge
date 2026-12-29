"""The Last.fm taste reads radio still uses; they go with the client."""

import asyncio

import httpx
import pytest

from lastbridge.providers.lastfm.client import Lastfm
from lastbridge.shared.lastfm import LastfmRequestError


@pytest.mark.parametrize(
    ("method", "root", "credit"),
    [
        ("user.getTopTracks", "toptracks", {"name": "OTOY"}),
        ("user.getRecentTracks", "recenttracks", {"#text": "OTOY"}),
        ("track.getSimilar", "similartracks", {"name": "OTOY"}),
        ("chart.getTopTracks", "tracks", {"name": "OTOY"}),
        ("artist.getTopTracks", "toptracks", {"name": "OTOY"}),
    ],
)
def test_taste_adapter_json_shapes_and_no_session(method, root, credit):
    async def scenario():
        def handler(request):
            assert (
                "sk" not in request.url.params
                and "api_sig" not in request.url.params
            )
            assert request.url.params["limit"] == "50"
            assert request.url.params["method"] == method
            return httpx.Response(
                200,
                json={root: {"track": {"artist": credit, "name": "Судоми"}}},
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            assert await Lastfm("key", "secret").taste_rows(
                client, method, user="test"
            ) == [("OTOY", "Судоми")]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "result",
    [
        [],
        {"track": "bad"},
        {"track": [{"name": "x", "artist": None}]},
        {"track": [{}]},
        {"track": [{}] * 52},
    ],
)
def test_malformed_taste_data_is_safe_failure(result):
    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"toptracks": result})
            )
        ) as client:
            with pytest.raises(
                LastfmRequestError, match="Invalid Last.fm taste"
            ):
                await Lastfm("key", "secret").taste_rows(
                    client, "user.getTopTracks", user="test"
                )

    asyncio.run(scenario())


def test_recent_now_playing_is_excluded_and_top_artist_parsed():
    async def scenario():
        def handler(request):
            if request.url.params["method"] == "user.getTopArtists":
                return httpx.Response(
                    200, json={"topartists": {"artist": [{"name": "OTOY"}]}}
                )
            return httpx.Response(
                200,
                json={
                    "recenttracks": {
                        "track": [
                            {
                                "name": "Playing",
                                "artist": {"#text": "Artist"},
                                "@attr": {"nowplaying": "true"},
                            },
                            {"name": "Судоми", "artist": {"#text": "OTOY"}},
                        ]
                    }
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            lastfm = Lastfm("key", "secret")
            assert await lastfm.taste_rows(
                client, "user.getRecentTracks", user="test"
            ) == [("OTOY", "Судоми")]
            assert await lastfm.taste_rows(
                client, "user.getTopArtists", user="test"
            ) == [("OTOY", "OTOY")]

    asyncio.run(scenario())


def test_related_artist_adapter_uses_public_api():
    async def scenario():
        def handler(request):
            assert request.url.params["method"] == "artist.getSimilar"
            assert request.url.params["artist"] == "Seed Artist"
            assert "sk" not in request.url.params
            return httpx.Response(
                200,
                json={"similarartists": {"artist": [{"name": "Related"}]}},
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            assert await Lastfm("key", "secret").taste_rows(
                client, "artist.getSimilar", artist="Seed Artist"
            ) == [("Related", "Related")]

    asyncio.run(scenario())

import asyncio
import json
import logging

import httpx
import pytest

from lbbridge.providers.agent import USER_AGENT
from lbbridge.providers.listenbrainz import client as module
from lbbridge.providers.listenbrainz.client import ListenBrainz
from lbbridge.providers.listenbrainz.limiter import Limiter
from lbbridge.shared.listening import ListenError

TOKEN = "meba_test-access-token"
MBID = "e97f805a-ab48-4c52-855e-07049142113d"
MSID = "d23f4719-9212-49f0-ad08-ddbfbfc50d6f"
ARTIST = "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11"
OTHER = "5adcb9d9-5ea2-428d-af46-ef626966e106"
PLAYLIST = "4b3a3d6e-7c3f-4f53-9e4c-3d1f5b2a8c90"
LISTEN = {
    "listened_at": 1766700000,
    "artist": "Portishead",
    "title": "Roads",
    "album": "Dummy",
    "duration_ms": 305000,
}


def run(handler, method, *args, limiter=None, **kwargs):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(record)
        ) as client:
            api = ListenBrainz(client, limiter or Limiter(interval=0))
            return await getattr(api, method)(*args, **kwargs)

    return asyncio.run(scenario()), seen


def answer(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


def failure(handler, method, *args, **kwargs):
    with pytest.raises(ListenError) as error:
        run(handler, method, *args, **kwargs)
    return error.value


def test_submit_listen_sends_one_single_listen():
    result, (request,) = run(
        answer({"status": "ok"}), "submit_listen", TOKEN, LISTEN
    )
    assert result is None
    assert request.method == "POST"
    assert str(request.url) == "https://api.listenbrainz.org/1/submit-listens"
    assert request.headers["authorization"] == "Bearer " + TOKEN
    assert json.loads(request.content) == {
        "listen_type": "single",
        "payload": [
            {
                "listened_at": 1766700000,
                "track_metadata": {
                    "artist_name": "Portishead",
                    "track_name": "Roads",
                    "release_name": "Dummy",
                    "additional_info": {
                        "submission_client": "lbbridge",
                        "submission_client_version": "0.1.0",
                        "duration_ms": 305000,
                    },
                },
            }
        ],
    }


def test_submit_listen_leaves_out_unknown_album_and_duration():
    listen = LISTEN | {"album": None, "duration_ms": 0}
    _, (request,) = run(answer({"status": "ok"}), "submit_listen", "t", listen)
    metadata = json.loads(request.content)["payload"][0]["track_metadata"]
    assert "release_name" not in metadata
    assert "duration_ms" not in metadata["additional_info"]


def test_submit_listen_without_ok_status_is_uncertain():
    error = failure(answer({"status": "maybe"}), "submit_listen", "t", LISTEN)
    assert error.state == "uncertain"


def test_lookup_returns_the_identified_recording():
    payload = {
        "recording_mbid": MBID,
        "release_mbid": OTHER,
        "artist_mbids": [ARTIST],
        "recording_name": "Roads",
        "release_name": "Dummy",
        "artist_credit_name": "Portishead",
    }
    result, (request,) = run(
        answer(payload), "lookup", TOKEN, "Portishead", "Roads", "Dummy"
    )
    assert result == {
        "recording_mbid": MBID,
        "artist_mbids": [ARTIST],
        "title": "Roads",
        "artist": "Portishead",
        "album": "Dummy",
    }
    assert request.method == "GET"
    assert request.url.path == "/1/metadata/lookup/"
    assert dict(request.url.params) == {
        "artist_name": "Portishead",
        "recording_name": "Roads",
        "release_name": "Dummy",
    }
    assert request.headers["authorization"] == "Bearer " + TOKEN


def test_lookup_without_a_match_returns_none():
    result, _ = run(answer({}), "lookup", TOKEN, "Nobody", "Nothing")
    assert result is None


def test_lookup_respects_the_query_length_limit():
    long_album = "x" * 240
    _, (request,) = run(
        answer({}), "lookup", TOKEN, "Portishead", "Roads", long_album
    )
    assert "release_name" not in request.url.params
    result, seen = run(answer({}), "lookup", TOKEN, "a" * 200, "b" * 51)
    assert result is None and not seen


@pytest.mark.parametrize(
    "kwargs,body",
    [
        ({"recording_mbid": MBID}, {"recording_mbid": MBID, "score": 1}),
        ({"recording_msid": MSID}, {"recording_msid": MSID, "score": 1}),
    ],
)
def test_set_feedback_by_recording_or_listen_id(kwargs, body):
    _, (request,) = run(
        answer({"status": "ok"}), "set_feedback", TOKEN, 1, **kwargs
    )
    assert request.method == "POST"
    assert request.url.path == "/1/feedback/recording-feedback"
    assert json.loads(request.content) == body
    assert request.headers["authorization"] == "Bearer " + TOKEN


def test_set_feedback_clears_with_score_zero():
    _, (request,) = run(
        answer({"status": "ok"}),
        "set_feedback",
        TOKEN,
        0,
        recording_msid=MSID,
    )
    assert json.loads(request.content)["score"] == 0


@pytest.mark.parametrize(
    "score,kwargs",
    [
        (-1, {"recording_mbid": MBID}),
        (1, {}),
        (1, {"recording_mbid": MBID, "recording_msid": MSID}),
        (1, {"recording_mbid": "not-a-uuid"}),
    ],
)
def test_set_feedback_rejects_invalid_arguments(score, kwargs):
    with pytest.raises(ValueError):
        run(answer({"status": "ok"}), "set_feedback", TOKEN, score, **kwargs)


def test_loves_reads_one_page_and_counts_pages():
    payload = {
        "feedback": [
            {
                "created": 1766000000,
                "recording_mbid": MBID,
                "recording_msid": MSID,
                "score": 1,
                "user_id": "someone",
                "track_metadata": {
                    "artist_name": "Portishead",
                    "track_name": "Roads",
                    "release_name": "Dummy",
                    "mbid_mapping": {
                        "recording_mbid": MBID,
                        "artists": [
                            {
                                "artist_credit_name": "Portishead",
                                "artist_mbid": ARTIST,
                                "join_phrase": " feat. ",
                            },
                            {"artist_credit_name": "Guest"},
                        ],
                    },
                },
            },
            {
                "recording_mbid": None,
                "recording_msid": MSID,
                "score": 1,
                "track_metadata": {
                    "artist_name": "Local Band",
                    "track_name": "Demo",
                    "additional_info": {"recording_msid": MSID},
                },
            },
            {"recording_mbid": OTHER, "score": 1, "track_metadata": None},
        ],
        "count": 3,
        "total_count": 120,
        "offset": 100,
    }
    (rows, pages), (request,) = run(answer(payload), "loves", "some one", 2)
    assert pages == 2
    assert rows == [
        {
            "artist": "Portishead",
            "title": "Roads",
            "album": "Dummy",
            "recording_mbid": MBID,
            "recording_msid": MSID,
            "first_artist": "Portishead",
        },
        {
            "artist": "Local Band",
            "title": "Demo",
            "album": None,
            "recording_mbid": None,
            "recording_msid": MSID,
            "first_artist": None,
        },
    ]
    assert request.url.raw_path.startswith(
        b"/1/feedback/user/some%20one/get-feedback?"
    )
    assert dict(request.url.params) == {
        "score": "1",
        "metadata": "true",
        "count": "100",
        "offset": "100",
    }
    assert "authorization" not in request.headers


def test_loves_with_an_unexpected_offset_are_retried():
    payload = {"feedback": [], "count": 0, "total_count": 0, "offset": 0}
    assert failure(answer(payload), "loves", "someone", 2).state == "pending"


def test_listens_reads_ids_and_identification():
    payload = {
        "payload": {
            "count": 2,
            "listens": [
                {
                    "listened_at": 1766700000,
                    "recording_msid": MSID,
                    "track_metadata": {
                        "artist_name": "Portishead",
                        "track_name": "Roads",
                        "mbid_mapping": {"recording_mbid": MBID},
                    },
                },
                {
                    "listened_at": 1766690000,
                    "track_metadata": {
                        "artist_name": "Local Band",
                        "track_name": "Demo",
                        "additional_info": {"recording_msid": OTHER},
                    },
                },
            ],
            "user_id": "someone",
        }
    }
    rows, (request,) = run(answer(payload), "listens", "someone", 1766700001)
    assert rows == [
        {
            "listened_at": 1766700000,
            "recording_msid": MSID,
            "recording_mbid": MBID,
            "artist": "Portishead",
            "title": "Roads",
        },
        {
            "listened_at": 1766690000,
            "recording_msid": OTHER,
            "recording_mbid": None,
            "artist": "Local Band",
            "title": "Demo",
        },
    ]
    assert request.url.path == "/1/user/someone/listens"
    assert dict(request.url.params) == {"max_ts": "1766700001", "count": "5"}
    assert "authorization" not in request.headers


def test_listens_at_or_after_max_ts_are_malformed():
    payload = {
        "payload": {
            "listens": [
                {
                    "listened_at": 1766700001,
                    "track_metadata": {"artist_name": "A", "track_name": "B"},
                }
            ]
        }
    }
    error = failure(answer(payload), "listens", "someone", 1766700001)
    assert error.state == "pending"


def test_created_for_reads_playlist_kinds():
    extension = {
        "https://musicbrainz.org/doc/jspf#playlist": {
            "public": True,
            "created_for": "someone",
            "additional_metadata": {
                "algorithm_metadata": {"source_patch": "weekly-jams"}
            },
        }
    }
    payload = {
        "playlists": [
            {
                "playlist": {
                    "creator": "listenbrainz",
                    "title": "Weekly Jams for someone",
                    "identifier": "https://listenbrainz.org/playlist/"
                    + PLAYLIST,
                    "date": "2026-12-21T00:00:00+00:00",
                    "extension": extension,
                    "track": [],
                }
            },
            {
                "playlist": {
                    "title": "Old",
                    "identifier": "https://listenbrainz.org/playlist/" + MBID,
                }
            },
        ],
        "playlist_count": 2,
        "offset": 0,
        "count": 100,
    }
    rows, (request,) = run(answer(payload), "created_for", "someone")
    assert rows == [
        {
            "mbid": PLAYLIST,
            "source_patch": "weekly-jams",
            "created": 1797811200,
            "title": "Weekly Jams for someone",
        },
        {"mbid": MBID, "source_patch": None, "created": None, "title": "Old"},
    ]
    assert request.url.path == "/1/user/someone/playlists/createdfor"
    assert dict(request.url.params) == {"count": "100"}


def test_playlist_reads_tracks_in_order():
    payload = {
        "playlist": {
            "identifier": "https://listenbrainz.org/playlist/" + PLAYLIST,
            "track": [
                {
                    "identifier": [
                        "https://musicbrainz.org/recording/" + MBID
                    ],
                    "title": "Roads",
                    "creator": "Portishead",
                    "album": "Dummy",
                    "extension": {
                        "https://musicbrainz.org/doc/jspf#track": {
                            "additional_metadata": {
                                "artists": [
                                    {"artist_credit_name": "Portishead"}
                                ]
                            }
                        }
                    },
                },
                {
                    "identifier": "https://musicbrainz.org/recording/" + OTHER,
                    "title": "Glory Box",
                    "creator": "Portishead",
                },
                {
                    "identifier": ["https://musicbrainz.org/recording/x"],
                    "title": "Broken",
                    "creator": "Nobody",
                },
            ],
        }
    }
    rows, (request,) = run(answer(payload), "playlist", PLAYLIST)
    assert rows == [
        {
            "recording_mbid": MBID,
            "title": "Roads",
            "artist": "Portishead",
            "album": "Dummy",
            "first_artist": "Portishead",
        },
        {
            "recording_mbid": OTHER,
            "title": "Glory Box",
            "artist": "Portishead",
            "album": None,
            "first_artist": None,
        },
    ]
    assert request.url.path == "/1/playlist/" + PLAYLIST


def test_recommendations_read_scores_and_no_content_is_empty():
    payload = {
        "payload": {
            "mbids": [
                {"recording_mbid": MBID, "score": 9.3},
                {"recording_mbid": OTHER, "score": 7},
            ],
            "count": 2,
            "total_mbid_count": 30,
        }
    }
    rows, (request,) = run(answer(payload), "recommendations", "someone")
    assert rows == [
        {"recording_mbid": MBID, "score": 9.3},
        {"recording_mbid": OTHER, "score": 7},
    ]
    assert request.url.path == "/1/cf/recommendation/user/someone/recording"
    assert dict(request.url.params) == {"count": "200"}
    empty, _ = run(
        lambda request: httpx.Response(204), "recommendations", "someone"
    )
    assert empty == []


def test_recordings_metadata_names_known_recordings():
    payload = {
        MBID: {
            "recording": {"name": "Roads", "length": 305000},
            "artist": {
                "name": "Portishead",
                "artists": [{"artist_mbid": ARTIST, "name": "Portishead"}],
            },
            "release": {"name": "Dummy", "mbid": OTHER},
        },
        OTHER: {"recording": {}, "artist": {}},
    }
    rows, (request,) = run(
        answer(payload), "recordings_metadata", [MBID, OTHER, MBID]
    )
    assert rows == {
        MBID: {
            "title": "Roads",
            "artist": "Portishead",
            "album": "Dummy",
            "artist_mbids": [ARTIST],
            "first_artist": "Portishead",
        }
    }
    assert request.method == "POST"
    assert request.url.path == "/1/metadata/recording/"
    assert json.loads(request.content) == {
        "recording_mbids": [MBID, OTHER],
        "inc": "artist release",
    }
    assert "authorization" not in request.headers
    nothing, seen = run(answer({}), "recordings_metadata", [])
    assert nothing == {} and not seen


def test_top_artists_and_recordings():
    artists = {
        "payload": {
            "artists": [
                {
                    "artist_mbid": ARTIST,
                    "artist_name": "Portishead",
                    "listen_count": 385,
                },
                {"artist_name": "Unknown Artist", "listen_count": 12},
            ],
            "count": 2,
        }
    }
    rows, (request,) = run(answer(artists), "top_artists", "someone")
    assert rows == [
        {"artist": "Portishead", "artist_mbid": ARTIST, "listen_count": 385},
        {"artist": "Unknown Artist", "artist_mbid": None, "listen_count": 12},
    ]
    assert request.url.path == "/1/stats/user/someone/artists"
    assert dict(request.url.params) == {"range": "half_yearly", "count": "3"}
    recordings = {
        "payload": {
            "recordings": [
                {
                    "artist_mbids": [],
                    "artists": [{"artist_credit_name": "Portishead"}],
                    "artist_name": "Portishead",
                    "listen_count": 25,
                    "recording_mbid": MBID,
                    "release_mbid": "",
                    "release_name": "Dummy",
                    "track_name": "Roads",
                }
            ]
        }
    }
    rows, (request,) = run(answer(recordings), "top_recordings", "someone")
    assert rows == [
        {
            "artist": "Portishead",
            "title": "Roads",
            "album": "Dummy",
            "recording_mbid": MBID,
            "first_artist": "Portishead",
        }
    ]
    assert dict(request.url.params) == {"range": "all_time", "count": "1000"}
    empty, _ = run(
        lambda request: httpx.Response(204), "top_artists", "someone"
    )
    assert empty == []


def test_similar_users_most_similar_first():
    payload = {
        "payload": [
            {"user_name": "far", "similarity": 0.1},
            {"user_name": "near", "similarity": 0.9},
        ]
    }
    rows, (request,) = run(answer(payload), "similar_users", "someone")
    assert [row["user_name"] for row in rows] == ["near", "far"]
    assert request.url.path == "/1/user/someone/similar-users"


def test_fresh_releases_past_only():
    payload = {
        "payload": {
            "releases": [
                {
                    "artist_credit_name": "Portishead",
                    "artist_mbids": [ARTIST],
                    "release_date": "2026-12-21",
                    "release_group_mbid": OTHER,
                    "release_mbid": MBID,
                    "release_name": "Third Again",
                }
            ],
            "user_id": "someone",
        }
    }
    rows, (request,) = run(answer(payload), "fresh_releases", "someone")
    assert rows == [
        {
            "artist": "Portishead",
            "title": "Third Again",
            "release_date": "2026-12-21",
            "release_mbid": MBID,
            "artist_mbids": [ARTIST],
        }
    ]
    assert request.url.path == "/1/user/someone/fresh_releases"
    assert dict(request.url.params) == {
        "days": "14",
        "future": "false",
        "sort": "release_date",
    }


def test_radio_artist_flattens_similar_artists():
    payload = {
        ARTIST: [
            {
                "recording_mbid": MBID,
                "similar_artist_mbid": ARTIST,
                "similar_artist_name": "Portishead",
                "total_listen_count": 232361,
            }
        ],
        OTHER: [
            {
                "recording_mbid": PLAYLIST,
                "similar_artist_mbid": OTHER,
                "similar_artist_name": "Beth Gibbons",
                "total_listen_count": 1200,
            }
        ],
    }
    rows, (request,) = run(
        answer(payload), "radio_artist", TOKEN, ARTIST, "easy", 5, 4, 50, 100
    )
    assert rows == [
        {
            "recording_mbid": MBID,
            "artist_mbid": ARTIST,
            "artist": "Portishead",
            "listen_count": 232361,
        },
        {
            "recording_mbid": PLAYLIST,
            "artist_mbid": OTHER,
            "artist": "Beth Gibbons",
            "listen_count": 1200,
        },
    ]
    assert request.url.path == "/1/lb-radio/artist/" + ARTIST
    # LB Radio answers only signed-in users.
    assert request.headers["authorization"] == "Bearer " + TOKEN
    assert dict(request.url.params) == {
        "mode": "easy",
        "max_similar_artists": "5",
        "max_recordings_per_artist": "4",
        "pop_begin": "50",
        "pop_end": "100",
    }


@pytest.mark.parametrize(
    "args",
    [
        ("not-a-uuid", "easy", 5, 4, 0, 100),
        (ARTIST, "extreme", 5, 4, 0, 100),
        (ARTIST, "easy", 5, 4, 60, 40),
        (ARTIST, "easy", -1, 4, 0, 100),
    ],
)
def test_radio_artist_rejects_invalid_arguments(args):
    with pytest.raises(ValueError):
        run(answer({}), "radio_artist", TOKEN, *args)


READ = ("listens", "someone", 1766700001)
WRITE = ("submit_listen", TOKEN, LISTEN)


def raising(error):
    def handler(request):
        raise error("simulated", request=request)

    return handler


@pytest.mark.parametrize(
    "handler,call,state,code",
    [
        (answer({"code": 503, "error": "down"}, 503), WRITE, "pending", 503),
        (answer({"code": 500, "error": "oops"}, 500), READ, "pending", 500),
        (raising(httpx.ConnectError), WRITE, "pending", None),
        (raising(httpx.ConnectTimeout), WRITE, "pending", None),
        (raising(httpx.WriteTimeout), WRITE, "pending", None),
        (raising(httpx.ReadTimeout), WRITE, "uncertain", None),
        (raising(httpx.RemoteProtocolError), WRITE, "uncertain", None),
        (raising(httpx.ReadTimeout), READ, "pending", None),
        (answer({"code": 400, "error": "bad"}, 400), WRITE, "failed", 400),
        (answer({"code": 404, "error": "no"}, 404), READ, "failed", 404),
        (
            answer({"code": 401, "error": "Insufficient scope."}, 401),
            WRITE,
            "blocked",
            401,
        ),
        (
            answer({"code": 401, "error": "Invalid access token."}, 401),
            WRITE,
            "relink",
            401,
        ),
        (
            lambda request: httpx.Response(401, content=b"<html>"),
            READ,
            "relink",
            401,
        ),
        (
            lambda request: httpx.Response(200, content=b"not json"),
            WRITE,
            "uncertain",
            None,
        ),
        (
            lambda request: httpx.Response(200, content=b"not json"),
            READ,
            "pending",
            None,
        ),
        (
            lambda request: httpx.Response(302, headers={"Location": "/x"}),
            READ,
            "pending",
            302,
        ),
    ],
)
def test_errors_map_to_delivery_states(handler, call, state, code):
    error = failure(handler, *call)
    assert (error.state, error.code) == (state, code)


@pytest.mark.parametrize(
    "call,state", [(READ, "pending"), (WRITE, "uncertain")]
)
def test_oversize_body_is_abandoned(monkeypatch, call, state):
    monkeypatch.setattr(module, "MAX_BODY", 1024)
    error = failure(
        lambda request: httpx.Response(200, content=b" " * 2048), *call
    )
    assert error.state == state


def test_rate_limit_answer_pauses_the_shared_limiter():
    limiter = Limiter(interval=0, clock=lambda: 100.0)

    def handler(request):
        return httpx.Response(
            429,
            json={"error": "slow down"},
            headers={"X-RateLimit-Reset-In": "7"},
        )

    with pytest.raises(ListenError) as error:
        run(handler, *READ, limiter=limiter)
    assert error.value.state == "pending" and error.value.code == 429
    assert limiter.paused_until == 107.0


# The page MetaBrainz's gateway sent instead of a ListenBrainz answer, seen
# live on 2026-12-29 (shortened).
CHECK_PAGE = (
    b"<!DOCTYPE html><html><head><title>Verifying your browser</title>"
    b'</head><body><form method="POST" action="/__meb_verify">'
    b'<input type="hidden" name="nonce" value="1"></form>'
    b"<script>/* proof of work */</script></body></html>"
)
LOVE = ("set_feedback", TOKEN, 1)


def page(content, status=200, kind="text/html; charset=utf-8"):
    return lambda request: httpx.Response(
        status, content=content, headers={"Content-Type": kind}
    )


@pytest.mark.parametrize("call", [READ, WRITE, LOVE])
@pytest.mark.parametrize("status", [200, 403, 503])
def test_browser_check_page_is_retried_later(call, status):
    limiter = Limiter(interval=0, clock=lambda: 100.0)
    kwargs = {"recording_mbid": MBID} if call is LOVE else {}
    with pytest.raises(ListenError) as error:
        run(page(CHECK_PAGE, status), *call, limiter=limiter, **kwargs)
    # The gateway answered before ListenBrainz saw the request, so even a
    # play report or a love is sent again later, never held for review.
    assert (error.value.state, error.value.code) == ("pending", None)
    # Nobody asks again for 10 s, as after a rate limit without a reset.
    assert limiter.paused_until == 110.0


def test_browser_check_media_type_in_any_case():
    error = failure(page(CHECK_PAGE, kind="Text/HTML; charset=UTF-8"), *WRITE)
    assert error.state == "pending"


def test_only_the_check_page_counts_as_a_browser_check():
    limiter = Limiter(interval=0, clock=lambda: 100.0)
    # Another HTML answer to a write may come from ListenBrainz itself.
    error = failure(page(b"<html>Accepted?</html>"), *WRITE, limiter=limiter)
    assert error.state == "uncertain"
    # A ListenBrainz answer may hold the path as data, such as a title.
    listen = {
        "listened_at": 1766700000,
        "recording_msid": MSID,
        "track_metadata": {
            "artist_name": "Someone",
            "track_name": "/__meb_verify",
        },
    }
    rows, _ = run(
        page(
            json.dumps({"payload": {"listens": [listen]}}).encode(),
            kind="application/json",
        ),
        *READ,
        limiter=limiter,
    )
    assert rows[0]["title"] == "/__meb_verify"
    assert limiter.paused_until == float("-inf")


def test_every_request_identifies_lbbridge_without_personal_data():
    _, seen = run(answer({"payload": {"listens": []}}), *READ)
    _, more = run(answer({"status": "ok"}), *WRITE)
    for request in seen + more:
        assert request.headers["user-agent"] == USER_AGENT
    assert USER_AGENT == (
        "lbbridge/0.1.0 (https://github.com/r0m41q/lbbridge)"
    )


def test_tokens_never_reach_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    calls = [
        ("submit_listen", TOKEN, LISTEN),
        ("lookup", TOKEN, "Portishead", "Roads"),
        ("set_feedback", TOKEN, 1),
    ]
    handlers = [
        answer({"code": 401, "error": "Invalid token " + TOKEN}, 401),
        answer({"code": 400, "error": "Bad " + TOKEN}, 400),
        raising(httpx.ReadTimeout),
        lambda request: httpx.Response(200, content=TOKEN.encode()),
    ]
    messages = []
    for handler in handlers:
        for name, *args in calls:
            kwargs = {}
            if name == "set_feedback":
                kwargs["recording_mbid"] = MBID
            with pytest.raises(ListenError) as error:
                run(handler, name, *args, **kwargs)
            messages.append(str(error.value))
            # No chained provider exception can carry a URL or body.
            assert error.value.__cause__ is None
            assert (
                error.value.__context__ is None
                or error.value.__suppress_context__
            )
    text = "\n".join(messages + [r.getMessage() for r in caplog.records])
    assert TOKEN not in text
    assert "api.listenbrainz.org" not in "\n".join(messages)


@pytest.mark.parametrize(
    "artists",
    [
        None,
        "Portishead",
        [],
        ["Portishead"],
        [{}],
        [{"artist_credit_name": 1}],
    ],
)
def test_an_unusable_artist_list_is_ignored(artists):
    payload = {
        "feedback": [
            {
                "score": 1,
                "track_metadata": {
                    "artist_name": "Portishead",
                    "track_name": "Roads",
                    "mbid_mapping": {"artists": artists},
                },
            }
        ],
        "total_count": 1,
        "offset": 0,
    }
    (rows, _), _ = run(answer(payload), "loves", "someone", 1)
    assert [row["first_artist"] for row in rows] == [None]

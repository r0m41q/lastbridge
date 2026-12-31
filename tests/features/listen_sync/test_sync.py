import asyncio
import copy
import json
import time
from datetime import UTC, datetime
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from support.accounts import PASSWORD, csrf, drop_sync_tables, login
from support.audio import AUDIO
from support.build_accounts import make_accounts
from support.build_catalog import make_catalog
from support.catalog import SONG, body, get, search
from support.sync import (
    EXPIRES,
    deliver,
    due,
    import_steps,
    import_transport,
    listen_transport,
    loves,
    report,
    rows,
    run,
    tokens,
    uid,
)

from lbbridge.app import create_app
from lbbridge.bootstrap import Providers
from lbbridge.config import Settings
from lbbridge.features.accounts.application.tokens import seal
from lbbridge.features.catalog.application.service import (
    Catalog as CatalogService,
)
from lbbridge.providers.agent import USER_AGENT
from lbbridge.providers.listenbrainz.client import SUBMISSION_VERSION
from lbbridge.shared.errors import CatalogError
from lbbridge.shared.listening import ListenError
from lbbridge.shared.recordings import recording_key


def pages(fake):
    """The loves pages the import asked ListenBrainz for."""
    return [call.args for call in fake.methods("loves")]


def test_reports_deduplicate_atomically_and_keep_private_history(sync_service):
    service = sync_service
    client, app, _, keys = service
    song = search(service)["song"][0]
    stamp = int((time.time() - 180) * 1000)
    for _ in range(2):
        assert (
            body(get(service, "scrobble", id=song["id"], time=stamp))["status"]
            == "ok"
        )
    assert len(rows(service)) == 1
    assert rows(service)[0]["timestamp"] == stamp // 1000
    assert (
        body(get(service, "getSong", id=song["id"]))["song"]["playCount"] == 1
    )
    assert (
        "playCount"
        not in body(
            get(service, "getSong", id=song["id"], apiKey=keys["alice"])
        )["song"]
    )
    assert (
        "playCount"
        not in app.state.services.catalog.read(song["id"])["document"]
    )
    assert (
        body(
            get(
                service,
                "scrobble",
                id=song["id"],
                time=stamp,
                apiKey=keys["alice"],
            )
        )["status"]
        == "ok"
    )
    assert len(rows(service)) == 2
    params = [
        ("apiKey", keys["admin"]),
        ("v", "1.16.1"),
        ("c", "test"),
        ("f", "json"),
        ("id", song["id"]),
        ("id", "missing"),
        ("time", str(stamp)),
        ("time", str(stamp)),
    ]
    assert (
        body(client.get("/rest/scrobble", params=params))["error"]["code"]
        == 70
    )
    assert len(rows(service)) == 2
    response = client.post(
        "/rest/scrobble.view",
        content=urlencode(params[:-3]),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert body(response)["status"] == "ok"
    assert client.head("/rest/scrobble", params=dict(params)).content == b""
    assert len(rows(service)) == 2


@pytest.mark.parametrize(
    "suffix, offset",
    [
        ("Z", 0),
        (".123Z", 0),
        (".123456789Z", 0),
        ("+02:00", 7200),
        ("-05:00", -18000),
    ],
)
def test_navic_iso_reports_normalize_deduplicate_and_deliver(
    sync_service, fake_listenbrainz, suffix, offset
):
    service = sync_service
    song = search(service)["song"][0]
    stamp = int(time.time()) - 180
    iso = (
        datetime.fromtimestamp(stamp + offset, UTC).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        + suffix
    )
    assert (
        body(
            get(
                service,
                "scrobble",
                id=song["id"],
                time=iso,
                submission="false",
            )
        )["status"]
        == "ok"
    )
    assert rows(service) == []
    assert rows(service, "playback_starts")[0]["timestamp"] == stamp
    for value in (iso, stamp * 1000 + 123):
        assert (
            body(get(service, "scrobble", id=song["id"], time=value))["status"]
            == "ok"
        )
    assert len(rows(service)) == 1
    assert rows(service)[0]["timestamp"] == stamp
    assert rows(service)[0]["state"] == "pending"
    deliver(service)
    (call,) = fake_listenbrainz.methods("submit_listen")
    assert call.args[1]["listened_at"] == stamp
    assert call.args[1]["title"] == song["title"]
    assert rows(service)[0]["state"] == "sent"


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"id": ""},
        {"id": "bad"},
        {"id": "SONG", "time": "x"},
        {"id": "SONG", "time": "-1"},
        {"id": "SONG", "time": "999999999999999"},
        {"id": "SONG", "time": "2020-01-01T10:00:00"},
        {"id": "SONG", "time": "2020-01-01"},
        {"id": "SONG", "time": "2026-02-30T10:00:00Z"},
        {"id": "SONG", "time": "9999-12-31T23:59:59Z"},
        {"id": "SONG", "time": "1970-01-01T00:00:00Z"},
        {"id": "SONG", "time": "1969-12-31T23:59:59Z"},
        {"id": "SONG", "submission": "yes"},
    ],
)
def test_invalid_playback_reports_do_not_write(sync_service, params):
    song = search(sync_service)["song"][0]
    params = {k: song["id"] if v == "SONG" else v for k, v in params.items()}
    assert body(get(sync_service, "scrobble", **params))["status"] == "failed"
    assert rows(sync_service) == []


def test_feishin_start_and_submission_without_time(sync_service):
    service = sync_service
    song = search(service)["song"][0]
    assert (
        body(get(service, "scrobble", id=song["id"], submission="false"))[
            "status"
        ]
        == "ok"
    )
    assert rows(service) == []
    start = int(time.time()) - 180
    with service[1].state.services.database.transaction() as connection:
        connection.execute("UPDATE playback_starts SET timestamp=?", (start,))
    for _ in range(2):
        assert (
            body(get(service, "scrobble", id=song["id"], submission="true"))[
                "status"
            ]
            == "ok"
        )
    assert len(rows(service)) == 1
    assert rows(service)[0]["timestamp"] == start
    # Without a start marker, receipt time and a 30-second retry window apply.
    other = service[1].state.services.catalog.song(
        SONG | {"videoId": "othertrack1"}
    )
    get(service, "scrobble", id=other["id"])
    get(service, "scrobble", id=other["id"])
    assert len(rows(service)) == 2


def test_finished_song_reaches_listenbrainz_as_one_listen(sync_service):
    service = sync_service
    client = service[0]
    song = search(service)["song"][0]
    stamp = int(time.time()) - 180
    get(service, "scrobble", id=song["id"], time=stamp * 1000)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "ok"})

    listen_transport(service, handler)
    (request,) = requests
    assert request.method == "POST"
    assert request.url == "https://api.listenbrainz.org/1/submit-listens"
    assert request.headers["authorization"] == "Bearer admin-access"
    assert request.headers["user-agent"] == USER_AGENT
    assert json.loads(request.content) == {
        "listen_type": "single",
        "payload": [
            {
                "listened_at": stamp,
                "track_metadata": {
                    "artist_name": song["artist"],
                    "track_name": song["title"],
                    "release_name": song["album"],
                    "additional_info": {
                        "duration_ms": song["duration"] * 1000,
                        "submission_client": "lbbridge",
                        "submission_client_version": SUBMISSION_VERSION,
                    },
                },
            }
        ],
    }
    assert [(r["target"], r["state"]) for r in rows(service)] == [
        ("admin-lb", "sent")
    ]
    login(client)
    view = client.get("/listenbrainz/sync").text
    assert "admin-lb" in view and "sent:" in view


def test_now_playing_reports_are_not_sent(sync_service, fake_listenbrainz):
    service = sync_service
    report(service, submission="false")
    deliver(service)
    assert rows(service) == []
    assert not fake_listenbrainz.methods("submit_listen")


def test_delivery_uses_each_users_listenbrainz_token(
    sync_service, fake_listenbrainz
):
    service = sync_service
    report(service)
    report(service, apiKey=service[3]["alice"])
    deliver(service, 2)
    calls = fake_listenbrainz.methods("submit_listen")
    assert {call.args[0] for call in calls} == {
        "admin-access",
        "alice-access",
    }
    assert {call.priority for call in calls} == {"background"}
    assert [(r["target"], r["state"]) for r in rows(service)] == [
        ("admin-lb", "sent"),
        ("alice-lb", "sent"),
    ]
    assert (
        body(get(service, "getUser", username="admin"))["user"][
            "scrobblingEnabled"
        ]
        is True
    )


@pytest.mark.parametrize(
    "state, code, expected",
    [
        ("pending", 503, "pending"),
        ("pending", 429, "pending"),
        ("pending", None, "pending"),
        ("failed", 400, "failed"),
        ("blocked", 401, "blocked"),
        ("relink", 401, "blocked"),
    ],
)
def test_listenbrainz_errors_retry_or_block_and_keep_playback(
    sync_service, fake_listenbrainz, state, code, expected
):
    service = sync_service
    report(service)
    fake_listenbrainz.respond("submit_listen", ListenError(state, code))
    deliver(service)
    job = rows(service)[0]
    assert job["state"] == expected and job["attempts"] == 1
    assert job["error"] == str(ListenError(state, code))
    assert job["next_attempt"] > time.time()
    user = service[1].state.services.accounts.user("admin")
    assert user["link_status"] == ("relink" if state == "relink" else "linked")
    assert (user["listenbrainz_tokens"] is None) == (state == "relink")
    song = search(service)["song"][0]
    assert (
        service[0]
        .get(
            "/rest/stream",
            params={
                "id": song["id"],
                "apiKey": service[3]["admin"],
                "v": "1.16.1",
                "c": "test",
            },
        )
        .content
        == AUDIO
    )
    assert len(rows(service)) == 1


def test_relinking_the_same_account_resends_blocked_reports(
    sync_service, fake_listenbrainz
):
    service = sync_service
    app = service[1]
    report(service)
    fake_listenbrainz.respond("submit_listen", ListenError("relink", 401))
    deliver(service)
    assert rows(service)[0]["state"] == "blocked"
    # Reports made while relinking is needed wait as well.
    report(
        service,
        service[1].state.services.catalog.song(
            SONG | {"videoId": "othertrack1"}
        ),
    )
    deliver(service)
    assert [r["state"] for r in rows(service)] == ["blocked", "blocked"]
    with app.state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_tokens=?,link_status='linked' "
            "WHERE id=?",
            (tokens(app, "relinked"), uid(service)),
        )
    app.state.services.sync.linked(uid(service))
    assert [r["state"] for r in rows(service)] == ["pending", "pending"]
    deliver(service, 2)
    assert [r["state"] for r in rows(service)] == ["sent", "sent"]
    assert [
        call.args[0] for call in fake_listenbrainz.methods("submit_listen")
    ] == ["admin-access", "relinked-access", "relinked-access"]


def test_unreachable_listenbrainz_backs_off_up_to_an_hour(
    sync_service, fake_listenbrainz
):
    service = sync_service
    report(service)
    delays = []
    for attempts in (0, 1, 2, 6, 7, 12):
        with service[1].state.services.database.transaction() as connection:
            connection.execute(
                "UPDATE scrobbles SET state='pending',next_attempt=0,"
                "attempts=?",
                (attempts,),
            )
        fake_listenbrainz.respond("submit_listen", ListenError("pending"))
        before = time.time()
        deliver(service)
        delays.append(rows(service)[0]["next_attempt"] - before)
    assert delays == [
        pytest.approx(delay, abs=2)
        for delay in (30, 60, 120, 1920, 3600, 3600)
    ]
    assert rows(service)[0]["state"] == "pending"


def test_report_waits_while_its_token_cannot_be_renewed(
    sync_service, fake_listenbrainz, fake_metabrainz
):
    service = sync_service
    app = service[1]
    expired = seal(
        app.state.services.credentials,
        {"access": "old-access", "refresh": "old-refresh", "expires": 0},
    )
    with app.state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_tokens=? WHERE id=?",
            (expired, uid(service)),
        )
    report(service)
    # MetaBrainz is down, so the renewal waits.
    fake_metabrainz.respond("refresh", ListenError("pending", 503))
    deliver(service)
    assert fake_metabrainz.calls == [("refresh", "old-refresh")]
    assert rows(service)[0]["state"] == "pending"
    assert not fake_listenbrainz.methods("submit_listen")
    user = app.state.services.accounts.user("admin")
    assert user["link_status"] == "linked"
    assert user["listenbrainz_tokens"] == expired


@pytest.mark.parametrize(
    "kind, expected",
    [
        ("connect", "pending"),
        ("server", "pending"),
        ("rate", "pending"),
        ("read", "uncertain"),
        ("malformed", "uncertain"),
        ("rejected", "failed"),
    ],
)
def test_listenbrainz_outages_retry_and_uncertain_reports_wait(
    sync_service, kind, expected
):
    service = sync_service
    sync = service[1].state.services.sync
    report(service)
    requests = []

    def handler(request):
        requests.append(request)
        if kind == "connect":
            raise httpx.ConnectError("secret", request=request)
        if kind == "read":
            raise httpx.ReadTimeout("secret", request=request)
        if kind == "server":
            return httpx.Response(503, text="secret")
        if kind == "rate":
            return httpx.Response(429, text="secret")
        if kind == "rejected":
            return httpx.Response(400, json={"error": "secret"})
        return httpx.Response(200, text="secret")

    listen_transport(service, handler)
    assert rows(service)[0]["state"] == expected
    assert "secret" not in rows(service)[0]["error"]
    if expected == "uncertain":
        # ListenBrainz may hold the listen: never resent automatically.
        sync.control(uid(service), "retry-scrobbles")
        due(service)
        listen_transport(service, handler)
        assert len(requests) == 1
        assert rows(service)[0]["state"] == "uncertain"
        sync.control(uid(service), "retry-uncertain")
    else:
        sync.control(uid(service), "retry-scrobbles")
    listen_transport(
        service, lambda r: httpx.Response(200, json={"status": "ok"})
    )
    assert rows(service)[0]["state"] == "sent"


def test_restart_marks_inflight_uncertain_and_preserves_pending(sync_service):
    service = sync_service
    report(service)
    report(service, apiKey=service[3]["alice"])
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE scrobbles SET state='running' WHERE user_id=?",
            (uid(service),),
        )

    async def restart():
        await service[1].state.services.sync.start()
        await service[1].state.services.sync.close()

    run(service, restart)
    assert [r["state"] for r in rows(service)] == ["uncertain", "pending"]
    reopened = make_accounts(service[1].state.config.data_dir)
    with reopened.repository.database.connection() as connection:
        assert (
            connection.execute("SELECT count(*) FROM scrobbles").fetchone()[0]
            == 2
        )


def test_different_linked_account_never_receives_old_scrobbles(
    sync_service, fake_listenbrainz
):
    service = sync_service
    report(service)
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='different' WHERE id=?",
            (uid(service),),
        )
    service[1].state.services.sync.linked(uid(service))
    deliver(service)
    assert not fake_listenbrainz.methods("submit_listen")
    assert rows(service)[0]["state"] == "blocked"
    assert rows(service)[0]["error"] == (
        "Relink the original ListenBrainz account to send this report."
    )
    service[1].state.services.sync.control(uid(service), "retry-scrobbles")
    assert rows(service)[0]["state"] == "blocked"


def test_paginated_import_matches_privately_and_resumes_after_pause(
    sync_service, fake_listenbrainz
):
    service = sync_service
    app = service[1]
    app.state.services.sync.control(uid(service, "alice"), "pause")
    track = (SONG["artists"][0]["name"], SONG["title"])
    fake_listenbrainz.default(
        "loves",
        lambda name, current: loves(
            [track] if current == 1 else [track, ("Nobody", "Missing")], 2
        ),
    )
    import_steps(service)
    assert pages(fake_listenbrainz) == [("admin-lb", 1)]
    assert rows(service, "love_imports")[0]["next_page"] == 2
    app.state.services.sync.control(uid(service), "pause")
    import_steps(service, 2)
    assert pages(fake_listenbrainz) == [("admin-lb", 1)]
    assert not app.state.services.library.stars(uid(service))
    app.state.services.sync.control(uid(service), "resume")
    import_steps(service, 6)
    assert pages(fake_listenbrainz) == [("admin-lb", 1), ("admin-lb", 2)]
    job, counts, items, _ = app.state.services.sync.snapshot(uid(service))
    assert job["state"] == "complete" and counts == {
        "matched": 1,
        "unmatched": 1,
    }
    assert items[0]["title"] == "Missing"
    assert len(app.state.services.library.stars(uid(service))) == 1
    assert not app.state.services.library.stars(uid(service, "alice"))
    assert len(app.state.services.library.downloads(uid(service))) == 1
    assert not app.state.services.audio.provider.calls
    assert {call.method for call in fake_listenbrainz.calls} == {"loves"}
    run(service, app.state.services.library.process_one)
    assert (
        app.state.services.library.downloads(uid(service))[0]["state"]
        == "complete"
    )


def test_refresh_keeps_local_removals_and_allows_explicit_reheart(
    sync_service, fake_listenbrainz
):
    service = sync_service
    app = service[1]
    app.state.services.sync.control(uid(service, "alice"), "pause")
    track = (SONG["artists"][0]["name"], SONG["title"])
    fake_listenbrainz.default("loves", loves([track]))
    import_steps(service, 3)
    song = app.state.services.library.collection(uid(service))["song"][0]
    assert body(get(service, "unstar", id=song["id"]))["status"] == "ok"
    app.state.services.sync.control(uid(service), "refresh")
    import_steps(service, 3)
    assert app.state.services.library.stars(uid(service)) == {}
    assert app.state.services.sync.snapshot(uid(service))[1] == {"skipped": 1}
    assert rows(service, "love_removals")[0]["recording_key"] == recording_key(
        *track
    )
    get(service, "star", id=song["id"])
    assert len(app.state.services.library.stars(uid(service))) == 1
    assert not rows(service, "love_removals")


def test_first_import_after_linking_saves_matches_without_sending_loves(
    sync_service, fake_listenbrainz
):
    service = sync_service
    services = service[1].state.services
    services.sync.control(uid(service, "alice"), "pause")
    tracks = [("Daft Punk", f"Love {number}") for number in range(120)]
    fake_listenbrainz.default(
        "loves",
        lambda name, current: loves(
            tracks[(current - 1) * 100 : current * 100], 2
        ),
    )
    documents = {
        title: services.catalog.song(
            SONG | {"videoId": f"love{number:07d}", "title": title}
        )
        for number, (_, title) in enumerate(tracks)
    }

    async def match(artist, title, first_artist=None):
        return documents[title]

    services.catalog.match_loved = match
    import_steps(service, 123)
    job, counts, _, _ = services.sync.snapshot(uid(service))
    assert (job["state"], job["fetched"], job["total_pages"]) == (
        "complete",
        120,
        2,
    )
    assert counts == {"matched": 120}
    assert pages(fake_listenbrainz) == [("admin-lb", 1), ("admin-lb", 2)]
    assert set(services.library.stars(uid(service))) == {
        document["id"] for document in documents.values()
    }
    assert not rows(service, "love_outbox")
    assert {call.method for call in fake_listenbrainz.calls} == {"loves"}


@pytest.fixture
def duet(sync_service, monkeypatch):
    """Song searches find one song that credits two artists separately."""
    original = sync_service[2].fetch
    credits = [{"name": name, "id": "UC_" + name} for name in ("Ann", "Bo")]

    async def fetch(payload):
        if payload.get("kinds") != ["songs"]:
            return await original(payload)
        return {"songs": [SONG | {"artists": credits}]}

    monkeypatch.setattr(sync_service[2], "fetch", fetch)
    services = sync_service[1].state.services
    services.sync.control(uid(sync_service, "alice"), "pause")
    return sync_service


def test_a_love_by_several_artists_matches_their_song(duet, fake_listenbrainz):
    services = duet[1].state.services
    track = ("Ann & Bo", SONG["title"], "Ann")
    fake_listenbrainz.default("loves", loves([track]))
    import_steps(duet, 3)
    _, counts, _, _ = services.sync.snapshot(uid(duet))
    assert counts == {"matched": 1}
    assert len(services.library.stars(uid(duet))) == 1


def test_a_refresh_learns_the_artists_of_an_unmatched_love(
    duet, fake_listenbrainz
):
    services = duet[1].state.services
    track = ("Ann & Bo", SONG["title"])
    # ListenBrainz has not identified the listen yet.
    fake_listenbrainz.default("loves", loves([track]))
    import_steps(duet, 3)
    assert services.sync.snapshot(uid(duet))[1] == {"unmatched": 1}
    fake_listenbrainz.default("loves", loves([(*track, "Ann")]))
    services.sync.control(uid(duet), "refresh")
    import_steps(duet, 2)
    services.sync.control(uid(duet), "retry-matches")
    due(duet)
    import_steps(duet, 2)
    assert services.sync.snapshot(uid(duet))[1] == {"matched": 1}


def test_previously_removed_recording_is_not_imported_again(
    sync_service, fake_listenbrainz
):
    service = sync_service
    services = service[1].state.services
    services.sync.control(uid(service, "alice"), "pause")
    track = (SONG["artists"][0]["name"], SONG["title"])
    # Removed from the library before the upgrade.
    with services.database.transaction() as connection:
        connection.execute(
            "INSERT INTO love_removals VALUES(?,?)",
            (uid(service), recording_key(*track)),
        )
    fake_listenbrainz.default("loves", loves([track]))
    import_steps(service, 3)
    job, counts, items, _ = services.sync.snapshot(uid(service))
    assert job["state"] == "complete" and counts == {"skipped": 1}
    assert items[0]["title"] == SONG["title"]
    assert services.library.stars(uid(service)) == {}
    assert not rows(service, "love_outbox")
    # Skipped without looking the song up.
    assert not service[2].calls


def test_import_reads_public_feedback_pages_of_one_hundred(sync_service):
    service = sync_service
    services = service[1].state.services
    services.sync.control(uid(service, "alice"), "pause")
    seen = []

    def handler(request):
        assert "Authorization" not in request.headers
        assert request.headers["User-Agent"] == USER_AGENT
        offset = int(request.url.params["offset"])
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(
            200,
            json={
                "feedback": [
                    {
                        "score": 1,
                        "track_metadata": {
                            "artist_name": "Nobody",
                            "track_name": f"Missing {offset}",
                        },
                    }
                ],
                "total_count": 150,
                "offset": offset,
                "count": 1,
            },
        )

    import_transport(service, handler, 3)
    path = "/1/feedback/user/admin-lb/get-feedback"
    assert seen == [
        (
            path,
            {"score": "1", "metadata": "true", "count": "100", "offset": off},
        )
        for off in ("0", "100")
    ]
    job, counts, _, _ = services.sync.snapshot(uid(service))
    assert (job["next_page"], job["total_pages"], job["fetched"]) == (3, 2, 2)


def test_conservative_match_refuses_versions_covers_and_ambiguity(
    sync_service,
):
    service = sync_service
    app = service[1]
    original = copy.deepcopy(SONG)
    candidates = [original, original | {"videoId": "othertrack1"}]

    async def fetch(payload):
        return {"songs": candidates}

    app.state.services.catalog.provider.fetch = fetch
    from lbbridge.shared.errors import ProviderError

    with pytest.raises(ProviderError, match="ambiguous_match"):
        run(
            service,
            app.state.services.catalog.match_loved,
            original["artists"][0]["name"],
            original["title"],
        )
    candidates[:] = [
        original | {"title": original["title"] + " (Live)"},
        original | {"artists": [{"name": "Cover Artist"}]},
    ]
    with pytest.raises(ProviderError, match="no_match"):
        run(
            service,
            app.state.services.catalog.match_loved,
            original["artists"][0]["name"],
            original["title"],
        )


def test_sync_browser_controls_are_private_escaped_and_csrf_protected(
    sync_service,
):
    service = sync_service
    client, app, _, _ = service
    report(service)
    response = client.get("/listenbrainz/sync", follow_redirects=False)
    assert response.status_code == 303
    login(client, "alice")
    assert "Instant Crush" not in client.get("/listenbrainz/sync").text
    login(client)
    view = client.get("/listenbrainz/sync")
    assert "Instant Crush &lt;studio&gt;" in view.text
    assert "admin-session" not in view.text and "1" * 32 not in view.text
    assert "admin-access" not in view.text
    response = client.post("/listenbrainz/sync/pause", data={"csrf": "bad"})
    assert response.status_code == 403
    assert (
        client.post(
            "/listenbrainz/sync/pause", data={"csrf": csrf(view)}
        ).status_code
        == 200
    )
    assert (
        app.state.services.sync.snapshot(uid(service))[0]["state"] == "paused"
    )
    assert (
        app.state.services.sync.snapshot(uid(service, "alice"))[0]["state"]
        == "active"
    )


def test_v3_migration_preserves_favorites_credentials_and_audio_intent(
    sync_service,
):
    service = sync_service
    store = service[1].state.services.accounts
    song = search(service)["song"][0]
    get(service, "star", id=song["id"])
    with store.repository.database.transaction() as connection:
        drop_sync_tables(connection)
        connection.execute("DROP TABLE media_files")
        connection.execute("PRAGMA user_version=3")
    migrated = make_accounts(store.repository.database.path.parent)
    assert (
        migrated.client_user({"apiKey": service[3]["admin"]})["username"]
        == "admin"
    )
    assert make_catalog(migrated).read(song["id"])["document"] == song
    with migrated.repository.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 28
        assert (
            connection.execute("SELECT count(*) FROM favorites").fetchone()[0]
            == 1
        )
        assert (
            connection.execute("SELECT count(*) FROM save_jobs").fetchone()[0]
            == 1
        )


def test_pause_and_refresh_during_page_read_do_not_advance_cursor(
    sync_service, fake_listenbrainz
):
    service = sync_service
    sync = service[1].state.services.sync
    sync.control(uid(service, "alice"), "pause")

    for action in ("pause", "refresh"):
        sync.control(uid(service), "resume")

        def during(name, current, action=action):
            sync.control(uid(service), action)
            return loves([("Artist", "Track")])

        fake_listenbrainz.respond("loves", during)
        import_steps(service)
        assert sync.snapshot(uid(service))[0]["next_page"] == 1
        assert not rows(service, "loved_items")


def test_link_revoked_during_page_read_does_not_advance_cursor(
    sync_service, fake_listenbrainz
):
    service = sync_service
    services = service[1].state.services
    services.sync.control(uid(service, "alice"), "pause")

    def revoked(name, current):
        with services.database.transaction() as connection:
            connection.execute(
                "UPDATE users SET link_status='relink' WHERE id=?",
                (uid(service),),
            )
        return loves([("Artist", "Track")])

    fake_listenbrainz.respond("loves", revoked)
    import_steps(service)
    assert services.sync.snapshot(uid(service))[0]["next_page"] == 1
    assert not rows(service, "loved_items")


def test_import_outage_keeps_cursor_and_retries_after_restart(
    sync_service, fake_listenbrainz
):
    service = sync_service
    sync = service[1].state.services.sync
    sync.control(uid(service, "alice"), "pause")
    fake_listenbrainz.respond("loves", ListenError("pending", 503))
    import_steps(service)
    job = sync.snapshot(uid(service))[0]
    assert job["next_page"] == 1 and job["state"] == "active"
    assert job["error"] == str(ListenError("pending", 503))
    assert job["next_attempt"] > time.time()
    reopened = make_accounts(service[1].state.config.data_dir)
    with reopened.repository.database.connection() as connection:
        assert (
            connection.execute(
                "SELECT next_page FROM love_imports WHERE user_id=?",
                (uid(service),),
            ).fetchone()[0]
            == 1
        )
    import_steps(service, 2)
    assert sync.snapshot(uid(service))[0]["state"] == "complete"


def test_rejected_import_page_pauses_the_import(
    sync_service, fake_listenbrainz
):
    service = sync_service
    sync = service[1].state.services.sync
    sync.control(uid(service, "alice"), "pause")
    fake_listenbrainz.respond("loves", ListenError("failed", 400))
    import_steps(service)
    job = sync.snapshot(uid(service))[0]
    assert (job["state"], job["next_page"]) == ("paused", 1)
    assert job["error"] == str(ListenError("failed", 400))


def test_pause_or_unlike_during_matching_cannot_add_an_import(
    sync_service, fake_listenbrainz
):
    service = sync_service
    app = service[1]
    sync = app.state.services.sync
    sync.control(uid(service, "alice"), "pause")
    track = (SONG["artists"][0]["name"], SONG["title"])
    fake_listenbrainz.default("loves", loves([track]))
    import_steps(service)
    song = app.state.services.catalog.song(SONG)

    async def paused(artist, title, first_artist=None):
        sync.control(uid(service), "pause")
        return song

    app.state.services.catalog.match_loved = paused
    import_steps(service)
    assert app.state.services.library.stars(uid(service)) == {}
    assert sync.snapshot(uid(service))[1] == {"pending": 1}
    sync.control(uid(service), "resume")

    async def removed(artist, title, first_artist=None):
        await app.state.services.library.change(
            uid(service), [(song["id"], "song")], False
        )
        return song

    app.state.services.catalog.match_loved = removed
    import_steps(service)
    assert app.state.services.library.stars(uid(service)) == {}
    assert sync.snapshot(uid(service))[1] == {"skipped": 1}


def test_old_token_failure_does_not_revoke_a_new_link(
    sync_service, fake_listenbrainz
):
    service = sync_service
    report(service)
    app = service[1]
    renewed = tokens(app, "new")

    def relinked(token, listen):
        with app.state.services.database.transaction() as connection:
            connection.execute(
                "UPDATE users SET listenbrainz_tokens=? WHERE id=?",
                (renewed, uid(service)),
            )
        app.state.services.sync.linked(uid(service))
        return ListenError("relink", 401)

    fake_listenbrainz.respond("submit_listen", relinked)
    deliver(service)
    user = app.state.services.accounts.user("admin")
    assert user["link_status"] == "linked"
    assert user["listenbrainz_tokens"] == renewed
    assert rows(service)[0]["state"] == "blocked"
    app.state.services.sync.control(uid(service), "retry-scrobbles")
    deliver(service)
    assert rows(service)[0]["state"] == "sent"
    assert fake_listenbrainz.methods("submit_listen")[-1].args[0] == (
        "new-access"
    )


class Hanging:
    """A ListenBrainz client whose submission never answers."""

    def __init__(self):
        self.entered = asyncio.Event()

    async def submit_listen(self, token, listen):
        self.entered.set()
        await asyncio.Event().wait()


def test_cancelled_delivery_is_not_silently_retried(sync_service):
    service = sync_service
    report(service)

    async def scenario():
        sync = service[1].state.services.sync
        sync.delivery.listens = hanging = Hanging()
        task = asyncio.create_task(sync.deliver_one())
        # Bounded, so a delivery that never submits fails instead of hanging.
        await asyncio.wait_for(hanging.entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert rows(service)[0]["state"] == "running"
        await sync.start()
        await sync.close()
        assert rows(service)[0]["state"] == "uncertain"

    run(service, scenario)


def test_older_pending_report_holds_later_reports_but_not_other_user(
    sync_service, fake_listenbrainz
):
    service = sync_service
    song = search(service)["song"][0]
    start = int(time.time()) - 600
    for second in (start, start + 300):
        get(service, "scrobble", id=song["id"], time=second * 1000)
    report(service, apiKey=service[3]["alice"])
    fake_listenbrainz.respond("submit_listen", ListenError("pending", 503))
    deliver(service, 2)
    assert [r["state"] for r in rows(service)] == [
        "pending",
        "pending",
        "sent",
    ]
    due(service)
    deliver(service, 2)
    assert all(r["state"] == "sent" for r in rows(service))
    assert [
        call.args[1]["listened_at"]
        for call in fake_listenbrainz.methods("submit_listen")
        if call.args[0] == "admin-access"
    ] == [start, start, start + 300]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"feedback": [], "total_count": 1},
        {"feedback": [], "total_count": 1, "offset": 100},
        {"feedback": "none", "total_count": 1, "offset": 0},
        {"feedback": [], "total_count": -1, "offset": 0},
        {"feedback": [None], "total_count": 1, "offset": 0},
        {
            "feedback": [{"score": -1, "track_metadata": {}}],
            "total_count": 1,
            "offset": 0,
        },
    ],
)
def test_malformed_import_page_never_advances_cursor(sync_service, payload):
    service = sync_service
    sync = service[1].state.services.sync
    sync.control(uid(service, "alice"), "pause")
    import_transport(service, lambda r: httpx.Response(200, json=payload))
    assert sync.snapshot(uid(service))[0]["next_page"] == 1
    assert sync.snapshot(uid(service))[0]["error"]
    assert not rows(service, "loved_items")


def test_short_recordings_count_locally_without_delivery(
    sync_service, fake_listenbrainz
):
    service = sync_service
    song = service[1].state.services.catalog.song(
        SONG | {"duration_seconds": 30}
    )
    report(service, song)
    assert rows(service)[0]["state"] == "ignored"
    deliver(service)
    assert not fake_listenbrainz.methods("submit_listen")
    assert (
        body(get(service, "getSong", id=song["id"]))["song"]["playCount"] == 1
    )


def test_background_import_bootstraps_existing_link_and_resumes_disk_cursor(
    tmp_path,
    monkeypatch,
    fake_listenbrainz,
):
    directory = tmp_path / "data"
    store = make_accounts(directory)
    store.create_user("admin", PASSWORD, bootstrap=True)
    with store.repository.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='Admin-LB',"
            "listenbrainz_tokens=?,link_status='linked'",
            (
                seal(
                    store.credentials,
                    {"access": "a", "refresh": "r", "expires": EXPIRES},
                ),
            ),
        )
    fake_listenbrainz.default(
        "loves", lambda name, current: loves([("Missing", "No match")], 2)
    )

    async def unavailable(self, artist, title, first_artist=None):
        raise CatalogError()

    monkeypatch.setattr(CatalogService, "match_loved", unavailable)
    settings = Settings(_env_file=None, data_dir=directory)
    providers = Providers(listenbrainz=fake_listenbrainz)
    with TestClient(create_app(settings, providers=providers)) as client:

        async def first_page():
            for _ in range(100):
                if (
                    client.app.state.services.sync.snapshot(1)[0]["next_page"]
                    == 2
                ):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("Import worker did not fetch first page")

        client.portal.call(first_page)
        client.app.state.services.sync.control(1, "pause")
    # The import asks for the account as ListenBrainz spells it.
    assert pages(fake_listenbrainz) == [("Admin-LB", 1)]
    with TestClient(create_app(settings, providers=providers)) as client:
        assert (
            client.app.state.services.sync.snapshot(1)[0]["state"] == "paused"
        )
        assert client.app.state.services.sync.snapshot(1)[0]["next_page"] == 2
        assert pages(fake_listenbrainz) == [("Admin-LB", 1)]
        client.app.state.services.sync.control(1, "resume")

        async def second_page():
            for _ in range(200):
                if (
                    client.app.state.services.sync.snapshot(1)[0]["next_page"]
                    == 3
                ):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("Import did not resume its saved cursor")

        client.portal.call(second_page)
        assert pages(fake_listenbrainz) == [("Admin-LB", 1), ("Admin-LB", 2)]


def test_actual_background_delivery_wakes_after_report(
    sync_service, fake_listenbrainz
):
    service = sync_service
    sync = service[1].state.services.sync
    run(service, sync.start)
    report(service)

    async def wait_for_delivery():
        for _ in range(100):
            if rows(service)[0]["state"] == "sent":
                return
            await asyncio.sleep(0.01)
        raise AssertionError("Scrobble worker did not wake")

    run(service, wait_for_delivery)
    run(service, sync.close)
    assert [
        (call.args[0], call.args[1]["title"])
        for call in fake_listenbrainz.methods("submit_listen")
    ] == [("admin-access", SONG["title"])]


@pytest.mark.parametrize("iso_time", [False, True])
def test_form_batch_pairs_times_and_xml_response(sync_service, iso_time):
    service = sync_service
    first = search(service)["song"][0]
    second = service[1].state.services.catalog.song(
        SONG | {"videoId": "othertrack1"}
    )
    stamp = int(time.time()) - 600
    params = [
        ("apiKey", service[3]["admin"]),
        ("v", "1.16.1"),
        ("c", "test"),
        ("id", first["id"]),
        ("id", second["id"]),
        ("time", str(stamp * 1000)),
        (
            "time",
            datetime.fromtimestamp(stamp + 300, UTC).isoformat()
            if iso_time
            else str((stamp + 300) * 1000),
        ),
    ]
    response = service[0].post(
        "/rest/scrobble.view",
        content=urlencode(params),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    from xml.etree.ElementTree import fromstring

    assert fromstring(response.content).attrib["status"] == "ok"
    assert [(r["song_id"], r["timestamp"]) for r in rows(service)] == [
        (first["id"], stamp),
        (second["id"], stamp + 300),
    ]
    missing_time = service[0].get("/rest/scrobble", params=params[:-1])
    assert (
        fromstring(missing_time.content).find("{*}error").attrib["code"]
        == "10"
    )
    assert len(rows(service)) == 2


@pytest.mark.parametrize("submission", ["true", "false"])
def test_invalid_iso_in_batch_rejects_all_reports(sync_service, submission):
    service = sync_service
    song = search(service)["song"][0]
    response = get(
        service,
        "scrobble",
        id=[song["id"], song["id"]],
        time=[str((int(time.time()) - 180) * 1000), "2020-01-01T10:00:00"],
        submission=submission,
    )
    assert body(response)["error"] == {
        "code": 10,
        "message": "Invalid parameter: time",
    }
    assert rows(service) == []
    assert rows(service, "playback_starts") == []


def test_removal_and_reheart_clear_original_import_credit_key(sync_service):
    service = sync_service
    app = service[1]
    song = app.state.services.catalog.song(SONG)
    key = recording_key("Daft Punk", SONG["title"])
    with app.state.services.database.transaction() as connection:
        connection.execute(
            "INSERT INTO loved_items(user_id,target,recording_key,"
            "artist,title,"
            "state,song_id) VALUES(?,?,?,?,?,'matched',?)",
            (
                uid(service),
                "admin-fm",
                key,
                "Daft Punk",
                SONG["title"],
                song["id"],
            ),
        )
    get(service, "unstar", id=song["id"])
    assert key in {r["recording_key"] for r in rows(service, "love_removals")}
    get(service, "star", id=song["id"])
    assert not rows(service, "love_removals")


def test_unicode_metadata_is_delivered_without_ascii_loss(sync_service):
    service = sync_service
    song = service[1].state.services.catalog.song(
        SONG
        | {
            "title": "Судоми",
            "artists": [{"name": "OTOY", "id": "UC_otoy"}],
        }
    )
    report(service, song)
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["payload"][0])
        return httpx.Response(200, json={"status": "ok"})

    listen_transport(service, handler)
    metadata = seen[0]["track_metadata"]
    assert (metadata["artist_name"], metadata["track_name"]) == (
        "OTOY",
        "Судоми",
    )
    assert rows(service)[0]["state"] == "sent"

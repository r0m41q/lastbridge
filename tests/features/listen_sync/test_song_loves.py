import asyncio
import json
import time

import httpx
import pytest
from support.accounts import PARAMS, csrf, login
from support.build_accounts import make_accounts
from support.catalog import body, get, search
from support.listen_check import (
    HOUR,
    MBID,
    NOW,
    drain,
    history,
    listen,
    msid,
    played,
    song,
)
from support.sync import (
    deliver,
    import_steps,
    love_steps,
    love_transport,
    loves,
    report,
    rows,
    run,
    tokens,
    uid,
)

from lastbridge.features.listen_sync.application.loves import RETRY
from lastbridge.features.listen_sync.domain.loves import WAITING, feedback
from lastbridge.providers.agent import USER_AGENT
from lastbridge.shared.errors import StorageError
from lastbridge.shared.listening import ListenError

ARTIST_MBID = "33333333-3333-4333-8333-333333333333"


def identified(mbid=MBID):
    """A lookup result: ListenBrainz knows the song as recording mbid."""
    return {
        "recording_mbid": mbid,
        "artist_mbids": [ARTIST_MBID],
        "title": None,
        "artist": None,
        "album": None,
    }


def sent(fake):
    """The feedback ListenBrainz received, as (score, recording ID)."""
    return [
        (
            call.args[1],
            call.kwargs["recording_mbid"] or call.kwargs["recording_msid"],
        )
        for call in fake.methods("set_feedback")
    ]


def love(service):
    (job,) = rows(service, "love_outbox")
    return job


def checked_song(service, fake, mbid=None):
    """A song whose sent play a listen check found as listen msid()."""
    document = song(service, 1)
    play = played(service, document, NOW - 2 * HOUR)
    fake.default("listens", history(listen(play, mbid=mbid)))
    assert drain(service) == 1
    return document, play


@pytest.mark.parametrize("http_method", ["GET", "POST"])
def test_starring_a_song_loves_its_recording_on_listenbrainz(
    sync_service, fake_listenbrainz, http_method
):
    service = sync_service
    client, app, _, keys = service
    document = search(service)["song"][0]
    fake_listenbrainz.default("lookup", identified())
    for method in ("star", "unstar"):
        params = PARAMS | {"apiKey": keys["admin"], "id": document["id"]}
        response = (
            client.get("/rest/" + method, params=params)
            if http_method == "GET"
            else client.post("/rest/" + method, data=params)
        )
        assert body(response)["status"] == "ok"
        assert love(service)["state"] == "pending"
        love_steps(service)
        assert love(service)["state"] == "sent"
    assert sent(fake_listenbrainz) == [(1, MBID), (0, MBID)]
    assert [call.args for call in fake_listenbrainz.methods("lookup")] == [
        (
            "admin-access",
            document["artist"],
            document["title"],
            document["album"],
        )
    ] * 2
    assert {
        call.args[0] for call in fake_listenbrainz.methods("set_feedback")
    } == {"admin-access"}
    assert {call.priority for call in fake_listenbrainz.calls} == {
        "background"
    }
    assert love(service)["sent_msid"] is None
    assert not app.state.services.audio.provider.calls
    assert not rows(service)  # Loves never create scrobbles.


def test_love_requests_carry_the_users_token_and_recording(sync_service):
    service = sync_service
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    seen = []

    def handler(request):
        assert request.headers["Authorization"] == "Bearer admin-access"
        assert request.headers["User-Agent"] == USER_AGENT
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            assert dict(request.url.params) == {
                "artist_name": document["artist"],
                "recording_name": document["title"],
                "release_name": document["album"],
            }
            return httpx.Response(
                200,
                json={
                    "recording_mbid": MBID,
                    "artist_mbids": [ARTIST_MBID],
                    "recording_name": document["title"],
                    "artist_credit_name": document["artist"],
                    "release_name": document["album"],
                },
            )
        assert json.loads(request.content) == {
            "recording_mbid": MBID,
            "score": 1,
        }
        return httpx.Response(200, json={"status": "ok"})

    love_transport(service, handler)
    assert seen == [
        ("GET", "/1/metadata/lookup/"),
        ("POST", "/1/feedback/recording-feedback"),
    ]
    assert love(service)["state"] == "sent"


def test_star_then_unstar_before_delivery_sends_only_the_removal(
    sync_service, fake_listenbrainz
):
    service = sync_service
    document = search(service)["song"][0]
    fake_listenbrainz.default("lookup", identified())
    get(service, "star", id=document["id"])
    get(service, "unstar", id=document["id"])
    love_steps(service, 2)
    assert sent(fake_listenbrainz) == [(0, MBID)]
    assert love(service)["state"] == "sent"


def test_star_then_unstar_of_a_song_never_loved_sends_nothing(
    sync_service, fake_listenbrainz
):
    service = sync_service
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    love_steps(service)
    assert love(service)["error"] == WAITING
    get(service, "unstar", id=document["id"])
    love_steps(service)
    assert love(service)["state"] == "sent"
    assert not fake_listenbrainz.methods("set_feedback")


def test_rapid_changes_coalesce_and_duplicate_stars_do_not_resend(
    sync_service, fake_listenbrainz
):
    service = sync_service
    document = search(service)["song"][0]
    for method in ("star", "star", "unstar", "star"):
        get(service, method, id=document["id"])
    job = love(service)
    assert job["enabled"] == 1 and job["revision"] == 3
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    get(service, "star", id=document["id"])
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, MBID)]


@pytest.mark.parametrize("failure", [False, True])
def test_new_unlike_survives_inflight_love_completion(
    sync_service, fake_listenbrainz, failure
):
    service = sync_service
    services = service[1].state.services
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    fake_listenbrainz.default("lookup", identified())

    async def unlike_meanwhile(token, score, **ids):
        await services.library.change(
            uid(service), [(document["id"], "song")], False
        )
        assert services.sync.repository.claim_love() is None
        return ListenError("uncertain") if failure else None

    fake_listenbrainz.respond("set_feedback", unlike_meanwhile)
    love_steps(service)
    job = love(service)
    assert job["state"] == "pending" and job["enabled"] == 0
    assert job["error"] is None and job["next_attempt"] == 0
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, MBID), (0, MBID)]
    assert love(service)["state"] == "sent"


@pytest.mark.parametrize(
    ("method", "error"),
    [
        ("bearer", ListenError("pending")),
        ("lookup", ListenError("pending", 503)),
        ("lookup", ListenError("pending", 429)),
        ("set_feedback", ListenError("pending")),
        ("set_feedback", ListenError("uncertain")),
    ],
)
def test_temporary_love_failures_retry_with_backoff(
    sync_service, fake_listenbrainz, monkeypatch, method, error
):
    service = sync_service
    services = service[1].state.services
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    fake_listenbrainz.default("lookup", identified())
    if method == "bearer":

        async def unavailable(user_id):
            raise error

        monkeypatch.setattr(
            services.sync.love_delivery.auth, "bearer", unavailable
        )
    else:
        fake_listenbrainz.respond(method, error)
    love_steps(service)
    job = love(service)
    assert job["state"] == "pending" and job["attempts"] == 1
    assert job["next_attempt"] > time.time()
    assert job["error"] == RETRY
    assert services.library.stars(uid(service))
    assert services.sync.repository.claim_love() is None
    monkeypatch.undo()
    with services.database.transaction() as connection:
        connection.execute("UPDATE love_outbox SET next_attempt=0")
    love_steps(service)
    assert love(service)["state"] == "sent"
    assert sent(fake_listenbrainz)[-1] == (1, MBID)


def test_love_of_an_unidentified_played_song_goes_to_its_listen(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    sync = service[1].state.services.sync
    document, _ = checked_song(service, fake_listenbrainz)
    get(service, "star", id=document["id"])
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid())]
    job = love(service)
    assert (job["state"], job["sent_msid"]) == ("sent", msid())
    assert sync.loves(uid(service))[0]["by_listen"] == 1
    client = service[0]
    login(client)
    marker = "<td>sent to an unidentified track: </td>"
    assert marker in client.get("/listenbrainz/sync").text
    get(service, "unstar", id=document["id"])
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid()), (0, msid())]
    assert love(service)["sent_msid"] is None
    assert sync.loves(uid(service))[0]["by_listen"] == 0
    view = client.get("/listenbrainz/sync").text
    assert marker not in view and "<td>sent: </td>" in view


def test_unlike_during_a_love_by_listen_id_removes_that_love(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    services = service[1].state.services
    document, _ = checked_song(service, fake_listenbrainz)
    get(service, "star", id=document["id"])

    async def unlike_meanwhile(token, score, **ids):
        await services.library.change(
            uid(service), [(document["id"], "song")], False
        )

    fake_listenbrainz.respond("set_feedback", unlike_meanwhile)
    love_steps(service)
    job = love(service)
    # ListenBrainz now holds a love on the listen, whatever the edit.
    assert (job["state"], job["sent_msid"]) == ("pending", msid())
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid()), (0, msid())]
    assert love(service)["sent_msid"] is None


def test_love_of_an_unplayed_unidentified_song_waits_for_its_first_play(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    services = service[1].state.services
    document = song(service, 1)
    get(service, "star", id=document["id"])
    love_steps(service)
    job = love(service)
    assert (job["state"], job["error"]) == ("blocked", WAITING)
    assert not fake_listenbrainz.methods("set_feedback")
    assert services.library.stars(uid(service))
    # Linking again or restarting does not resend a waiting love.
    services.sync.linked(uid(service))
    services.sync.repository.startup()
    assert love(service)["state"] == "blocked"
    # The first play reaches ListenBrainz; the follow-up check finds it.
    play = played(service, document, NOW - 300, state="pending")
    fake_listenbrainz.default("listens", history(listen(play)))
    deliver(service)
    clock.now = NOW + 120
    assert drain(service) == 1
    assert love(service)["state"] == "pending"
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid())]
    assert love(service)["state"] == "sent"


def test_retrying_a_waiting_love_looks_the_song_up_again(
    sync_service, fake_listenbrainz
):
    service = sync_service
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    love_steps(service)
    assert love(service)["error"] == WAITING
    service[1].state.services.sync.control(uid(service), "retry-loves")
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, MBID)]
    assert len(fake_listenbrainz.methods("lookup")) == 2


def test_love_moves_to_the_recording_once_listenbrainz_identifies_the_play(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    sync = service[1].state.services.sync
    document, play = checked_song(service, fake_listenbrainz)
    get(service, "star", id=document["id"])
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid())]
    # The user links that play to a recording on listenbrainz.org.
    fake_listenbrainz.default("listens", history(listen(play, mbid=MBID)))
    sync.control(uid(service), "check-now")
    assert drain(service) == 1
    job = love(service)
    assert (job["state"], job["revision"]) == ("pending", 2)
    love_steps(service)
    assert sent(fake_listenbrainz) == [
        (1, msid()),
        (1, MBID),
        (0, msid()),
    ]
    job = love(service)
    assert (job["state"], job["sent_msid"]) == ("sent", None)
    # From now on the song is loved and unloved by its recording.
    get(service, "unstar", id=document["id"])
    love_steps(service)
    assert sent(fake_listenbrainz)[3:] == [(0, MBID)]


def test_unstarred_song_is_not_moved_to_its_recording(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    document, play = checked_song(service, fake_listenbrainz)
    get(service, "star", id=document["id"])
    love_steps(service)
    get(service, "unstar", id=document["id"])
    love_steps(service)
    fake_listenbrainz.default("listens", history(listen(play, mbid=MBID)))
    service[1].state.services.sync.control(uid(service), "check-now")
    assert drain(service) == 1
    assert love(service)["state"] == "sent"
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid()), (0, msid())]


def test_check_during_a_love_request_still_releases_a_waiting_love(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    sync = service[1].state.services.sync
    document = song(service, 1)
    play = played(service, document, NOW - 2 * HOUR)
    fake_listenbrainz.default("listens", history(listen(play)))
    get(service, "star", id=document["id"])

    async def check_meanwhile(token, artist, title, album):
        assert await sync.check_one()
        return None

    fake_listenbrainz.respond("lookup", check_meanwhile)
    love_steps(service)
    assert rows(service, "listen_recordings")[0]["recording_msid"] == msid()
    assert love(service)["state"] == "pending"
    love_steps(service)
    assert sent(fake_listenbrainz) == [(1, msid())]


def test_check_during_a_love_request_still_moves_the_love(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    sync = service[1].state.services.sync
    document, play = checked_song(service, fake_listenbrainz)
    get(service, "star", id=document["id"])

    async def identify_meanwhile(token, score, **ids):
        fake_listenbrainz.default("listens", history(listen(play, mbid=MBID)))
        sync.control(uid(service), "check-now")
        assert await sync.check_one()

    fake_listenbrainz.respond("set_feedback", identify_meanwhile)
    love_steps(service)
    assert love(service)["state"] == "pending"
    love_steps(service)
    assert sent(fake_listenbrainz) == [
        (1, msid()),
        (1, MBID),
        (0, msid()),
    ]
    assert love(service)["sent_msid"] is None


@pytest.mark.parametrize("method", ["lookup", "set_feedback"])
def test_missing_permission_blocks_the_love_but_keeps_the_link(
    sync_service, fake_listenbrainz, method
):
    service = sync_service
    services = service[1].state.services
    before = services.accounts.user("admin")
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    fake_listenbrainz.default("lookup", identified())
    fake_listenbrainz.respond(method, ListenError("blocked", 401))
    love_steps(service)
    job = love(service)
    assert job["state"] == "blocked"
    assert job["error"] == str(ListenError("blocked", 401))
    user = services.accounts.user("admin")
    assert user["link_status"] == "linked"
    assert user["listenbrainz_tokens"] == before["listenbrainz_tokens"]
    report(service)
    deliver(service)
    assert rows(service)[0]["state"] == "sent"


def test_revoked_link_blocks_and_original_account_relink_resumes(
    sync_service, fake_listenbrainz
):
    service = sync_service
    app = service[1]
    services = app.state.services
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    fake_listenbrainz.respond("lookup", ListenError("relink", 401))
    love_steps(service)
    user = services.accounts.user("admin")
    assert (user["link_status"], user["listenbrainz_tokens"]) == (
        "relink",
        None,
    )
    assert love(service)["state"] == "blocked"
    with services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='another-account',"
            "listenbrainz_tokens=?,link_status='linked' WHERE id=?",
            (tokens(app, "another"), uid(service)),
        )
    services.sync.linked(uid(service))
    services.sync.control(uid(service), "retry-loves")
    assert services.sync.repository.claim_love() is None
    with services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='ADMIN-LB',"
            "listenbrainz_tokens=? WHERE id=?",
            (tokens(app, "new"), uid(service)),
        )
    services.sync.linked(uid(service))
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    assert [
        call.args[0] for call in fake_listenbrainz.methods("set_feedback")
    ] == ["new-access"]
    assert love(service)["state"] == "sent"


def test_account_change_before_dispatch_never_sends_old_intent(
    sync_service, fake_listenbrainz
):
    service = sync_service
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='other-account' WHERE id=?",
            (uid(service),),
        )
    love_steps(service)
    assert not fake_listenbrainz.calls
    job = love(service)
    assert job["state"] == "blocked"
    assert job["error"] == (
        "Relink the original ListenBrainz account to send this change."
    )


def test_failed_loves_retry_privately_through_browser(
    sync_service, fake_listenbrainz
):
    service = sync_service
    client, app, _, keys = service
    document = search(service)["song"][0]
    for name in ("admin", "alice"):
        get(service, "star", id=document["id"], apiKey=keys[name])
    fake_listenbrainz.default("lookup", ListenError("failed", 400))
    love_steps(service, 2)
    assert {job["state"] for job in rows(service, "love_outbox")} == {"failed"}
    login(client)
    view = client.get("/listenbrainz/sync")
    assert (
        "Song likes" in view.text
        and "Instant Crush &lt;studio&gt;" in view.text
    )
    assert "alice-lb" not in view.text and "admin-access" not in view.text
    assert (
        client.post(
            "/listenbrainz/sync/retry-loves", data={"csrf": "bad"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/listenbrainz/sync/retry-loves",
            data={"csrf": csrf(view)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    states = {
        job["user_id"]: job["state"] for job in rows(service, "love_outbox")
    }
    assert states == {uid(service): "pending", uid(service, "alice"): "failed"}
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    assert [
        call.args[0] for call in fake_listenbrainz.methods("set_feedback")
    ] == ["admin-access"]
    assert app.state.services.sync.loves(uid(service))[0]["state"] == "sent"


def test_import_does_not_echo_and_unlove_uses_original_listenbrainz_credit(
    sync_service, fake_listenbrainz
):
    service = sync_service
    services = service[1].state.services
    services.sync.control(uid(service, "alice"), "pause")
    document = search(service)["song"][0]
    fake_listenbrainz.respond(
        "loves", loves([(document["artist"], document["title"])])
    )
    import_steps(service, 3)
    assert not rows(service, "love_outbox")
    assert services.library.stars(uid(service))
    # ListenBrainz's names may differ from the provider's display credit.
    with services.database.transaction() as connection:
        connection.execute(
            "UPDATE loved_items SET artist='Original artist',"
            "title='Original title'"
        )
    get(service, "unstar", id=document["id"])
    job = love(service)
    assert (job["artist"], job["title"], job["album"], job["enabled"]) == (
        "Original artist",
        "Original title",
        None,
        0,
    )
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    assert fake_listenbrainz.methods("lookup")[0].args == (
        "admin-access",
        "Original artist",
        "Original title",
        None,
    )
    assert sent(fake_listenbrainz) == [(0, MBID)]


def test_album_and_artist_hearts_do_not_export_song_loves(sync_service):
    service = sync_service
    document = search(service)["song"][0]
    for field in ("albumId", "artistId"):
        for method in ("star", "unstar"):
            assert (
                body(get(service, method, **{field: document[field]}))[
                    "status"
                ]
                == "ok"
            )
    assert not rows(service, "love_outbox")


@pytest.mark.parametrize("phase", ["record", "schedule"])
def test_outbox_write_failure_rolls_back_favorite_and_download_intent(
    sync_service, monkeypatch, phase
):
    service = sync_service
    services = service[1].state.services
    document = search(service)["song"][0]

    def unavailable(*args):
        raise StorageError("Test storage failure")

    target = (
        services.library.repository.love_intents
        if phase == "record"
        else services.library.repository
    )
    monkeypatch.setattr(target, phase, unavailable)

    async def scenario():
        with pytest.raises(StorageError):
            await services.library.change(
                uid(service), [(document["id"], "song")], True
            )

    run(service, scenario)
    assert not services.library.stars(uid(service))
    assert not rows(service, "save_jobs")
    assert not rows(service, "love_outbox")


def test_failed_audio_reconciliation_preserves_love_intent(
    sync_service, fake_listenbrainz, monkeypatch
):
    service = sync_service
    services = service[1].state.services
    document = search(service)["song"][0]

    async def unavailable():
        raise OSError("Test storage failure")

    monkeypatch.setattr(services.library, "reconcile", unavailable)

    async def scenario():
        with pytest.raises(OSError):
            await services.library.change(
                uid(service), [(document["id"], "song")], True
            )

    run(service, scenario)
    assert services.library.stars(uid(service))
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    assert love(service)["state"] == "sent"


def test_restart_recovers_running_latest_choice_without_reexporting_sent(
    sync_service, fake_listenbrainz
):
    service = sync_service
    services = service[1].state.services
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    assert services.sync.repository.claim_love() is not None
    get(service, "unstar", id=document["id"])
    services.sync.repository.startup()
    job = love(service)
    assert job["state"] == "pending" and job["enabled"] == 0
    fake_listenbrainz.default("lookup", identified())
    love_steps(service)
    services.sync.repository.startup()
    assert services.sync.repository.claim_love() is None
    assert sent(fake_listenbrainz) == [(0, MBID)]


def test_worker_sends_song_loves_and_shutdown_cancels_inflight(
    sync_service, fake_listenbrainz
):
    service = sync_service
    services = service[1].state.services
    # Song loves need no Last.fm application key.
    services.lastfm.api_key = ""
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    started = asyncio.Event()

    async def hang(token, artist, title, album):
        started.set()
        await asyncio.Event().wait()

    fake_listenbrainz.respond("lookup", hang)

    async def scenario():
        services.sync.control(uid(service), "pause")
        services.sync.control(uid(service, "alice"), "pause")
        await services.sync.start()
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert love(service)["state"] == "running"
        finally:
            await services.sync.close()
        assert services.sync.tasks == []

    run(service, scenario)
    services.sync.repository.startup()
    assert love(service)["state"] == "pending"


def test_v15_upgrade_preserves_favorites_without_exporting_history(
    sync_service,
):
    service = sync_service
    document = search(service)["song"][0]
    get(service, "star", id=document["id"])
    database = service[1].state.services.database
    with database.transaction() as connection:
        connection.execute("DROP TABLE love_outbox")
        connection.execute("PRAGMA user_version=15")
    make_accounts(database.path.parent)
    assert not rows(service, "love_outbox")
    assert service[1].state.services.library.stars(uid(service))
    assert len(rows(service, "save_jobs")) == 1
    get(service, "star", id=document["id"])
    assert love(service)["state"] == "pending"


M1, M2 = msid(1), msid(2)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        # A love goes to the recording, then leaves its listen ID.
        ((1, MBID, None, M2), ([(1, "recording_mbid", MBID)], None)),
        (
            (1, MBID, M1, M1),
            ([(1, "recording_mbid", MBID), (0, "recording_msid", M1)], None),
        ),
        # Unidentified: the listen it was sent to, else the checked listen.
        ((1, None, None, M2), ([(1, "recording_msid", M2)], M2)),
        ((1, None, M1, M2), ([(1, "recording_msid", M1)], M1)),
        ((1, None, None, None), None),
        # An unlove clears every ID the love may be on.
        (
            (0, MBID, M1, M1),
            ([(0, "recording_msid", M1), (0, "recording_mbid", MBID)], None),
        ),
        ((0, None, None, M2), ([(0, "recording_msid", M2)], None)),
        ((0, None, M1, M1), ([(0, "recording_msid", M1)], None)),
        ((0, None, None, None), ([], None)),
    ],
)
def test_love_ids_follow_listenbrainz_identification(change, expected):
    assert feedback(*change) == expected

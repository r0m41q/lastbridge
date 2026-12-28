import pytest
from support.catalog import SONG
from support.clock import FakeTime
from support.sync import deliver, rows, run, uid

from lastbridge.features.listen_sync.domain.checks import WAITING, select
from lastbridge.shared.listening import ListenError
from lastbridge.shared.recordings import recording_key

NOW = 1_900_000_000
HOUR = 3600
DAY = 86400
MBID = "22222222-2222-4222-8222-222222222222"


def msid(number=1):
    return f"{number:08d}-1111-4111-8111-111111111111"


@pytest.fixture
def listen_check(sync_service):
    """The sync service with its listen check on a fake clock."""
    clock = FakeTime(NOW)
    sync_service[1].state.services.sync.checks.clock = clock.clock
    return sync_service, clock


def song(service, number):
    return service[1].state.services.catalog.song(
        SONG | {"videoId": f"track{number:06d}", "title": f"Song {number}"}
    )


def played(service, document, at, user="admin", state="sent", target=None):
    """A report of document played at `at`, received a minute later."""
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "INSERT INTO scrobbles(user_id,target,song_id,timestamp,"
            "received,artist,title,album,duration,state) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                uid(service, user),
                target or user + "-lb",
                document["id"],
                at,
                at + 60,
                document["artist"],
                document["title"],
                document["album"],
                document["duration"],
                state,
            ),
        )
    return {
        "artist": document["artist"],
        "title": document["title"],
        "listened_at": at,
    }


def listen(play, number=1, mbid=None, title=None, at=None):
    return {
        "listened_at": play["listened_at"] if at is None else at,
        "recording_msid": msid(number),
        "recording_mbid": mbid,
        "artist": play["artist"],
        "title": play["title"] if title is None else title,
    }


def history(*listens):
    """ListenBrainz's listens endpoint over a fixed listening history."""

    def answer(name, max_ts, count):
        found = [item for item in listens if item["listened_at"] < max_ts]
        found.sort(key=lambda item: item["listened_at"], reverse=True)
        return found[:count]

    return answer


def drain(service, limit=200):
    """Run check steps until nothing is due; the number of steps."""
    done = 0
    while run(service, service[1].state.services.sync.check_one):
        done += 1
        assert done < limit
    return done


def recordings(service):
    return {row["title"]: row for row in rows(service, "listen_recordings")}


def asked(fake_listenbrainz):
    """The play times the check asked ListenBrainz about."""
    return [call.args[1] - 1 for call in fake_listenbrainz.methods("listens")]


def test_unidentified_play_is_recorded_until_fixed_on_listenbrainz(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    play = played(service, song(service, 1), NOW - 2 * HOUR)
    fake_listenbrainz.default("listens", history(listen(play)))
    assert drain(service) == 1
    (call,) = fake_listenbrainz.methods("listens")
    assert call.args == ("admin-lb", play["listened_at"] + 1, 5)
    assert call.priority == "background"
    row = recordings(service)["Song 1"]
    assert (row["recording_msid"], row["recording_mbid"]) == (msid(), None)
    assert (row["target"], row["listened_at"]) == ("admin-lb", NOW - 2 * HOUR)
    assert row["recording_key"] == recording_key(play["artist"], "Song 1")
    assert row["checked"] == NOW
    # The next run is six hours later.
    clock.now += 6 * HOUR - 1
    assert drain(service) == 0
    # The user links the play on listenbrainz.org and selects Check now.
    fake_listenbrainz.default("listens", history(listen(play, mbid=MBID)))
    service[1].state.services.sync.control(uid(service), "check-now")
    assert drain(service) == 1
    row = recordings(service)["Song 1"]
    assert (row["recording_msid"], row["recording_mbid"]) == (msid(), MBID)
    assert len(fake_listenbrainz.methods("listens")) == 2
    # An identified song is not checked again.
    clock.now += 6 * HOUR
    assert drain(service) == 0
    assert len(fake_listenbrainz.methods("listens")) == 2


def test_plays_from_other_apps_are_never_recorded(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    mine = played(service, song(service, 1), NOW - 3 * HOUR)
    at = mine["listened_at"]
    missing = played(service, song(service, 8), NOW - 4 * HOUR)
    fake_listenbrainz.default(
        "listens",
        history(
            listen(mine, 2, title="Played in another app", at=at - 200),
            listen(mine, 3, title="Same second, another app"),
            listen(mine, 4, title="SONG 1"),
            listen(mine, 5, title="Played later in another app", at=at + 99),
            # Another app's play of a song whose own play is missing.
            listen(missing, 6, at=missing["listened_at"] - 100),
        ),
    )
    # lbbridge reports that were never sent are not checked either.
    played(service, song(service, 6), NOW - 3 * HOUR, state="failed")
    played(service, song(service, 7), NOW - 3 * HOUR, target="admin-fm")
    assert drain(service) == 2
    assert asked(fake_listenbrainz) == [missing["listened_at"], at]
    assert sorted(recordings(service)) == ["Song 1", "Song 8"]
    assert recordings(service)["Song 1"]["recording_msid"] == msid(4)
    assert recordings(service)["Song 8"]["recording_msid"] is None


def test_play_missing_from_listenbrainz_waits_for_a_newer_play(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    document = song(service, 1)
    first = played(service, document, NOW - 3 * HOUR)
    assert drain(service) == 1
    row = recordings(service)["Song 1"]
    assert row["recording_msid"] is None and row["recording_mbid"] is None
    assert row["listened_at"] == first["listened_at"]
    clock.now += 6 * HOUR
    assert drain(service) == 0
    assert asked(fake_listenbrainz) == [first["listened_at"]]
    second = played(service, document, clock.now - 2 * HOUR)
    fake_listenbrainz.default("listens", history(listen(second)))
    clock.now += 6 * HOUR
    assert drain(service) == 1
    assert asked(fake_listenbrainz) == [
        first["listened_at"],
        second["listened_at"],
    ]
    row = recordings(service)["Song 1"]
    assert (row["recording_msid"], row["listened_at"]) == (
        msid(),
        second["listened_at"],
    )


def test_recheck_that_misses_its_play_keeps_the_listen_id(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    document = song(service, 1)
    first = played(service, document, NOW - 3 * HOUR)
    fake_listenbrainz.default("listens", history(listen(first)))
    assert drain(service) == 1
    # A newer play is missing, perhaps deleted on listenbrainz.org.
    played(service, document, NOW - 2 * HOUR)
    fake_listenbrainz.default("listens", history())
    clock.now += 6 * HOUR
    assert drain(service) == 1
    row = recordings(service)["Song 1"]
    assert (row["recording_msid"], row["listened_at"]) == (
        msid(),
        first["listened_at"],
    )
    assert row["checked"] == NOW + 6 * HOUR


def test_each_run_checks_fifty_new_songs_and_twenty_rechecks(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    database = service[1].state.services.database
    fresh = [
        played(service, song(service, n), NOW - 10 * HOUR + n * 60)
        for n in range(60)
    ]
    unidentified = [
        played(service, song(service, 100 + n), NOW - 20 * HOUR + n * 60)
        for n in range(25)
    ]
    with database.transaction() as connection:
        for n, play in enumerate(unidentified):
            connection.execute(
                "INSERT INTO listen_recordings VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    uid(service),
                    "admin-lb",
                    recording_key(play["artist"], play["title"]),
                    play["artist"],
                    play["title"],
                    play["listened_at"],
                    msid(n),
                    None,
                    NOW - 10 * HOUR + n,
                ),
            )
    fake_listenbrainz.default(
        "listens",
        history(*(listen(play, n) for n, play in enumerate(unidentified))),
    )
    assert drain(service) == 70
    times = [play["listened_at"] for play in fresh]
    rechecked = [play["listened_at"] for play in unidentified]
    # Oldest new songs first, then least recently checked unidentified.
    assert asked(fake_listenbrainz) == times[:50] + rechecked[:20]
    clock.now += 6 * HOUR
    assert drain(service) == 30
    second = asked(fake_listenbrainz)[70:]
    assert second[:10] == times[50:]
    assert second[10:15] == rechecked[20:]
    assert set(second[15:]) < set(rechecked[:20])
    # Songs not found on ListenBrainz wait for a newer play.
    assert not set(second) & set(times[:50])


def test_scheduled_runs_skip_inactive_users_but_check_now_does_not(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    old = played(service, song(service, 1), NOW - 8 * DAY, user="alice")
    assert drain(service) == 0
    service[1].state.services.sync.control(uid(service, "alice"), "check-now")
    assert drain(service) == 1
    (call,) = fake_listenbrainz.methods("listens")
    assert call.args[:2] == ("alice-lb", old["listened_at"] + 1)
    # A play within the inactivity window makes the user active again.
    played(service, song(service, 2), NOW - 2 * HOUR, user="alice")
    clock.now += 6 * HOUR
    assert drain(service) == 1
    assert len(fake_listenbrainz.methods("listens")) == 2


def test_unreachable_listenbrainz_stops_the_run_until_the_next(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    for n in range(3):
        played(service, song(service, n), NOW - 3 * HOUR + n)
    fake_listenbrainz.respond("listens", ListenError("pending", 503))
    assert drain(service) == 1
    assert len(fake_listenbrainz.methods("listens")) == 1
    assert not rows(service, "listen_recordings")
    clock.now += 6 * HOUR
    assert drain(service) == 3
    assert len(rows(service, "listen_recordings")) == 3


def test_run_records_nothing_after_the_user_links_another_account(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    for n in range(2):
        played(service, song(service, n), NOW - 3 * HOUR + n)
    sync = service[1].state.services.sync
    assert run(service, sync.check_one)
    assert list(recordings(service)) == ["Song 0"]
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='someone-else' WHERE id=?",
            (uid(service),),
        )
    assert drain(service) == 1
    assert len(fake_listenbrainz.methods("listens")) == 1
    assert list(recordings(service)) == ["Song 0"]


def waiting(service, document):
    """A love of document waiting for a play to reach ListenBrainz."""
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "INSERT INTO love_outbox(user_id,target,recording_key,artist,"
            "title,enabled,state,updated,error) "
            "VALUES(?,?,?,?,?,1,'blocked',?,?)",
            (
                uid(service),
                "admin-lb",
                recording_key(document["artist"], document["title"]),
                document["artist"],
                document["title"],
                NOW,
                WAITING,
            ),
        )


def test_waiting_love_gets_its_play_checked_after_two_and_ten_minutes(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    document = song(service, 1)
    waiting(service, document)
    play = played(service, document, NOW - 300, state="pending")
    deliver(service)
    assert rows(service)[0]["state"] == "sent"
    clock.now = NOW + 119
    assert drain(service) == 0
    clock.now = NOW + 120
    assert drain(service) == 1
    assert asked(fake_listenbrainz) == [play["listened_at"]]
    # Not there yet: the regular run checks it after an hour.
    assert not rows(service, "listen_recordings")
    fake_listenbrainz.default("listens", history(listen(play)))
    clock.now = NOW + 599
    assert drain(service) == 0
    clock.now = NOW + 600
    assert drain(service) == 1
    assert asked(fake_listenbrainz) == [play["listened_at"]] * 2
    assert recordings(service)["Song 1"]["recording_msid"] == msid()


def test_follow_up_stops_once_the_play_is_found(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    document = song(service, 1)
    waiting(service, document)
    play = played(service, document, NOW - 300, state="pending")
    fake_listenbrainz.default("listens", history(listen(play)))
    deliver(service)
    clock.now = NOW + 120
    drain(service)
    clock.now = NOW + 600
    drain(service)
    assert asked(fake_listenbrainz) == [play["listened_at"]]
    assert recordings(service)["Song 1"]["recording_msid"] == msid()


def test_sent_play_without_a_waiting_love_waits_for_the_regular_run(
    listen_check, fake_listenbrainz
):
    service, clock = listen_check
    document = song(service, 1)
    with service[1].state.services.database.transaction() as connection:
        # Blocked for another reason, not waiting for a play.
        connection.execute(
            "INSERT INTO love_outbox(user_id,target,recording_key,artist,"
            "title,enabled,state,updated,error) "
            "VALUES(?,?,?,?,?,1,'blocked',?,'Relink first.')",
            (
                uid(service),
                "admin-lb",
                recording_key(document["artist"], document["title"]),
                document["artist"],
                document["title"],
                NOW,
            ),
        )
    played(service, document, NOW - 300, state="pending")
    deliver(service)
    clock.now = NOW + 600
    assert drain(service) == 0
    assert not fake_listenbrainz.methods("listens")


def test_selection_merges_spellings_of_one_song():
    plays = [
        {"artist": "Daft Punk", "title": "One More Time", "listened_at": 10},
        {
            "artist": "daft punk",
            "title": "One More Time (feat. Romanthony)",
            "listened_at": 20,
        },
        {"artist": "Daft Punk", "title": "Aerodynamic", "listened_at": 5},
    ]
    fresh, rechecks = select(plays, [])
    assert [(play["title"], play["listened_at"]) for play in fresh] == [
        ("Aerodynamic", 5),
        ("One More Time (feat. Romanthony)", 20),
    ]
    assert rechecks == []

"""Listen-check fixture and helpers shared by the listen_sync tests.

Times are fake: the check runs on a FakeTime clock set to NOW, and reports
are written straight to the queue with their own play and receipt times.
"""

import pytest

from lastbridge.features.listen_sync.domain.loves import WAITING
from lastbridge.shared.recordings import recording_key
from support.catalog import SONG
from support.clock import FakeTime
from support.sync import rows, run, uid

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

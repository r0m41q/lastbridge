"""Upgrading a Last.fm database: migration 28 and the upgrade scenarios."""

import json
import sqlite3
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi.testclient import TestClient
from support.accounts import PASSWORD, login
from support.application import make_app
from support.catalog import SONG, body, get, search
from support.listenbrainz import FakeListenBrainz
from support.sync import deliver, import_steps, loves, report, tokens, uid

from lbbridge.config import Settings
from lbbridge.platform.migrations import migrate
from lbbridge.providers.metabrainz.oauth import Malformed, username
from lbbridge.shared.identity import DATABASE_FILE, ID_PREFIX
from lbbridge.shared.recordings import recording_key

RETIRED = "Last.fm was retired; not sent."
# The account names stored before the upgrade, as typed and as rows had them.
OLD_ADMIN, OLD_ALICE = "OldFM-Admin", "OldFM-Alice"
ADMIN_TARGET, ALICE_TARGET = OLD_ADMIN.casefold(), OLD_ALICE.casefold()
OLD_SESSION = "sealed-old-session"
TRACK = (SONG["artists"][0]["name"], SONG["title"])
KEY = recording_key(*TRACK)
STATES = ("sent", "ignored", "uncertain", "pending", "failed", "blocked")


def columns(connection, table):
    return {
        row[1] for row in connection.execute(f"PRAGMA table_info({table})")
    }


def select(database, query, *values):
    with database.connection() as connection:
        return [dict(row) for row in connection.execute(query, values)]


def owned(database, table, user_id):
    return select(
        database,
        f"SELECT * FROM {table} WHERE user_id=? ORDER BY rowid",
        user_id,
    )


def dump(settings):
    connection = sqlite3.connect(settings.data_dir / DATABASE_FILE)
    try:
        return "\n".join(connection.iterdump())
    finally:
        connection.close()


def add_report(connection, user_id, target, song, timestamp, state):
    connection.execute(
        "INSERT INTO scrobbles(user_id,target,song_id,timestamp,received,"
        "artist,title,album,duration,state,error) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            user_id,
            target,
            song,
            timestamp,
            timestamp,
            *TRACK,
            "RAM",
            337,
            state,
            None if state in ("sent", "pending") else "Last.fm said no",
        ),
    )


def add_love_rows(connection, user_id, target, song):
    connection.execute(
        "INSERT INTO love_outbox(user_id,target,recording_key,artist,title,"
        "enabled,updated) VALUES(?,?,?,?,?,1,0)",
        (user_id, target, target + "-love", *TRACK),
    )
    connection.execute(
        "INSERT INTO loved_items(user_id,target,recording_key,artist,title,"
        "state,song_id) VALUES(?,?,?,?,?,'matched',?)",
        (user_id, target, target + "-loved", *TRACK, song),
    )


def add_account_rows(connection, user_id, target, song):
    """The rows a linked account has one of."""
    connection.execute(
        "INSERT INTO love_imports(user_id,target,state) "
        "VALUES(?,?,'complete')",
        (user_id, target),
    )
    snapshot = {"comfort": [song], "discover": [song], "daily-jams": [song]}
    connection.execute(
        "INSERT INTO mixes(user_id,target,created,snapshot) VALUES(?,?,1,?)",
        (user_id, target, json.dumps(snapshot)),
    )
    connection.execute(
        "INSERT INTO radio VALUES(?,?,?,?,1,1)",
        (user_id, target, song, json.dumps([song])),
    )


def add_import(connection, item_id, owner, source, title, song, ready=1):
    entry = {
        "position": 1,
        "source_key": "one",
        "title": TRACK[1],
        "artist": TRACK[0],
        "song_id": song,
    }
    connection.execute(
        "INSERT INTO playlist_imports(id,owner_id,source,shared,ready,title,"
        "entries,created,updated,next_attempt) VALUES(?,?,?,0,?,?,?,1,1,0)",
        (item_id, owner, source, ready, title, json.dumps([entry])),
    )


def version_27(database):
    """Give a database back what version 27 still had for Last.fm."""
    with database.transaction() as connection:
        present = columns(connection, "users")
        for name in ("lastfm_name", "lastfm_secret"):
            if name not in present:
                connection.execute(f"ALTER TABLE users ADD COLUMN {name} TEXT")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS used_link_tokens "
            "(token_hash TEXT PRIMARY KEY)"
        )
        connection.execute("PRAGMA user_version=27")


def build(client, app):
    """A version-27 database: admin linked to Last.fm only, and alice with
    a ListenBrainz link made before the last migration (development)."""
    services = app.state.services
    client.portal.call(services.radio.close)
    keys = {}
    for index, name in enumerate(("admin", "alice")):
        services.accounts.create_user(name, PASSWORD, bootstrap=index == 0)
        user = services.accounts.user(name)
        keys[name] = services.accounts.rotate_client_secret(user["id"])
    database = services.database
    with database.transaction() as connection:
        connection.execute("UPDATE users SET link_status='linked'")
    service = client, app, services.catalog.provider, keys
    song = search(service)["song"][0]["id"]
    # The user removes the song from the library, then keeps a playlist.
    for method in ("star", "unstar"):
        assert body(get(service, method, id=song))["status"] == "ok"
    playlist = body(get(service, "createPlaylist", name="Mine", songId=song))
    admin, alice = uid(service), uid(service, "alice")
    version_27(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE users SET lastfm_name=?,lastfm_secret=? WHERE id=?",
            (OLD_ADMIN, OLD_SESSION, admin),
        )
        connection.execute(
            "UPDATE users SET lastfm_name=?,lastfm_secret=?,"
            "listenbrainz_name='Alice-LB',listenbrainz_tokens=? WHERE id=?",
            (OLD_ALICE, OLD_SESSION, tokens(app, "alice"), alice),
        )
        for index, state in enumerate(STATES):
            add_report(
                connection, admin, ADMIN_TARGET, song, 1000 + index, state
            )
        # An earlier account reported the same play: both rows must stay.
        earlier = ADMIN_TARGET + "-2"
        add_report(connection, admin, earlier, song, 1000, "sent")
        add_report(connection, alice, ALICE_TARGET, song, 2000, "pending")
        add_report(connection, alice, "alice-lb", song, 2001, "pending")
        add_love_rows(connection, admin, ADMIN_TARGET, song)
        add_love_rows(connection, alice, ALICE_TARGET, song)
        add_love_rows(connection, alice, "alice-lb", song)
        add_account_rows(connection, admin, ADMIN_TARGET, song)
        add_account_rows(connection, alice, "alice-lb", song)
        connection.execute(
            "INSERT INTO listen_recordings(user_id,target,recording_key,"
            "artist,title,listened_at,checked) VALUES(?,'alice-lb',?,?,?,1,1)",
            (alice, KEY, *TRACK),
        )
        connection.execute(
            "INSERT OR IGNORE INTO love_removals VALUES(?,?)", (admin, KEY)
        )
        connection.execute(
            "INSERT INTO recording_review_undo VALUES(?,'token',?,9e9)",
            (admin, json.dumps({"account": [{"lastfm_name": OLD_ADMIN}]})),
        )
        add_import(
            connection,
            "y-fm",
            admin,
            f"lastfm:{OLD_ADMIN}:1",
            "Old FM import",
            song,
        )
        add_import(
            connection,
            "y-fm-draft",
            admin,
            f"lastfm:{OLD_ADMIN}:2",
            "Old FM draft",
            song,
            ready=0,
        )
        add_import(
            connection,
            "y-fm-alice",
            alice,
            f"lastfm:{OLD_ALICE}:3",
            "Old FM of alice",
            song,
        )
        add_import(
            connection,
            "y-youtube",
            admin,
            "PL_test_playlist123",
            "Kept YouTube import",
            song,
        )
        connection.execute("INSERT INTO used_link_tokens VALUES('used')")
    before = {
        table: {user: owned(database, table, user) for user in (admin, alice)}
        for table in (
            "scrobbles",
            "love_outbox",
            "loved_items",
            "love_imports",
            "mixes",
            "radio",
            "listen_recordings",
            "favorite_removals",
            "love_removals",
        )
    }
    return keys, {
        "admin": admin,
        "alice": alice,
        "song": song,
        "playlist": playlist["playlist"],
        "rows": before,
    }


@pytest.fixture
def upgraded(tmp_path, fake_listenbrainz, fake_metabrainz):
    """The service after starting the new version on a version-27 database,
    and what that database held before."""
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        public_url="http://testserver",
    )
    old = make_app(settings, fake_metabrainz, FakeListenBrainz())
    with TestClient(old) as client:
        keys, before = build(client, old)
    app = make_app(settings, fake_metabrainz, fake_listenbrainz)
    with TestClient(app) as client:
        client.portal.call(app.state.services.radio.close)
        service = client, app, app.state.services.catalog.provider, keys
        yield service, before | {"settings": settings}


def link(service, name, account):
    """What linking ListenBrainz on the account page leaves behind."""
    services = service[1].state.services
    with services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name=?,listenbrainz_tokens=?,"
            "link_status='linked' WHERE username=?",
            (account, tokens(service[1], name), name),
        )
    services.sync.linked(uid(service, name))


def test_unsent_reports_are_blocked_and_sent_ones_are_kept(upgraded):
    service, before = upgraded
    database = service[1].state.services.database
    admin = before["admin"]
    old = before["rows"]["scrobbles"][admin]
    new = owned(database, "scrobbles", admin)
    assert [row["state"] for row in new] == [
        "sent",
        "ignored",
        "uncertain",
        "blocked",
        "blocked",
        "blocked",
        "sent",
    ]
    assert [row["error"] for row in new[3:6]] == [RETIRED] * 3
    # No ListenBrainz account can have the name they carry now.
    for row in new:
        with pytest.raises(Malformed):
            username(row["target"])
    # Sent reports keep everything but the old account's name.
    for old_row, new_row in zip(old[:3], new[:3], strict=True):
        assert new_row | {"target": old_row["target"]} == old_row
    for old_row, new_row in zip(old, new, strict=True):
        for key in ("id", "song_id", "timestamp", "artist", "title"):
            assert new_row[key] == old_row[key]


def test_every_last_fm_name_key_and_link_is_removed(upgraded):
    service, before = upgraded
    database = service[1].state.services.database
    content = dump(before["settings"]).casefold()
    for old in (ADMIN_TARGET, ALICE_TARGET, OLD_SESSION):
        assert old not in content
    with database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 28
        assert not {"lastfm_name", "lastfm_secret"} & columns(
            connection, "users"
        )
        assert not columns(connection, "used_link_tokens")
        assert (
            connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        )
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    status = {
        row["username"]: row["link_status"]
        for row in select(database, "SELECT * FROM users")
    }
    assert status == {"admin": "unlinked", "alice": "linked"}
    assert not select(database, "SELECT * FROM recording_review_undo")
    admin = before["admin"]
    for table in ("love_outbox", "loved_items", "love_imports", "mixes"):
        assert not owned(database, table, admin), table
    assert not owned(database, "radio", admin)
    assert [
        row["id"]
        for row in select(database, "SELECT id FROM playlist_imports")
    ] == ["y-youtube"]


def test_removal_choices_and_listenbrainz_rows_survive(upgraded):
    service, before = upgraded
    database = service[1].state.services.database
    admin, alice, song = before["admin"], before["alice"], before["song"]
    for table in ("favorite_removals", "love_removals"):
        assert before["rows"][table][admin], table
        assert owned(database, table, admin) == before["rows"][table][admin]
    for table in ("love_outbox", "loved_items", "love_imports", "scrobbles"):
        kept = [
            row
            for row in before["rows"][table][alice]
            if row["target"] == "alice-lb"
        ]
        assert kept, table
        assert [
            row
            for row in owned(database, table, alice)
            if row["target"] == "alice-lb"
        ] == kept, table
    for table in ("radio", "listen_recordings"):
        assert owned(database, table, alice) == before["rows"][table][alice]
    [mix] = owned(database, "mixes", alice)
    assert json.loads(mix["snapshot"]) == {"daily-jams": [song]}


def test_a_second_run_changes_nothing(upgraded):
    service, before = upgraded
    services = service[1].state.services
    content = dump(before["settings"])
    with services.database.transaction() as connection:
        connection.execute("PRAGMA user_version=27")
    migrate(services.database, services.credentials)
    assert dump(before["settings"]) == content


def test_last_fm_user_must_link_listenbrainz(upgraded):
    service, _ = upgraded
    client = service[0]
    login(client, "admin")
    page = client.get("/")
    assert "Link ListenBrainz" in page.text
    assert OLD_ADMIN.casefold() not in page.text.casefold()
    response = body(get(service, "ping"))
    assert response["error"]["code"] == 50


def test_old_reports_are_never_sent_even_under_the_same_name(
    upgraded, fake_listenbrainz
):
    service, before = upgraded
    services = service[1].state.services
    admin = before["admin"]
    # Many people use one username on both services.
    link(service, "admin", OLD_ADMIN)
    deliver(service, 8)
    services.sync.control(admin, "retry-scrobbles")
    services.sync.control(admin, "retry-uncertain")
    deliver(service, 8)

    def sent():
        calls = fake_listenbrainz.methods("submit_listen")
        return [call.args[1]["listened_at"] for call in calls]

    # Only alice's report made for the current ListenBrainz account.
    assert sent() == [2001]
    # Play history still counts them.
    song = body(get(service, "getSong", id=before["song"]))["song"]
    assert song["playCount"] == len(STATES)  # One play per time.
    assert song["played"].startswith("1970-01-01T00:16:45")
    # Delivery itself works: a new play is sent.
    assert body(report(service))["status"] == "ok"
    deliver(service)
    assert len(sent()) == 2


def test_song_removed_before_the_upgrade_is_not_imported(
    upgraded, fake_listenbrainz
):
    service, before = upgraded
    services = service[1].state.services
    admin = before["admin"]
    services.sync.control(before["alice"], "pause")
    link(service, "admin", "admin-lb")
    fake_listenbrainz.default("loves", loves([TRACK]))
    import_steps(service, 3)
    job, counts, _, _ = services.sync.snapshot(admin)
    assert job["state"] == "complete" and counts == {"skipped": 1}
    assert services.library.stars(admin) == {}


def test_old_mix_and_last_fm_import_are_gone(upgraded):
    service, before = upgraded
    link(service, "admin", "admin-lb")
    old_id = (
        "p"
        + uuid5(
            NAMESPACE_URL, f"{ID_PREFIX}mix:{before['admin']}:discover"
        ).hex
    )
    unknown = body(get(service, "getPlaylist", id="p" + "0" * 32))["error"]
    assert body(get(service, "getPlaylist", id=old_id))["error"] == unknown
    listed = body(get(service, "getPlaylists"))["playlists"]["playlist"]
    names = {item["name"] for item in listed}
    assert {"Mine", "Kept YouTube import", "Daily Jams"} <= names
    assert not {"Old FM import", "Discover", "Comfort"} & names
    client = service[0]
    login(client, "admin")
    page = client.get("/playlists").text
    assert "Kept YouTube import" in page
    assert "Old FM" not in page
    kept = body(get(service, "getPlaylist", id=before["playlist"]["id"]))
    # Its songs show the play history, so compare which songs they are.
    for key in ("name", "created", "changed"):
        assert kept["playlist"][key] == before["playlist"][key]
    assert [s["id"] for s in kept["playlist"]["entry"]] == [before["song"]]

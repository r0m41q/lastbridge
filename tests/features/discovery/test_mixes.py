import asyncio
import re
import time
from uuid import NAMESPACE_URL, uuid5
from xml.etree.ElementTree import fromstring

from support.accounts import csrf, drop_playlist_tables, login
from support.build_accounts import make_accounts
from support.build_mixes import make_mixes
from support.catalog import body, get
from support.mixes import (
    mix,
    pair,
    playlists,
    refresh,
    source,
    step,
    titles,
    tracks,
)
from support.sync import rows, run, uid

from lbbridge.shared.identity import ID_PREFIX
from lbbridge.shared.listening import ListenError
from lbbridge.shared.recordings import recording_key

NAMES = [
    "Daily Jams",
    "Weekly Jams",
    "Weekly Exploration",
    "Recommended for You",
    "Similar Artists Radio",
    "From Listeners Like You",
    "Fresh Releases",
    "Loved Tracks",
]
KINDS = [
    "daily-jams",
    "weekly-jams",
    "weekly-exploration",
    "recommended",
    "similar-artists",
    "similar-listeners",
    "fresh-releases",
    "loved",
]


def played(service, song):
    get(
        service,
        "scrobble",
        id=song["id"],
        time=int((time.time() - 180) * 1000),
    )


def status(service, name="admin"):
    return service[1].state.services.mixes.status(uid(service, name))


def test_linked_user_has_eight_read_only_mixes(mix_service):
    service, _ = mix_service
    listed = playlists(service)
    assert [p["name"] for p in listed] == NAMES
    user_id = uid(service)
    for item, kind in zip(listed, KINDS, strict=True):
        identity = uuid5(NAMESPACE_URL, f"{ID_PREFIX}mix:{user_id}:{kind}")
        assert item["id"] == "p" + identity.hex
        assert item["owner"] == "admin" and item["songCount"] == 0
        assert item["public"] is False and item["readonly"] is True
        # Each description says where its songs come from.
        assert "ListenBrainz" in item["comment"]
        assert item["comment"].endswith("Server-managed; read only.")


def test_newer_jams_replace_the_songs_under_the_same_id(mix_service):
    service, offer = mix_service
    services = service[1].state.services
    offer.jams("weekly-jams", [pair(2), pair(1)])
    refresh(service)
    assert titles(service, "Weekly Jams") == ["Track 2", "Track 1"]
    saved = mix(service, "Weekly Jams")["id"]
    offer.jams("weekly-jams", [pair(3), pair(1), pair(4)])
    refresh(service)
    entries = body(get(service, "getPlaylist", id=saved))["playlist"]["entry"]
    assert [s["title"] for s in entries] == ["Track 3", "Track 1", "Track 4"]
    # A restart serves the same playlists.
    restarted = make_accounts(services.database.path.parent)
    mixes = make_mixes(
        restarted,
        services.catalog,
        services.library,
        services.mixes.filler.listens,
        services.listen_auth,
    )
    assert mixes.playlists(restarted.user("admin")) == playlists(service)


def test_empty_jams_say_listenbrainz_needs_more_history(mix_service):
    service, offer = mix_service
    refresh(service)
    daily = mix(service, "Daily Jams")
    assert daily["songCount"] == 0 and tracks(service, "Daily Jams") == []
    assert "enough of your listening history" in daily["comment"]
    assert "history" not in mix(service, "Recommended for You")["comment"]
    offer.jams("daily-jams", [pair(1)])
    refresh(service)
    assert "history" not in mix(service, "Daily Jams")["comment"]
    weekly = mix(service, "Weekly Jams")
    assert "enough of your listening history" in weekly["comment"]
    # A playlist whose songs cannot be found is another matter.
    offer.jams("weekly-jams", [("Test Artist", "Nowhere")])
    refresh(service)
    weekly = mix(service, "Weekly Jams")
    assert weekly["songCount"] == 0 and "history" not in weekly["comment"]


TROI = "https://listenbrainz.org/user/troi-bot/"


def test_only_an_empty_daily_jams_says_to_follow_troi_bot(mix_service):
    service, offer = mix_service
    refresh(service)
    assert f"troi-bot ({TROI})" in mix(service, "Daily Jams")["comment"]
    assert "troi-bot" not in mix(service, "Weekly Jams")["comment"]
    offer.jams("daily-jams", [pair(1)])
    refresh(service)
    assert "troi-bot" not in mix(service, "Daily Jams")["comment"]


def test_mixes_page_explains_empty_jams_and_links_troi_bot(mix_service):
    service, offer = mix_service
    client, app = service[:2]
    login(client)
    refresh(service)
    page = client.get("/mixes").text
    assert page.count("enough of your listening history") == 3
    assert f'<a href="{TROI}" rel="noreferrer">troi-bot</a>' in page
    for kind in KINDS[:3]:
        offer.jams(kind, [pair(1)])
    refresh(service)
    page = client.get("/mixes").text
    assert "enough of your listening history" not in page
    assert "troi-bot" not in page
    # Without a link there is nothing to explain yet.
    with app.state.services.database.transaction() as connection:
        connection.execute("DELETE FROM mixes")
    assert "troi-bot" not in client.get("/mixes").text


def test_each_discovery_mix_takes_new_songs_from_its_source(mix_service):
    service, offer = mix_service
    services = service[1].state.services
    # Track 5 was played here; Track 6 is in the ListenBrainz all-time top.
    played(service, services.catalog.song(source(5)))
    offer.heard = [pair(6)]
    offer.recommended([pair(5), pair(1), pair(6)])
    offer.similar_artists([pair(6), pair(2), pair(5)])
    offer.similar_listeners([pair(5), pair(3)])
    offer.releases([("Daft Punk & friends", "RAM")])
    refresh(service)
    assert titles(service, "Recommended for You") == ["Track 1"]
    assert titles(service, "Similar Artists Radio") == ["Track 2"]
    assert titles(service, "From Listeners Like You") == ["Track 3"]
    assert titles(service, "Fresh Releases") == [
        "Instant Crush <studio>",
        "Other",
    ]
    assert titles(service, "Daily Jams") == []
    assert not rows(service, "save_jobs") and not rows(service, "favorites")


def test_loves_removals_and_plays_change_the_mixes_at_once(mix_service):
    service, offer = mix_service
    services = service[1].state.services
    song = services.catalog.song(source(3))
    get(service, "star", id=song["id"])
    with services.database.transaction() as connection:
        connection.execute(
            "INSERT INTO "
            "loved_items(user_id,target,recording_key,artist,title,state,"
            "song_id) VALUES(?,?,?,?,?,'matched',?)",
            (
                uid(service),
                "admin-lb",
                recording_key(*pair(3)),
                *pair(3),
                song["id"],
            ),
        )
    offer.recommended([pair(3), pair(4)])
    offer.jams("daily-jams", [pair(3), pair(1)])
    refresh(service)
    assert titles(service, "Loved Tracks") == ["Track 3"]
    # A loved song is known to discovery mixes, not to jams.
    assert titles(service, "Recommended for You") == ["Track 4"]
    assert titles(service, "Daily Jams") == ["Track 3", "Track 1"]
    get(service, "unstar", id=song["id"])
    assert titles(service, "Loved Tracks") == []
    assert titles(service, "Daily Jams") == ["Track 1"]
    get(service, "star", id=song["id"])
    assert titles(service, "Loved Tracks") == ["Track 3"]
    played(service, services.catalog.song(source(4)))
    assert titles(service, "Recommended for You") == []


def test_removed_songs_leave_every_mix(mix_service):
    service, offer = mix_service
    services = service[1].state.services
    offer.jams("daily-jams", [pair(1), pair(2), pair(3)])
    refresh(service)
    song = services.catalog.song(source(1))
    with services.database.transaction() as connection:
        # A removed favorite names the song, a removed love the recording.
        connection.execute(
            "INSERT INTO favorite_removals(user_id,item_id) VALUES(?,?)",
            (uid(service), song["id"]),
        )
        connection.execute(
            "INSERT INTO love_removals(user_id,recording_key) VALUES(?,?)",
            (uid(service), recording_key(*pair(2))),
        )
    assert titles(service, "Daily Jams") == ["Track 3"]


def test_mixes_are_private_to_their_user(mix_service):
    service, offer = mix_service
    offer.jams("daily-jams", [pair(1)], name="admin-lb")
    refresh(service)
    mine = playlists(service)
    alice = playlists(service, apiKey=service[3]["alice"])
    assert titles(service, "Daily Jams") == ["Track 1"]
    assert all(p["songCount"] == 0 for p in alice)
    assert not {p["id"] for p in mine} & {p["id"] for p in alice}
    foreign = get(
        service,
        "getPlaylist",
        id=mine[0]["id"],
        apiKey=service[3]["alice"],
    )
    assert body(foreign)["error"]["code"] == 70
    other = get(service, "getPlaylists", username="alice")
    assert body(other)["error"]["code"] == 50


def test_json_form_xml_metadata_and_read_only(mix_service):
    service, offer = mix_service
    offer.jams("daily-jams", [pair(1), pair(2)])
    refresh(service)
    item = mix(service, "Daily Jams")
    response = service[0].post(
        "/rest/getPlaylist.view",
        data={
            "apiKey": service[3]["admin"],
            "v": "1.16.1",
            "c": "test",
            "id": item["id"],
        },
    )
    root = fromstring(response.content)
    playlist = root.find("{*}playlist")
    assert playlist.attrib["public"] == "false"
    entries = playlist.findall("{*}entry")
    assert len(entries) == 2
    assert int(playlist.attrib["duration"]) == sum(
        int(s.attrib["duration"]) for s in entries
    )
    assert all(
        s.attrib["contentType"] == "application/octet-stream" for s in entries
    )
    for method in ("createPlaylist", "updatePlaylist", "deletePlaylist"):
        key = "id" if method == "deletePlaylist" else "playlistId"
        response = get(service, method, **{key: item["id"]})
        assert body(response)["error"]["code"] == 50
    assert body(get(service, "getPlaylist"))["error"]["code"] == 10


def test_filling_mix_moves_its_changed_date(mix_service, mix_clock):
    service, offer = mix_service
    missing = ("Test Artist", "Nowhere")
    offer.jams("daily-jams", [pair(1), missing, pair(2)], name="admin-lb")
    before = mix(service, "Daily Jams")["changed"]
    mix_clock[0] += 3600
    step(service)
    first = mix(service, "Daily Jams")
    assert first["songCount"] == 1 and first["changed"] > before
    # A client can trust the date: nothing new, so it does not move.
    mix_clock[0] += 3600
    step(service)
    assert mix(service, "Daily Jams")["changed"] == first["changed"]
    assert mix(service, "Weekly Jams")["changed"] == before


def test_unavailable_and_ambiguous_songs_are_left_out(
    mix_service, monkeypatch
):
    service, offer = mix_service
    original = service[2].fetch

    async def fetch(payload):
        rows = await original(payload)
        if payload.get("query") == " ".join(pair(3)):
            rows["songs"] += [
                source(5, "Track 3 (Live)"),
                source(6, "Track 3"),
            ]
        if payload.get("query") == " ".join(pair(4)):
            rows["songs"][0]["isAvailable"] = False
        return rows

    monkeypatch.setattr(service[2], "fetch", fetch)
    offer.jams("daily-jams", [pair(3), pair(4), pair(1)])
    refresh(service)
    assert titles(service, "Daily Jams") == ["Track 1"]


def test_listenbrainz_outage_keeps_the_mixes(
    mix_service, fake_listenbrainz, caplog
):
    service, offer = mix_service
    offer.jams("daily-jams", [pair(1)])
    refresh(service)
    saved, listed = status(service), tracks(service, "Daily Jams")
    for method in ("created_for", "top_recordings"):
        fake_listenbrainz.default(method, ListenError("pending"))
    refresh(service)
    after = status(service)
    assert after["snapshot"] == saved["snapshot"]
    assert after["profile"] == saved["profile"]
    assert after["next_attempt"] > time.time() + 290 and after["error"]
    assert tracks(service, "Daily Jams") == listed
    assert "admin-access" not in caplog.text


def test_relink_user_keeps_their_last_mixes_without_refreshes(
    mix_service, fake_listenbrainz
):
    service, offer = mix_service
    offer.jams("daily-jams", [pair(1)])
    refresh(service)
    listed = tracks(service, "Daily Jams")

    def reads():
        calls = fake_listenbrainz.methods("created_for")
        return [c.args for c in calls].count(("admin-lb",))

    before = reads()
    service[1].state.services.accounts.mark_relink(uid(service))
    refresh(service)
    assert reads() == before
    assert tracks(service, "Daily Jams") == listed


def test_linking_another_account_starts_the_mixes_afresh(mix_service):
    service, offer = mix_service
    services = service[1].state.services
    offer.jams("daily-jams", [pair(1), pair(2)], name="admin-lb")
    offer.jams("daily-jams", [pair(3)], name="New-LB")
    step(service)
    assert titles(service, "Daily Jams") == ["Track 1"]
    listed = [p["id"] for p in playlists(service)]
    with services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='New-LB' WHERE id=?",
            (uid(service),),
        )
    assert status(service) is None
    services.mixes.linked(uid(service))
    assert all(p["songCount"] == 0 for p in playlists(service))
    refresh(service)
    # Nothing of the old account's running refresh remains.
    assert titles(service, "Daily Jams") == ["Track 3"]
    assert status(service)["target"] == "new-lb"
    assert [p["id"] for p in playlists(service)] == listed


def test_browser_page_shows_the_mixes_and_refreshes_with_csrf(mix_service):
    service, _ = mix_service
    client, app = service[:2]
    assert client.get("/mixes", follow_redirects=False).status_code == 303
    login(client)
    view = client.get("/mixes")
    assert view.status_code == 200
    cards = re.findall(
        r'mix-art ([a-z-]+)".*?<strong>(.*?)</strong>', view.text, re.S
    )
    assert cards == list(zip(KINDS, NAMES, strict=True))
    assert "alice-lb" not in view.text
    assert (
        client.post("/mixes/refresh", data={"csrf": "bad"}).status_code == 403
    )
    assert (
        client.post(
            "/mixes/refresh",
            data={"csrf": csrf(view)},
            headers={"origin": "https://evil.test"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/mixes/refresh", data={"csrf": csrf(view)}, follow_redirects=False
        ).status_code
        == 303
    )
    assert (
        client.post("/mixes/refresh", data={"csrf": csrf(view)}).status_code
        == 409
    )
    assert status(service, "alice")["requested"] == 0
    app.state.services.accounts.mark_relink(uid(service))
    refused = client.post("/mixes/refresh", data={"csrf": csrf(view)})
    assert refused.status_code == 403
    assert "Link ListenBrainz first" in refused.text


def test_v4_upgrade_preserves_sync_and_saved_state(mix_service):
    service, _ = mix_service
    app = service[1]
    song = app.state.services.catalog.song(source(1))
    get(service, "star", id=song["id"])
    played(service, song)
    before = {
        name: rows(service, name)
        for name in ("favorites", "save_jobs", "scrobbles", "love_imports")
    }
    with app.state.services.database.transaction() as connection:
        drop_playlist_tables(connection)
        connection.execute("DROP TABLE lyrics")
        connection.execute("DROP TABLE radio")
        connection.execute("DROP TABLE media_files")
        connection.execute("DROP TABLE mixes")
        connection.execute("PRAGMA user_version=4")
    migrated = make_accounts(app.state.services.database.path.parent)
    for name, expected in before.items():
        assert rows(service, name) == expected
    assert (
        migrated.client_user({"apiKey": service[3]["admin"]})["username"]
        == "admin"
    )
    with migrated.repository.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 28
        assert (
            connection.execute("SELECT count(*) FROM mixes").fetchone()[0] == 0
        )


def test_interrupted_refresh_recovers_on_restart_without_losing_snapshot(
    mix_service,
):
    service, offer = mix_service
    mixes = service[1].state.services.mixes
    offer.jams("daily-jams", [pair(1), pair(2)], name="admin-lb")
    step(service)
    old = status(service)
    assert old["running"] == 1
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE mixes SET next_attempt=? WHERE user_id!=?",
            (time.time() + 86400, uid(service)),
        )

    async def restart():
        await mixes.start()
        after = status(service)
        assert after["snapshot"] == old["snapshot"]
        assert after["profile"] == old["profile"]
        assert not after["running"] and after["error"]
        assert after["next_attempt"] > time.time() + 50
        await mixes.close()

    run(service, restart)


def test_actual_worker_wakes_and_generated_track_plays(mix_service):
    service, offer = mix_service
    mixes = service[1].state.services.mixes
    offer.jams("daily-jams", [pair(1)])
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE mixes SET next_attempt=?", (time.time() + 86400,)
        )

    async def scenario():
        await mixes.start()
        mixes.request(uid(service))
        for _ in range(400):
            if mixes.status(uid(service))["updated"]:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Mix worker did not publish")
        await mixes.close()

    run(service, scenario)
    song = tracks(service, "Daily Jams")[0]
    response = get(service, "stream", id=song["id"])
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/")
    assert response.content
    assert not rows(service, "favorites") and not rows(service, "save_jobs")

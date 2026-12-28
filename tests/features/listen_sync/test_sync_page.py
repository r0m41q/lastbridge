"""The ListenBrainz sync page, its actions, and getUser's scrobbling flag."""

import re

import pytest
from markupsafe import escape
from support.accounts import csrf, login
from support.catalog import body, get
from support.listen_check import (
    HOUR,
    MBID,
    NOW,
    drain,
    history,
    listen,
    played,
    song,
)
from support.sync import uid

from lastbridge.features.listen_sync.adapters.browser.views import (
    listens_link,
    played_at,
)
from lastbridge.features.listen_sync.domain.checks import unidentified
from lastbridge.shared.recordings import recording_key

ACTIONS = (
    "pause",
    "resume",
    "refresh",
    "retry-matches",
    "retry-loves",
    "retry-scrobbles",
    "retry-uncertain",
    "check-now",
)


def unidentified_section(text):
    heading = "<h2>Songs ListenBrainz could not identify</h2>"
    return text.split(heading)[1].split("</section>")[0]


def test_sync_page_shows_listenbrainz_state_and_actions(listen_check):
    service, _ = listen_check
    client = service[0]
    document = song(service, 1)
    states = ("sent", "sent", "pending", "running", "failed", "uncertain")
    for hours, state in enumerate(states, start=2):
        played(service, document, NOW - hours * HOUR, state=state)
    # Reports and love changes of an earlier account stay off the page.
    old = played(
        service,
        song(service, 2),
        NOW - 9 * HOUR,
        state="blocked",
        target="admin-fm",
    )
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "INSERT INTO love_outbox(user_id,target,recording_key,artist,"
            "title,enabled,state,updated) VALUES(?,?,?,?,?,1,'sent',?)",
            (
                uid(service),
                "admin-fm",
                recording_key(old["artist"], old["title"]),
                old["artist"],
                old["title"],
                NOW,
            ),
        )
    login(client)
    response = client.get("/listenbrainz/sync")
    assert response.status_code == 200
    text = response.text
    assert "<h1>ListenBrainz sync</h1>" in text
    assert "<title>ListenBrainz sync" in text
    for label, count in (
        ("Sent", 2),
        ("Waiting", 2),
        ("Blocked", 0),
        ("Failed", 1),
        ("Uncertain", 1),
    ):
        assert f"<li>{label}: {count}</li>" in text
    assert "Account: admin-lb. Status: active. Next page: 1" in text
    for action in ACTIONS:
        assert f'action="/listenbrainz/sync/{action}"' in text
    assert "Song 2" not in text and "admin-fm" not in text
    assert not re.search(r"last\.?fm", text, re.IGNORECASE)
    assert "No unidentified songs." in unidentified_section(text)


def test_sync_actions_need_a_linked_account_except_pause(sync_service):
    service = sync_service
    client, app, _, _ = service
    sync = app.state.services.sync
    login(client)
    token = csrf(client.get("/listenbrainz/sync"))
    response = client.post("/listenbrainz/sync/unknown", data={"csrf": token})
    assert response.status_code == 400
    assert response.json() == {"detail": "Unknown sync action"}
    app.state.services.accounts.mark_relink(uid(service))
    response = client.post(
        "/listenbrainz/sync/check-now", data={"csrf": token}
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "Link ListenBrainz first"}
    assert not sync.checks.requested
    assert (
        client.post(
            "/listenbrainz/sync/pause",
            data={"csrf": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert sync.snapshot(uid(service))[0]["state"] == "paused"
    view = client.get("/listenbrainz/sync").text
    assert "Relink ListenBrainz on your account page" in view


def test_unidentified_song_links_to_its_play_until_fixed(
    listen_check, fake_listenbrainz
):
    service, _ = listen_check
    client, app = service[0], service[1]
    with app.state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='Admin-LB' WHERE id=?",
            (uid(service),),
        )
    lost = song(service, 1)
    first = played(service, lost, NOW - 5 * HOUR)
    # Plays that never reached this ListenBrainz account do not count.
    played(service, lost, NOW - 4 * HOUR, state="failed")
    played(service, lost, NOW - 4 * HOUR, target="admin-fm")
    checked = played(service, lost, NOW - 2 * HOUR)
    known = played(service, song(service, 2), NOW - 3 * HOUR)
    # A play missing from ListenBrainz has no listen to link.
    played(service, song(service, 3), NOW - 3 * HOUR)
    fake_listenbrainz.default(
        "listens",
        history(
            listen(first),
            listen(checked),
            listen(known, number=2, mbid=MBID),
        ),
    )
    assert drain(service) == 3
    # A newer play counts, but the link keeps the play that was checked.
    newer = played(service, lost, NOW - 600)
    login(client)
    view = client.get("/listenbrainz/sync")
    section = unidentified_section(view.text)
    link = (
        "https://listenbrainz.org/user/Admin-LB/"
        f"?max_ts={checked['listened_at'] + 1}"
    )
    assert f'<a href="{link}" rel="noreferrer">' in section
    assert f"{escape(lost['artist'])} — Song 1</td>" in section
    assert "<td>3</td>" in section
    assert f"<td>{played_at(newer['listened_at'])}</td>" in section
    assert "Song 2" not in section and "Song 3" not in section
    # The user links the play on listenbrainz.org and selects Check now.
    fake_listenbrainz.default(
        "listens",
        history(listen(checked, mbid=MBID), listen(known, number=2)),
    )
    assert (
        client.post(
            "/listenbrainz/sync/check-now",
            data={"csrf": csrf(view)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert drain(service) == 1
    section = unidentified_section(client.get("/listenbrainz/sync").text)
    assert "Song 1" not in section and "No unidentified songs." in section


def test_unidentified_songs_add_up_spellings_latest_play_first():
    def row(artist, title, listened_at):
        return {
            "recording_key": recording_key(artist, title),
            "artist": artist,
            "title": title,
            "listened_at": listened_at,
        }

    plays = [
        {"artist": "Artist", "title": "Song", "plays": 2, "latest": 100},
        {
            "artist": "ARTIST",
            "title": "Song (feat. Guest)",
            "plays": 1,
            "latest": 400,
        },
        {"artist": "Other", "title": "Tune", "plays": 1, "latest": 300},
        {"artist": "Nobody", "title": "Else", "plays": 5, "latest": 999},
    ]
    recordings = [row("Other", "Tune", 300), row("Artist", "Song", 100)]
    assert unidentified(recordings, plays) == [
        {
            "artist": "Artist",
            "title": "Song",
            "plays": 3,
            "latest": 400,
            "listened_at": 100,
        },
        {
            "artist": "Other",
            "title": "Tune",
            "plays": 1,
            "latest": 300,
            "listened_at": 300,
        },
    ]


def test_listens_link_encodes_the_name_and_opens_at_the_play():
    assert listens_link("dj a/b?", 1_700_000_000) == (
        "https://listenbrainz.org/user/dj%20a%2Fb%3F/?max_ts=1700000001"
    )
    assert played_at(0) == "1970-01-01 00:00 UTC"


@pytest.mark.parametrize(
    ("state", "enabled"),
    [
        ("linked", True),
        ("relink", False),
        ("unconfigured", False),
        # Linked to Last.fm only, as before the upgrade's clean break.
        ("no-tokens", False),
    ],
)
def test_get_user_reports_scrobbling_only_for_linked_users(
    sync_service, fake_metabrainz, monkeypatch, state, enabled
):
    service = sync_service
    services = service[1].state.services
    if state == "relink":
        services.accounts.mark_relink(uid(service))
    if state == "unconfigured":
        monkeypatch.setattr(fake_metabrainz.real, "client_id", "")
    if state == "no-tokens":
        with services.database.transaction() as connection:
            connection.execute(
                "UPDATE users SET listenbrainz_tokens=NULL WHERE id=?",
                (uid(service),),
            )
    user = body(get(service, "getUser", username="admin"))["user"]
    assert user["scrobblingEnabled"] is enabled

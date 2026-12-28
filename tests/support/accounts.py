import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from lastbridge.config import Settings
from lastbridge.providers.lastfm.client import Lastfm
from support.application import make_app as create_app
from support.build_accounts import make_accounts

PASSWORD = "browser password for tests"


CODE = "a" * 32


VERIFIER = "pkce-verifier-for-tests-" + "v" * 40


TOKENS = {
    "access": "stored-access-token",
    "refresh": "stored-refresh-token",
    "expires": 1_800_003_600,
}


PARAMS = {"v": "1.16.1", "c": "test", "f": "json"}


def csrf(response) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def login(client, username="admin", password=PASSWORD):
    response = client.get("/login")
    return client.post(
        "/login",
        data={
            "csrf": csrf(response),
            "username": username,
            "password": password,
        },
        follow_redirects=False,
    )


def start_link(client):
    """Start a link and return the state from the authorization URL."""
    response = client.post(
        "/listenbrainz/link",
        data={"csrf": csrf(client.get("/"))},
        follow_redirects=False,
    )
    assert response.status_code == 303
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return query["state"][0]


def finish_link(client, state, code=CODE):
    return client.get(
        "/listenbrainz/callback",
        params={"state": state, "code": code},
        follow_redirects=False,
    )


@pytest.fixture
def service(tmp_path, monkeypatch, fake_metabrainz):
    store = make_accounts(tmp_path / "data")
    store.create_user("admin", PASSWORD, bootstrap=True)
    store.create_user("alice", PASSWORD)

    async def loved(self, client, name, page):
        return [], 0

    monkeypatch.setattr(Lastfm, "loved", loved)

    async def taste_rows(self, client, method, **parameters):
        return []

    monkeypatch.setattr(Lastfm, "taste_rows", taste_rows)
    app = create_app(
        Settings(
            _env_file=None,
            data_dir=tmp_path / "data",
            public_url="http://testserver",
            lastfm_api_key="1" * 32,
            lastfm_api_secret="2" * 32,
        ),
        metabrainz=fake_metabrainz,
    )
    with TestClient(app) as client:
        yield client, app, fake_metabrainz


def drop_playlist_tables(connection):
    connection.execute("DROP VIEW IF EXISTS retained_audio")
    connection.execute("DROP TABLE IF EXISTS recording_reviews")
    connection.execute("DROP TABLE IF EXISTS recording_corrections")
    connection.execute("DROP TABLE playlist_imports")
    connection.execute("DROP TABLE mix_activity")
    connection.execute("DROP VIEW retained_tracks")
    connection.execute("DROP TABLE playlist_entries")
    connection.execute("DROP TABLE playlists")


def drop_sync_tables(connection):
    drop_playlist_tables(connection)
    connection.execute("DROP TABLE lyrics")
    connection.execute("DROP TABLE radio")
    connection.execute("DROP TABLE mixes")
    for table in (
        "playback_starts",
        "scrobbles",
        "love_imports",
        "loved_items",
        "favorite_removals",
        "love_removals",
    ):
        connection.execute(f"DROP TABLE {table}")

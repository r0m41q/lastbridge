"""Resource ownership survives startup failures and supports explicit fakes."""

import asyncio
import importlib

import pytest
from fastapi.testclient import TestClient
from support.accounts import PASSWORD
from support.audio import FakeAudio
from support.build_accounts import make_accounts
from support.build_catalog import make_catalog
from support.catalog import ARTIST, FakeProvider

from lbbridge.app import create_app
from lbbridge.bootstrap import Providers
from lbbridge.config import Settings
from lbbridge.features.catalog.adapters.sqlite.extras import (
    ArtistExtrasRepository,
)
from lbbridge.providers.listenbrainz.client import ListenBrainz

bootstrap_module = importlib.import_module("lbbridge.bootstrap")


def columns(connection, table):
    return {
        row[1] for row in connection.execute(f"PRAGMA table_info({table})")
    }


def assert_listenbrainz_schema(store):
    with store.repository.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 28
        assert {"listenbrainz_name", "listenbrainz_tokens"} <= columns(
            connection, "users"
        )
        assert "verifier" in columns(connection, "link_flows")
        assert {
            "user_id",
            "target",
            "recording_key",
            "artist",
            "title",
            "listened_at",
            "recording_msid",
            "recording_mbid",
            "checked",
        } == columns(connection, "listen_recordings")
        assert {"sent_msid", "album"} <= columns(connection, "love_outbox")
        assert "first_artist" in columns(connection, "loved_items")
        assert {
            "source",
            "info",
            "info_fetched",
            "tops",
            "tops_fetched",
        } == columns(connection, "artist_extras")
        assert (
            connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        )
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


def test_fresh_database_is_created_at_version_28(tmp_path):
    assert_listenbrainz_schema(make_accounts(tmp_path))


def test_version_24_database_gains_listenbrainz_link_columns(tmp_path):
    store = make_accounts(tmp_path)
    store.create_user("admin", PASSWORD, bootstrap=True)
    token = store.login("admin", PASSWORD, "test")
    session = store.session(token)
    # Rebuild the version-24 shape, with a pending link flow.
    with store.repository.database.transaction() as connection:
        connection.execute("UPDATE users SET link_status='linked'")
        connection.execute("ALTER TABLE users DROP COLUMN listenbrainz_name")
        connection.execute("ALTER TABLE users DROP COLUMN listenbrainz_tokens")
        connection.execute("ALTER TABLE link_flows DROP COLUMN verifier")
        connection.execute(
            "INSERT INTO link_flows VALUES(?,?,?)",
            ("old-state", session["token_hash"], 9_999_999_999),
        )
        connection.execute("PRAGMA user_version=24")
    migrated = make_accounts(tmp_path)
    assert_listenbrainz_schema(migrated)
    with migrated.repository.database.connection() as connection:
        assert not connection.execute("SELECT 1 FROM link_flows").fetchall()
    user = migrated.user("admin")
    # Nobody had a ListenBrainz link, so the last migration asks for one.
    assert user["link_status"] == "unlinked"
    assert user["listenbrainz_name"] is None
    assert user["listenbrainz_tokens"] is None
    assert migrated.session(token)["id"] == user["id"]
    assert_listenbrainz_schema(make_accounts(tmp_path))


def test_version_25_database_gains_listen_check_schema(tmp_path):
    store = make_accounts(tmp_path)
    store.create_user("admin", PASSWORD, bootstrap=True)
    # Rebuild the version-25 shape, with a love waiting to be sent.
    with store.repository.database.transaction() as connection:
        connection.execute("UPDATE users SET listenbrainz_name='Listener'")
        connection.execute("DROP TABLE listen_recordings")
        connection.execute("ALTER TABLE love_outbox DROP COLUMN sent_msid")
        connection.execute("ALTER TABLE love_outbox DROP COLUMN album")
        connection.execute(
            "INSERT INTO love_outbox(user_id,target,recording_key,artist,"
            "title,enabled,updated) VALUES(1,'listener','key','A','T',1,0)"
        )
        connection.execute("PRAGMA user_version=25")
    migrated = make_accounts(tmp_path)
    assert_listenbrainz_schema(migrated)
    with migrated.repository.database.connection() as connection:
        love = connection.execute("SELECT * FROM love_outbox").fetchone()
        assert (love["recording_key"], love["state"]) == ("key", "pending")
        assert love["sent_msid"] is None and love["album"] is None
        assert not connection.execute(
            "SELECT 1 FROM listen_recordings"
        ).fetchall()
    assert_listenbrainz_schema(make_accounts(tmp_path))


def test_version_26_database_gains_artist_extras(tmp_path):
    store = make_accounts(tmp_path)
    store.create_user("admin", PASSWORD, bootstrap=True)
    artist = make_catalog(store).artist({"id": ARTIST, "name": "Artist"})
    with store.repository.database.transaction() as connection:
        connection.execute("DROP TABLE artist_extras")
        connection.execute("PRAGMA user_version=26")
    migrated = make_accounts(tmp_path)
    assert_listenbrainz_schema(migrated)
    assert make_catalog(migrated).read(artist["id"])["document"] == artist
    extras = ArtistExtrasRepository(migrated.repository.database)
    assert extras.read(ARTIST) is None
    extras.save_tops(ARTIST, ["song"], 5.5)
    extras.save_info(ARTIST, {"biography": "Text"}, 7.5)
    # Each part keeps the other one.
    assert extras.read(ARTIST)["tops"] == ["song"]
    extras.save_tops(ARTIST, [], 6.5)
    saved = {
        "source": ARTIST,
        "info": {"biography": "Text"},
        "info_fetched": 7.5,
        "tops": [],
        "tops_fetched": 6.5,
    }
    assert extras.read(ARTIST) == saved
    # Starting again keeps what is stored.
    again = make_accounts(tmp_path)
    assert_listenbrainz_schema(again)
    extras = ArtistExtrasRepository(again.repository.database)
    assert extras.read(ARTIST) == saved


def test_injected_providers_and_explicit_worker_control(tmp_path):
    metadata, audio = FakeProvider(), FakeAudio()
    app = create_app(
        Settings(_env_file=None, data_dir=tmp_path),
        providers=Providers(metadata=metadata, audio=audio),
        start_workers=False,
    )
    with TestClient(app):
        services = app.state.services
        assert services.catalog.provider is metadata
        assert services.audio.provider is audio
        assert services.accounts.repository.database is services.database
        assert services.catalog.repository.database is services.database
        assert services.library.repository.database is services.database
        assert services.library.worker is None
        assert not services.sync.tasks and services.mixes.task is None
        assert not metadata.calls and not audio.calls
    assert (
        services.audio.storage.closed and services.audio.storage.owner.closed
    )
    assert services.http_client.is_closed


def test_listen_sync_runs_its_jobs_through_the_listenbrainz_client(
    tmp_path, monkeypatch
):
    started = []
    original_loop = bootstrap_module.ListenSync.loop

    async def loop(sync, operation):
        started.append(operation.__name__)
        await original_loop(sync, operation)

    monkeypatch.setattr(bootstrap_module.ListenSync, "loop", loop)
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with TestClient(app) as client:
        services = app.state.services
        sync = services.sync
        assert isinstance(sync.listens, ListenBrainz)
        assert sync.listens.client is services.http_client
        assert sync.listens.priority == "background"
        assert sync.checks.listens is sync.listens
        assert sync.delivery.listens is sync.listens
        assert sync.love_delivery.listens is sync.listens
        assert sync.imports.listens is sync.listens
        assert sync.auth is services.listen_auth
        client.portal.call(asyncio.sleep, 0)
        assert sorted(started) == [
            "check_one",
            "deliver_one",
            "import_one",
            "love_one",
        ]


def test_mixes_fill_through_the_listenbrainz_client_in_the_background(
    tmp_path,
):
    app = create_app(
        Settings(
            _env_file=None,
            data_dir=tmp_path,
            mix_lookup_seconds=10,
            mix_refresh_hours=48,
            mix_inactive_days=14,
        )
    )
    with TestClient(app):
        services = app.state.services
        filler = services.mixes.filler
        assert filler.listens is services.sync.listens
        assert filler.listens.priority == "background"
        assert filler.auth is services.listen_auth
        assert filler.catalog is services.catalog
        assert filler.store is services.mixes.repository
        assert filler.lookup_interval == 10
        assert filler.refresh_interval == 48 * 3600
        assert filler.inactive_ttl == 14 * 86400
        assert services.mixes.task is not None


def test_radio_asks_listenbrainz_ahead_of_background_work(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with TestClient(app):
        services = app.state.services
        listens = services.radio.similar.listens
        assert isinstance(listens, ListenBrainz)
        assert listens.priority == "interactive"
        assert listens.limiter is services.sync.listens.limiter
        assert listens.client is services.http_client
        assert services.radio.similar.auth is services.listen_auth


@pytest.mark.parametrize("stage", ["library", "mixes"])
def test_partial_startup_closes_acquired_resources(
    tmp_path, monkeypatch, stage
):
    captured = {}
    original_start = bootstrap_module.Library.start

    async def start_library(library, audio, **kwargs):
        captured["library"], captured["audio"] = library, audio
        await original_start(library, audio, **kwargs)
        if stage == "library":
            raise RuntimeError("synthetic startup failure")

    async def start_mixes(mixes):
        captured["client"] = mixes.filler.listens.client
        raise RuntimeError("synthetic startup failure")

    original_sync = bootstrap_module.ListenSync.start

    async def start_sync(sync):
        captured["sync"] = sync
        await original_sync(sync)

    monkeypatch.setattr(bootstrap_module.Library, "start", start_library)
    monkeypatch.setattr(bootstrap_module.Mixes, "start", start_mixes)
    monkeypatch.setattr(bootstrap_module.ListenSync, "start", start_sync)
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        with TestClient(app):
            pass
    assert not app.state.ready
    assert (
        captured["audio"].storage.closed
        and captured["audio"].storage.owner.closed
    )
    assert captured["library"].worker.done()
    if stage == "mixes":
        assert captured["client"].is_closed
        assert not captured["sync"].tasks

    # Failed startup releases the cache lock for a subsequent process.
    monkeypatch.undo()
    restored = create_app(
        Settings(_env_file=None, data_dir=tmp_path), start_workers=False
    )
    with TestClient(restored):
        assert restored.state.ready

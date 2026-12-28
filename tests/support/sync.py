import time

import httpx
import pytest
from fastapi.testclient import TestClient

from lastbridge.config import Settings
from lastbridge.features.accounts.application.tokens import seal
from lastbridge.providers.lastfm.client import Lastfm
from lastbridge.providers.listenbrainz.client import ListenBrainz
from lastbridge.providers.listenbrainz.limiter import Limiter
from support.accounts import PASSWORD
from support.application import make_app as create_app
from support.catalog import get, search

# Access tokens stay valid for the whole test run.
EXPIRES = 4_000_000_000


def loves(tracks, pages=1):
    """One page of ListenBrainz loves, as ListenBrainz.loves returns it."""
    return (
        [
            {
                "artist": artist,
                "title": title,
                "album": None,
                "recording_mbid": None,
                "recording_msid": None,
            }
            for artist, title in tracks
        ],
        pages,
    )


@pytest.fixture
def sync_service(tmp_path, monkeypatch, fake_listenbrainz, fake_metabrainz):
    """admin and alice, linked to ListenBrainz as admin-lb and alice-lb,
    with MetaBrainz configured.

    Their Last.fm links (admin-fm, alice-fm) remain for the features that
    have not moved to ListenBrainz yet.
    """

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
        listenbrainz=fake_listenbrainz,
    )
    with TestClient(app) as client:
        client.portal.call(app.state.services.radio.close)
        keys = {}
        for index, name in enumerate(("admin", "alice")):
            app.state.services.accounts.create_user(
                name, PASSWORD, bootstrap=index == 0
            )
            user = app.state.services.accounts.user(name)
            with app.state.services.database.transaction() as connection:
                connection.execute(
                    "UPDATE users SET lastfm_name=?,lastfm_secret=?,"
                    "listenbrainz_name=?,listenbrainz_tokens=?,"
                    "link_status='linked' WHERE id=?",
                    (
                        name + "-fm",
                        app.state.services.accounts.encrypt(name + "-session"),
                        name + "-lb",
                        tokens(app, name),
                        user["id"],
                    ),
                )
            keys[name] = app.state.services.accounts.rotate_client_secret(
                user["id"]
            )
            app.state.services.sync.linked(user["id"])
        yield client, app, app.state.services.catalog.provider, keys


def tokens(app, name):
    return seal(
        app.state.services.credentials,
        {
            "access": name + "-access",
            "refresh": name + "-refresh",
            "expires": EXPIRES,
        },
    )


def run(service, function, *args):
    return service[0].portal.call(function, *args)


def uid(service, name="admin"):
    return service[1].state.services.accounts.user(name)["id"]


def rows(service, table="scrobbles"):
    with service[1].state.services.database.connection() as connection:
        return [
            dict(row) for row in connection.execute(f"SELECT * FROM {table}")
        ]


def due(service):
    with service[1].state.services.database.transaction() as connection:
        connection.execute("UPDATE love_imports SET next_attempt=0")
        connection.execute("UPDATE loved_items SET next_attempt=0")
        connection.execute("UPDATE scrobbles SET next_attempt=0")


def deliver(service, count=1):
    for _ in range(count):
        run(service, service[1].state.services.sync.deliver_one)


def listen_transport(service, handler):
    """Deliver one report through the real ListenBrainz client."""

    async def scenario():
        sync = service[1].state.services.sync
        fake = sync.delivery.listens
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            sync.delivery.listens = ListenBrainz(client, Limiter(interval=0))
            try:
                await sync.deliver_one()
            finally:
                sync.delivery.listens = fake

    return run(service, scenario)


def love_steps(service, count=1):
    for _ in range(count):
        run(service, service[1].state.services.sync.love_one)


def love_transport(service, handler, count=1):
    """Send love changes through the real ListenBrainz client."""

    async def scenario():
        loves = service[1].state.services.sync.love_delivery
        fake = loves.listens
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            loves.listens = ListenBrainz(client, Limiter(interval=0))
            try:
                for _ in range(count):
                    await loves.deliver_one()
            finally:
                loves.listens = fake

    return run(service, scenario)


def report(service, song=None, **params):
    song = song or search(service)["song"][0]
    return get(
        service,
        "scrobble",
        id=song["id"],
        time=int((time.time() - 180) * 1000),
        **params,
    )


def import_steps(service, count=1):
    for _ in range(count):
        due(service)
        run(service, service[1].state.services.sync.import_one)


def import_transport(service, handler, count=1):
    """Run loves-import steps through the real ListenBrainz client."""

    async def scenario():
        imports = service[1].state.services.sync.imports
        fake = imports.listens
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            imports.listens = ListenBrainz(client, Limiter(interval=0))
            try:
                for _ in range(count):
                    due(service)
                    await imports.import_one()
            finally:
                imports.listens = fake

    run(service, scenario)

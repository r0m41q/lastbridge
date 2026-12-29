import copy
import time
from types import SimpleNamespace

import pytest

import lastbridge.features.discovery.adapters.sqlite.repository as mix_store
from support.catalog import SONG, body, get
from support.mix_offer import Offer
from support.sync import run, uid


def source(index, title=None):
    return copy.deepcopy(SONG) | {
        "videoId": f"{index:011d}",
        "title": title or f"Track {index}",
        "artists": [{"name": "Test Artist", "id": "UC_test_artist"}],
    }


def pair(index):
    return "Test Artist", f"Track {index}"


@pytest.fixture
def mix_clock(monkeypatch):
    """The wall clock the mix store reads; add seconds to clock[0]."""
    clock = [time.time()]
    monkeypatch.setattr(
        mix_store, "time", SimpleNamespace(time=lambda: clock[0])
    )
    return clock


@pytest.fixture
def mix_service(sync_service, monkeypatch, fake_listenbrainz):
    """admin and alice with mixes and unpaced lookups. ListenBrainz offers
    nothing until the returned Offer scripts it, and song searches find
    Track 1 to 8 by Test Artist."""
    service = sync_service
    mixes = service[1].state.services.mixes
    mixes.filler.lookup_interval = 0
    with service[1].state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET lastfm_name=NULL,lastfm_secret=NULL"
        )
    for name in ("admin", "alice"):
        mixes.linked(uid(service, name))
    original = service[2].fetch

    async def fetch(payload):
        if payload.get("kinds") != ["songs"]:
            return await original(payload)
        query = payload["query"]
        return {
            "songs": [
                source(i) for i in range(1, 9) if query == " ".join(pair(i))
            ]
        }

    monkeypatch.setattr(service[2], "fetch", fetch)
    return service, Offer(fake_listenbrainz)


def step(service):
    """One filler step: start a due refresh, then look up one song."""
    return run(service, service[1].state.services.mixes.filler.step)


def refresh(service):
    """Make every mix refresh due and run each to its end."""
    services = service[1].state.services
    with services.database.transaction() as connection:
        connection.execute("UPDATE mixes SET next_attempt=0")

    async def fill():
        while await services.mixes.filler.step():
            pass

    run(service, fill)


def playlists(service, **params):
    return body(get(service, "getPlaylists", **params))["playlists"][
        "playlist"
    ]


def mix(service, name, **params):
    return next(p for p in playlists(service, **params) if p["name"] == name)


def tracks(service, name, **params):
    item = mix(service, name, **params)
    return body(get(service, "getPlaylist", id=item["id"], **params))[
        "playlist"
    ].get("entry", [])


def titles(service, name, **params):
    return [song["title"] for song in tracks(service, name, **params)]

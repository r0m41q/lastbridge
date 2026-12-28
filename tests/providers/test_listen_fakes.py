import asyncio
import copy
import inspect
import pickle

import pytest

from lastbridge.providers.listenbrainz.client import ListenBrainz
from lastbridge.providers.metabrainz.oauth import MetaBrainz
from lastbridge.shared.listening import ListenError

CLIENT_METHODS = (
    "submit_listen",
    "lookup",
    "set_feedback",
    "loves",
    "listens",
    "created_for",
    "playlist",
    "recommendations",
    "recordings_metadata",
    "top_artists",
    "top_recordings",
    "similar_users",
    "fresh_releases",
    "radio_artist",
)


def parameters(function):
    return list(inspect.signature(function).parameters.values())


def test_listenbrainz_fake_matches_the_client(fake_listenbrainz):
    for name in CLIENT_METHODS:
        real = getattr(ListenBrainz, name)
        fake = getattr(type(fake_listenbrainz), name)
        assert inspect.iscoroutinefunction(fake), name
        assert parameters(fake) == parameters(real), name
    assert set(fake_listenbrainz.script.defaults) == set(CLIENT_METHODS)


def test_metabrainz_fake_matches_the_client(fake_metabrainz):
    for name in ("exchange", "refresh", "userinfo", "revoke"):
        real = getattr(MetaBrainz, name)
        fake = getattr(type(fake_metabrainz), name)
        assert inspect.iscoroutinefunction(fake), name
        assert parameters(fake) == parameters(real), name
    assert parameters(type(fake_metabrainz).authorization_url) == (
        parameters(MetaBrainz.authorization_url)
    )
    assert fake_metabrainz.configured


def test_listen_errors_copy_and_pickle_with_their_state():
    error = ListenError("blocked", 401)
    for clone in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert (clone.state, clone.code, str(clone)) == (
            "blocked",
            401,
            str(error),
        )


def test_fake_listenbrainz_scripts_results_and_records_priority(
    fake_listenbrainz,
):
    fake = fake_listenbrainz
    radio = fake.at("interactive")
    fake.respond("lookup", {"recording_mbid": "r1"}, ListenError("pending"))
    fake.default("listens", lambda name, max_ts, count: [{"max": max_ts}])

    async def scenario():
        first = await fake.lookup("token", "A", "B")
        with pytest.raises(ListenError) as error:
            await radio.lookup("token", "A", "B", "C")
        assert error.value.state == "pending"
        assert await fake.lookup("token", "A", "B") is None
        assert await fake.listens("someone", 10) == [{"max": 10}]
        assert await radio.loves("someone", 1) == ([], 0)
        return first

    assert asyncio.run(scenario()) == {"recording_mbid": "r1"}
    assert [(c.method, c.priority) for c in fake.calls] == [
        ("lookup", "background"),
        ("lookup", "interactive"),
        ("lookup", "background"),
        ("listens", "background"),
        ("loves", "interactive"),
    ]
    assert radio.calls is fake.calls
    assert fake.methods("lookup")[1].args == ("token", "A", "B", "C")
    with pytest.raises(KeyError):
        fake.respond("scrobble", None)


def test_fake_listenbrainz_awaits_async_results(fake_listenbrainz):
    async def answer(token, score, **ids):
        await asyncio.sleep(0)
        return ListenError("blocked", 401) if score else None

    fake_listenbrainz.default("set_feedback", answer)

    async def scenario():
        cleared = await fake_listenbrainz.set_feedback(
            "t", 0, recording_mbid="r"
        )
        assert cleared is None
        with pytest.raises(ListenError) as error:
            await fake_listenbrainz.set_feedback("t", 1, recording_msid="m")
        return error.value.state

    assert asyncio.run(scenario()) == "blocked"


def test_fake_listenbrainz_returns_copies(fake_listenbrainz):
    rows = [{"title": "Roads"}]
    fake_listenbrainz.default("playlist", rows)

    async def scenario():
        first = await fake_listenbrainz.playlist("p")
        first.append({"title": "changed"})
        return await fake_listenbrainz.playlist("p")

    assert asyncio.run(scenario()) == [{"title": "Roads"}]


def test_fake_metabrainz_rotates_and_revokes_reused_tokens(fake_metabrainz):
    fake = fake_metabrainz

    async def scenario():
        first = await fake.exchange("code", "https://x/cb", "v" * 43)
        second = await fake.refresh(first["refresh"])
        assert second["refresh"] != first["refresh"]
        assert second["access"] != first["access"]
        assert second["expires"] == 1_800_003_600
        with pytest.raises(ListenError) as reused:
            await fake.refresh(first["refresh"])
        assert reused.value.state == "relink"
        with pytest.raises(ListenError) as revoked:
            await fake.refresh(second["refresh"])
        assert revoked.value.state == "relink"
        assert await fake.userinfo(second["access"]) == "listener"
        relinked = await fake.exchange("code-2", "https://x/cb", "v" * 43)
        assert (await fake.refresh(relinked["refresh"]))["access"]

    asyncio.run(scenario())
    assert [call[0] for call in fake.calls] == [
        "exchange",
        "refresh",
        "refresh",
        "refresh",
        "userinfo",
        "exchange",
        "refresh",
    ]


def test_fake_metabrainz_scripts_failures(fake_metabrainz):
    fake = fake_metabrainz
    fake.respond("exchange", ListenError("failed", 400))
    fake.respond("userinfo", ListenError("pending", 503), "other")

    async def scenario():
        with pytest.raises(ListenError):
            await fake.exchange("code", "https://x/cb", "v" * 43)
        with pytest.raises(ListenError):
            await fake.userinfo("token")
        assert await fake.userinfo("token") == "other"
        assert await fake.userinfo("token") == "listener"

    asyncio.run(scenario())
    url = fake.authorization_url("https://x/cb", "state", "v" * 43)
    assert url.startswith("https://metabrainz.org/oauth2/authorize?")

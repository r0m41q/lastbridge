"""ListenBrainz token renewal (spec listenbrainz-link, design D3)."""

import asyncio
import json
import logging

import pytest
from support.build_accounts import make_accounts

from lbbridge.features.accounts.application.tokens import ListenTokens, seal
from lbbridge.shared.identity import DATABASE_FILE
from lbbridge.shared.listening import ListenError

NOW = 1_800_000_000
HOUR = 3600


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Gate:
    """Holds refreshes until opened, so concurrent callers overlap."""

    def __init__(self, oauth):
        self.oauth, self.entered, self.open = oauth, 0, asyncio.Event()

    async def refresh(self, refresh_token):
        self.entered += 1
        await self.open.wait()
        return await self.oauth.refresh(refresh_token)


class SlowAnswer(Gate):
    """MetaBrainz has rotated the token; its answer is still on the way."""

    async def refresh(self, refresh_token):
        fresh = await self.oauth.refresh(refresh_token)
        self.entered += 1
        await self.open.wait()
        return fresh


def store(accounts, user_id, tokens):
    with accounts.repository.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_name='listener',"
            "listenbrainz_tokens=?,link_status='linked' WHERE id=?",
            (seal(accounts.credentials, tokens), user_id),
        )


def stored(accounts, user_id):
    with accounts.repository.database.connection() as connection:
        status, sealed = connection.execute(
            "SELECT link_status,listenbrainz_tokens FROM users WHERE id=?",
            (user_id,),
        ).fetchone()
    return status, sealed and json.loads(accounts.credentials.decrypt(sealed))


def refreshes(oauth):
    return [call[1] for call in oauth.calls if call[0] == "refresh"]


@pytest.fixture
def token_account(tmp_path, fake_metabrainz):
    """A linked user whose first tokens expire at NOW + 1 h."""
    clock = Clock(NOW)
    fake_metabrainz.clock = clock
    accounts = make_accounts(tmp_path / "data")
    accounts.create_user("alice", "browser password for tests")
    user_id = accounts.user("alice")["id"]
    store(accounts, user_id, fake_metabrainz.issue())
    tokens = ListenTokens(
        accounts.repository, accounts.credentials, fake_metabrainz, clock
    )
    return accounts, user_id, tokens, clock


@pytest.mark.parametrize(
    "remaining,expected",
    [
        (61, "fake-access-1"),
        (60, "fake-access-1"),
        (59, "fake-access-2"),
        (-5, "fake-access-2"),
    ],
)
def test_access_token_is_renewed_60_seconds_early(
    token_account, fake_metabrainz, remaining, expected
):
    accounts, user_id, tokens, clock = token_account
    clock.now = NOW + HOUR - remaining
    assert asyncio.run(tokens.bearer(user_id)) == expected
    renewed = expected == "fake-access-2"
    assert refreshes(fake_metabrainz) == (
        ["fake-refresh-1"] if renewed else []
    )
    assert stored(accounts, user_id)[1]["access"] == expected


def test_expired_access_token_is_renewed_once(token_account, fake_metabrainz):
    accounts, user_id, _, clock = token_account
    clock.now = NOW + HOUR
    gate = Gate(fake_metabrainz)
    tokens = ListenTokens(
        accounts.repository, accounts.credentials, gate, clock
    )

    async def two_deliveries():
        listen = asyncio.create_task(tokens.bearer(user_id))
        love = asyncio.create_task(tokens.bearer(user_id))
        for _ in range(10):
            await asyncio.sleep(0)
        assert gate.entered == 1
        gate.open.set()
        return await asyncio.gather(listen, love)

    assert asyncio.run(two_deliveries()) == ["fake-access-2"] * 2
    assert refreshes(fake_metabrainz) == ["fake-refresh-1"]
    assert stored(accounts, user_id) == (
        "linked",
        {
            "access": "fake-access-2",
            "refresh": "fake-refresh-2",
            "expires": NOW + 2 * HOUR,
        },
    )


def test_caller_that_gives_up_does_not_lose_the_new_tokens(
    token_account, fake_metabrainz
):
    accounts, user_id, _, clock = token_account
    clock.now = NOW + HOUR
    slow = SlowAnswer(fake_metabrainz)
    tokens = ListenTokens(
        accounts.repository, accounts.credentials, slow, clock
    )

    async def deadline_passes():
        caller = asyncio.create_task(tokens.bearer(user_id))
        for _ in range(10):
            await asyncio.sleep(0)
        assert slow.entered == 1
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        assert caller.cancelled()
        slow.open.set()
        return await tokens.bearer(user_id)

    assert asyncio.run(deadline_passes()) == "fake-access-2"
    assert refreshes(fake_metabrainz) == ["fake-refresh-1"]
    assert stored(accounts, user_id)[0] == "linked"


def test_restart_after_refresh_uses_newest_refresh_token(
    tmp_path, token_account, fake_metabrainz
):
    _, user_id, tokens, clock = token_account
    clock.now = NOW + HOUR
    assert asyncio.run(tokens.bearer(user_id)) == "fake-access-2"
    # A restart builds new storage and a new token manager.
    restarted = make_accounts(tmp_path / "data")
    tokens = ListenTokens(
        restarted.repository, restarted.credentials, fake_metabrainz, clock
    )
    clock.now = NOW + 2 * HOUR
    assert asyncio.run(tokens.bearer(user_id)) == "fake-access-3"
    assert refreshes(fake_metabrainz) == ["fake-refresh-1", "fake-refresh-2"]
    assert not fake_metabrainz.revoked
    raw = (tmp_path / "data" / DATABASE_FILE).read_bytes()
    assert b"fake-access" not in raw and b"fake-refresh" not in raw


@pytest.mark.parametrize(
    "failure", [ListenError("relink", 400), ListenError("uncertain")]
)
def test_revoked_or_unknown_refresh_asks_for_relink(
    token_account, fake_metabrainz, failure
):
    accounts, user_id, tokens, clock = token_account
    clock.now = NOW + HOUR
    fake_metabrainz.respond("refresh", failure)
    with pytest.raises(ListenError) as raised:
        asyncio.run(tokens.bearer(user_id))
    assert raised.value.state == "relink"
    assert stored(accounts, user_id) == ("relink", None)
    # No further MetaBrainz calls; the old token is never sent again.
    with pytest.raises(ListenError) as raised:
        asyncio.run(tokens.bearer(user_id))
    assert raised.value.state == "relink"
    assert refreshes(fake_metabrainz) == ["fake-refresh-1"]


@pytest.mark.parametrize(
    "failure,code",
    [
        (ListenError("pending"), None),
        (ListenError("pending", 503), 503),
        (ListenError("failed", 401), 401),
    ],
)
def test_unreachable_or_refused_refresh_keeps_tokens(
    token_account, fake_metabrainz, failure, code
):
    accounts, user_id, tokens, clock = token_account
    clock.now = NOW + HOUR
    before = stored(accounts, user_id)
    fake_metabrainz.respond("refresh", failure)
    with pytest.raises(ListenError) as raised:
        asyncio.run(tokens.bearer(user_id))
    assert (raised.value.state, raised.value.code) == ("pending", code)
    assert stored(accounts, user_id) == before
    assert asyncio.run(tokens.bearer(user_id)) == "fake-access-2"


@pytest.mark.parametrize("status", ["unlinked", "relink"])
def test_unlinked_user_gets_no_token(token_account, fake_metabrainz, status):
    accounts, user_id, tokens, _ = token_account
    with accounts.repository.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET link_status=? WHERE id=?", (status, user_id)
        )
    with pytest.raises(ListenError) as raised:
        asyncio.run(tokens.bearer(user_id))
    assert raised.value.state == "relink"
    assert fake_metabrainz.calls == []
    assert stored(accounts, user_id)[0] == status


RELINKED = {"access": "relinked-access", "refresh": "relinked-refresh"}


@pytest.mark.parametrize(
    "change,failure,expected",
    [
        ("relinked", None, "relinked-access"),
        ("relinked", ListenError("relink", 400), "relinked-access"),
        ("revoked", None, None),
    ],
)
def test_link_changed_during_refresh_is_kept(
    token_account, fake_metabrainz, change, failure, expected
):
    accounts, user_id, _, clock = token_account
    clock.now = NOW + HOUR
    if failure is not None:
        fake_metabrainz.respond("refresh", failure)
    gate = Gate(fake_metabrainz)
    tokens = ListenTokens(
        accounts.repository, accounts.credentials, gate, clock
    )
    relinked = RELINKED | {"expires": NOW + 2 * HOUR}

    async def refresh_during_change():
        task = asyncio.create_task(tokens.bearer(user_id))
        for _ in range(10):
            await asyncio.sleep(0)
        assert gate.entered == 1
        if change == "relinked":
            store(accounts, user_id, relinked)
        else:
            accounts.mark_relink(user_id)
        gate.open.set()
        return await task

    if expected is None:
        with pytest.raises(ListenError) as raised:
            asyncio.run(refresh_during_change())
        assert raised.value.state == "relink"
        assert stored(accounts, user_id) == ("relink", None)
    else:
        assert asyncio.run(refresh_during_change()) == expected
        assert stored(accounts, user_id) == ("linked", relinked)
    assert refreshes(fake_metabrainz) == ["fake-refresh-1"]


def test_tokens_never_reach_logs_or_errors(
    token_account, fake_metabrainz, caplog
):
    caplog.set_level(logging.DEBUG)
    _, user_id, tokens, clock = token_account
    clock.now = NOW + HOUR
    errors = []
    fake_metabrainz.respond("refresh", ListenError("pending", 503))
    for _ in range(3):
        try:
            asyncio.run(tokens.bearer(user_id))
        except ListenError as error:
            errors.append(error)
        clock.now += 2 * HOUR
    fake_metabrainz.respond("refresh", ListenError("relink", 400))
    with pytest.raises(ListenError) as raised:
        asyncio.run(tokens.bearer(user_id))
    errors.append(raised.value)
    assert [error.state for error in errors] == ["pending", "relink"]
    assert any("needs relinking" in r.getMessage() for r in caplog.records)
    texts = [str(error) + repr(error) for error in errors] + [
        record.getMessage() + (record.exc_text or "")
        for record in caplog.records
    ]
    for text in texts:
        assert "fake-access" not in text and "fake-refresh" not in text

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import fromstring

import httpx
import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi.testclient import TestClient
from support.accounts import (
    CODE,
    PARAMS,
    PASSWORD,
    TOKENS,
    VERIFIER,
    csrf,
    finish_link,
    login,
    start_link,
)
from support.build_accounts import make_accounts
from support.metabrainz import CLIENT_ID

from lastbridge.app import create_app
from lastbridge.config import Settings
from lastbridge.features.accounts.domain.security import digest
from lastbridge.providers.lastfm.client import Lastfm
from lastbridge.providers.metabrainz.oauth import challenge
from lastbridge.shared.lastfm import LastfmError
from lastbridge.shared.listening import ListenError
from lastbridge.transport.browser.dependencies import COOKIE

LASTFM_TOKEN = "a" * 32
LASTFM_SESSION = "c" * 32


def test_migration_restart_encryption_and_recovery(tmp_path):
    store = make_accounts(tmp_path)
    store.create_user("admin", PASSWORD, bootstrap=True)
    with pytest.raises(ValueError, match="already complete"):
        store.create_user("second", PASSWORD, bootstrap=True)
    token = store.login("admin", PASSWORD, "test")
    user = store.session(token)
    secret = store.rotate_client_secret(user["id"])
    assert store.finish_link(user["token_hash"], "lb-user", TOKENS)
    state = store.start_link(user["token_hash"], VERIFIER)
    store = make_accounts(tmp_path)
    user = store.session(token)
    assert user["link_status"] == "linked"
    assert user["listenbrainz_name"] == "lb-user"
    assert json.loads(store.decrypt(user["listenbrainz_tokens"])) == TOKENS
    assert store.claim_link(state, user["token_hash"]) == VERIFIER
    assert store.claim_link(state, user["token_hash"]) is None
    assert store.client_user({"apiKey": secret})["id"] == user["id"]
    database = store.repository.database.path.read_bytes()
    for value in (
        PASSWORD,
        secret,
        TOKENS["access"],
        TOKENS["refresh"],
        VERIFIER,
        token,
        state,
    ):
        assert value.encode() not in database
    assert store.repository.database.path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "credentials.key").stat().st_mode & 0o777 == 0o600
    with store.repository.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 25
    store.reset_password("admin", "replacement browser password")
    assert store.session(token) is None
    assert store.client_user({"apiKey": secret}) is None
    assert store.login("admin", PASSWORD, "test") is None
    assert store.login("admin", "replacement browser password", "test")
    assert store.user("admin")["link_status"] == "linked"


def test_missing_or_wrong_key_does_not_silently_replace_credentials(tmp_path):
    store = make_accounts(tmp_path)
    key = tmp_path / "credentials.key"
    key.unlink()
    with pytest.raises(RuntimeError, match="key missing"):
        make_accounts(tmp_path)
    assert not key.exists()
    key.write_bytes(Fernet.generate_key())
    with pytest.raises(InvalidToken):
        make_accounts(tmp_path)
    assert store.repository.database.path.exists()


def test_newer_database_refused(tmp_path):
    store = make_accounts(tmp_path)
    with store.repository.database.transaction() as connection:
        connection.execute("PRAGMA user_version=26")
    with pytest.raises(RuntimeError, match="newer"):
        make_accounts(tmp_path)


def test_browser_csrf_rotation_logout_and_admin_boundary(service):
    client, app, _ = service
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.post("/login", data={"csrf": "wrong"}).status_code == 403
    response = login(client)
    assert response.status_code == 303
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]
    old_token = client.cookies[COOKIE]
    assert login(client).status_code == 303
    assert app.state.services.accounts.session(old_token) is None
    response = client.get("/")
    assert 'name="password"' in response.text
    assert 'type="submit">Create user' in response.text
    values = {"csrf": csrf(response), "username": "bob", "password": PASSWORD}
    assert (
        client.post(
            "/admin/users",
            data=values,
            headers={"Origin": "https://foreign.invalid"},
        ).status_code
        == 403
    )
    assert client.post("/admin/users", data=values).status_code == 200
    assert not app.state.services.accounts.user("bob")["admin"]
    assert login(client, "alice").status_code == 303
    values["csrf"] = csrf(client.get("/"))
    assert client.post("/admin/users", data=values).status_code == 403
    assert (
        client.post(
            "/account/client-password", data={"csrf": values["csrf"]}
        ).status_code
        == 403
    )
    token = client.cookies[COOKIE]
    assert (
        client.post(
            "/logout", data={"csrf": values["csrf"]}, follow_redirects=False
        ).status_code
        == 303
    )
    assert app.state.services.accounts.session(token) is None


def test_link_is_bound_to_session_and_account_and_cannot_replay(service):
    client, app, metabrainz = service
    login(client)
    state = start_link(client)
    admin_cookie = client.cookies[COOKIE]
    login(client, "alice")  # Invalidates the old admin session and its flow.
    assert finish_link(client, state).status_code == 400
    assert not metabrainz.calls
    state = start_link(client)
    alice_cookie = client.cookies[COOKIE]
    second = TestClient(app)
    try:
        login(second)
        assert finish_link(second, state).status_code == 400
    finally:
        second.close()
    assert not metabrainz.calls
    assert finish_link(client, state).status_code == 303
    assert [call[0] for call in metabrainz.calls] == ["exchange", "userinfo"]
    assert finish_link(client, state).status_code == 400
    assert len(metabrainz.calls) == 2
    alice = app.state.services.accounts.user("alice")
    assert (alice["listenbrainz_name"], alice["link_status"]) == (
        "listener",
        "linked",
    )
    admin = app.state.services.accounts.user("admin")
    assert (admin["link_status"], admin["listenbrainz_tokens"]) == (
        "unlinked",
        None,
    )
    assert app.state.services.accounts.session(admin_cookie) is None
    assert app.state.services.accounts.session(alice_cookie)


def test_starting_a_link_redirects_to_metabrainz_with_pkce(service):
    client, app, metabrainz = service
    login(client)
    response = client.post(
        "/listenbrainz/link",
        data={"csrf": csrf(client.get("/"))},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert (location.scheme, location.netloc, location.path) == (
        "https",
        "metabrainz.org",
        "/oauth2/authorize",
    )
    query = parse_qs(location.query)
    callback = "http://testserver/listenbrainz/callback"
    assert {key: value[0] for key, value in query.items()} == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": callback,
        "scope": "profile listenbrainz:submit-listens",
        "state": query["state"][0],
        "code_challenge": query["code_challenge"][0],
        "code_challenge_method": "S256",
    }
    with app.state.services.database.connection() as connection:
        sealed = connection.execute(
            "SELECT verifier,expires FROM link_flows"
        ).fetchone()
    assert 595 <= sealed[1] - time.time() <= 600
    assert finish_link(client, query["state"][0]).status_code == 303
    _, code, redirect_uri, verifier = metabrainz.calls[0]
    assert (code, redirect_uri) == (CODE, callback)
    assert challenge(verifier) == query["code_challenge"][0]
    assert verifier not in response.headers["location"]
    assert sealed[0] != verifier
    assert app.state.services.accounts.decrypt(sealed[0]) == verifier
    assert metabrainz.calls[1] == ("userinfo", "fake-access-1")


def test_successful_link_shows_username_and_clean_address(
    service, monkeypatch
):
    client, app, _ = service
    started = []
    for name in ("sync", "mixes"):
        monkeypatch.setattr(
            getattr(app.state.services, name),
            "linked",
            lambda user_id, name=name: started.append((name, user_id)),
        )
    login(client)
    response = finish_link(client, start_link(client))
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    user = app.state.services.accounts.user("admin")
    assert started == [("sync", user["id"]), ("mixes", user["id"])]
    assert (user["listenbrainz_name"], user["link_status"]) == (
        "listener",
        "linked",
    )
    assert json.loads(
        app.state.services.accounts.decrypt(user["listenbrainz_tokens"])
    ) == {
        "access": "fake-access-1",
        "refresh": "fake-refresh-1",
        "expires": 1_800_003_600,
    }
    assert "fake-refresh-1" not in user["listenbrainz_tokens"]
    page = client.get("/")
    assert "ListenBrainz: <strong>listener</strong> (linked)" in page.text
    assert "Relink ListenBrainz</button>" in page.text
    for value in ("fake-access-1", "fake-refresh-1"):
        assert value not in page.text
    response = client.post(
        "/account/client-password", data={"csrf": csrf(page)}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "failure,status",
    [
        ("denied", 400),
        ("exchange", 502),
        ("expired-code", 502),
        ("userinfo", 502),
        ("outage", 502),
    ],
)
def test_denied_or_failed_link_shows_link_failed_page(
    service, failure, status
):
    client, app, metabrainz = service
    login(client)
    state = start_link(client)
    if failure == "denied":
        response = client.get(
            "/listenbrainz/callback",
            params={"error": "access_denied", "state": state},
            follow_redirects=False,
        )
        assert not metabrainz.calls
    else:
        metabrainz.respond(
            *{
                "exchange": ("exchange", ListenError("failed", 400)),
                "expired-code": ("exchange", ListenError("relink", 400)),
                "userinfo": ("userinfo", ListenError("relink", 403)),
                "outage": ("exchange", ListenError("pending", 503)),
            }[failure]
        )
        response = finish_link(client, state)
    assert response.status_code == status
    assert "ListenBrainz did not complete the link" in response.text
    for text in ("HTTP", "could not be reached", "revoked", "rejected"):
        assert text not in response.text
    user = app.state.services.accounts.user("admin")
    assert (user["link_status"], user["listenbrainz_name"]) == (
        "unlinked",
        None,
    )
    assert user["listenbrainz_tokens"] is None


def test_failed_relink_keeps_previous_link_and_revoked_page(service):
    client, app, metabrainz = service
    login(client)
    assert finish_link(client, start_link(client)).status_code == 303
    previous = app.state.services.accounts.user("admin")["listenbrainz_tokens"]
    state = start_link(client)
    metabrainz.respond("exchange", ListenError("pending", 503))
    response = finish_link(client, state, "b" * 32)
    assert response.status_code == 502
    user = app.state.services.accounts.user("admin")
    assert (user["link_status"], user["listenbrainz_tokens"]) == (
        "linked",
        previous,
    )
    assert finish_link(client, state, "b" * 32).status_code == 400
    app.state.services.accounts.mark_relink(user["id"])
    page = client.get("/").text
    assert "ListenBrainz access was revoked" in page
    assert "Relink ListenBrainz</button>" in page
    user = app.state.services.accounts.user("admin")
    assert (user["link_status"], user["listenbrainz_tokens"]) == (
        "relink",
        None,
    )


@pytest.mark.parametrize("outcome", ["renewed", "revoked"])
def test_linked_tokens_renew_or_ask_for_relink(service, outcome):
    client, app, metabrainz = service
    services = app.state.services
    assert services.listen_auth.oauth is metabrainz
    assert services.sync.auth is services.listen_auth
    login(client)
    assert finish_link(client, start_link(client)).status_code == 303
    user = services.accounts.user("admin")
    expired = TOKENS | {"refresh": "fake-refresh-1", "expires": 0}
    with services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET listenbrainz_tokens=? WHERE id=?",
            (services.accounts.encrypt(json.dumps(expired)), user["id"]),
        )
    if outcome == "renewed":
        bearer = client.portal.call(services.listen_auth.bearer, user["id"])
        assert bearer == "fake-access-2"
        page = client.get("/").text
        assert "ListenBrainz: <strong>listener</strong> (linked)" in page
        return
    # The user revoked lbbridge in their MetaBrainz application settings.
    metabrainz.respond("refresh", ListenError("relink", 400))
    with pytest.raises(ListenError) as raised:
        client.portal.call(services.listen_auth.bearer, user["id"])
    assert raised.value.state == "relink"
    page = client.get("/").text
    assert "ListenBrainz access was revoked" in page
    assert "Relink ListenBrainz</button>" in page
    assert services.accounts.user("admin")["listenbrainz_tokens"] is None


def test_expired_session_state_and_atomic_callback_claim(service):
    client, app, metabrainz = service
    login(client)
    store = app.state.services.accounts
    session = store.session(client.cookies[COOKIE])
    state = start_link(client)
    with store.repository.database.transaction() as connection:
        connection.execute("UPDATE link_flows SET expires=0")
    assert finish_link(client, state).status_code == 400
    assert not metabrainz.calls
    assert store.user("admin")["link_status"] == "unlinked"
    state = start_link(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: store.claim_link(state, session["token_hash"]),
                range(2),
            )
        )
    assert results.count(None) == 1
    assert [len(value) for value in results if value is not None] == [64]
    with store.repository.database.transaction() as connection:
        connection.execute("UPDATE sessions SET expires=0")
    assert finish_link(client, start_link.__name__).status_code == 401


@pytest.mark.parametrize("mechanism", ["plain", "hex", "token", "apiKey"])
def test_subsonic_authentication_and_rotation(service, mechanism):
    client, app, _ = service
    store = app.state.services.accounts
    user = store.user("alice")
    secret = store.rotate_client_secret(user["id"])
    if mechanism == "plain":
        auth = {"u": "alice", "p": secret}
    elif mechanism == "hex":
        auth = {"u": "alice", "p": "enc:" + secret.encode().hex()}
    elif mechanism == "token":
        auth = {
            "u": "alice",
            "s": "random-salt",
            "t": hashlib.md5(
                (secret + "random-salt").encode(), usedforsecurity=False
            ).hexdigest(),
        }
    else:
        auth = {"apiKey": secret}
    values = PARAMS | auth
    assert (
        client.get("/rest/ping", params=values).json()["subsonic-response"][
            "error"
        ]["code"]
        == 50
    )
    token = store.login("alice", PASSWORD, "test")
    store.finish_link(digest(token), "alice-lb", TOKENS)
    for path in ("/rest/ping", "/rest/ping.view"):
        response = client.get(path, params=values)
        assert response.json()["subsonic-response"]["status"] == "ok"
        response = client.post(path, data=values)
        assert response.json()["subsonic-response"]["status"] == "ok"
    xml = client.get("/rest/ping", params=values | {"f": "xml"})
    assert fromstring(xml.content).attrib["status"] == "ok"
    store.mark_relink(user["id"])
    assert (
        client.get("/rest/ping", params=values).json()["subsonic-response"][
            "status"
        ]
        == "ok"
    )
    store.finish_link(digest(token), "alice-lb", TOKENS)
    store.rotate_client_secret(user["id"])
    assert client.get("/rest/ping", params=values).json()["subsonic-response"][
        "error"
    ]["code"] in (40, 44)


def test_music_app_and_actions_require_a_listenbrainz_link(service):
    client, app, _ = service
    store = app.state.services.accounts
    user = store.user("alice")
    values = PARAMS | {"apiKey": store.rotate_client_secret(user["id"])}
    for method in ("ping", "search3"):
        response = client.get(
            f"/rest/{method}", params=values | {"query": "Daft Punk"}
        )
        assert response.json()["subsonic-response"]["error"] == {
            "code": 50,
            "message": "Link ListenBrainz in your Lastbridge browser account",
        }
    login(client, "alice")
    token = csrf(client.get("/"))
    for path in ("/library/retry", "/radio"):
        response = client.post(path, data={"csrf": token, "id": "song"})
        assert response.status_code == 403
        assert response.json() == {"detail": "Link ListenBrainz first"}
    with app.state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE users SET link_status='relink' WHERE id=?", (user["id"],)
        )
    response = client.get(
        "/rest/search3", params=values | {"query": "Daft Punk"}
    )
    assert response.json()["subsonic-response"]["status"] == "ok"
    assert "searchResult3" in response.json()["subsonic-response"]


def test_protocol_errors_and_browser_password_not_accepted(service):
    client, app, _ = service
    for auth, expected in (
        ({}, 40),
        ({"u": "admin", "p": PASSWORD}, 40),
        ({"u": "admin", "p": "enc:nothex"}, 40),
        ({"p": "one", "t": "two"}, 43),
        ({"apiKey": "unknown"}, 44),
        ({"apiKey": "unknown", "u": "alice"}, 43),
    ):
        response = client.get("/rest/ping", params=PARAMS | auth)
        assert (
            response.json()["subsonic-response"]["error"]["code"] == expected
        )
    login(client)
    assert (
        client.post(
            "/admin/users",
            content="csrf=a&csrf=b",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 400
    )
    assert client.post("/login", data={"huge": "x" * 5000}).status_code == 413
    token = app.state.services.accounts.login("admin", PASSWORD, "test")
    with app.state.services.database.transaction() as connection:
        connection.execute(
            "UPDATE sessions SET expires=0 WHERE token_hash=?",
            (digest(token),),
        )
    assert app.state.services.accounts.session(token) is None


def test_login_rate_limit_expires_and_is_shared_across_requests(tmp_path):
    store = make_accounts(tmp_path)
    store.create_user("alice", PASSWORD)
    with store.repository.database.transaction() as connection:
        connection.execute(
            "INSERT INTO login_limits VALUES(?,10,9999999999)",
            ("user:" + digest("alice"),),
        )
    assert store.login("alice", PASSWORD, "test") is None
    with store.repository.database.transaction() as connection:
        connection.execute("UPDATE login_limits SET expires=0")
    assert store.login("alice", PASSWORD, "test")


def test_lastfm_signature_and_only_valid_session_is_accepted(tmp_path):
    adapter = Lastfm("1" * 32, "2" * 32)
    observed = []

    def respond(request):
        observed.append(request)
        return httpx.Response(
            200,
            json={"session": {"name": "provider-user", "key": LASTFM_SESSION}},
        )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ) as client:
            return await adapter.exchange(client, LASTFM_TOKEN)

    assert asyncio.run(run()) == ("provider-user", LASTFM_SESSION)
    values = dict(observed[0].url.params)
    message = (
        "api_key"
        + "1" * 32
        + "methodauth.getSessiontoken"
        + LASTFM_TOKEN
        + "2" * 32
    )
    assert (
        values["api_sig"]
        == hashlib.md5(message.encode(), usedforsecurity=False).hexdigest()
    )
    assert observed[0].url.scheme == "https"
    assert "2" * 32 not in str(observed[0].url)


@pytest.mark.parametrize(
    "result", [{"error": 9}, {}, {"session": {"name": "name", "key": ""}}]
)
def test_lastfm_provider_errors_are_safe(tmp_path, result):

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=result)
            )
        ) as client:
            return await Lastfm("1" * 32, "2" * 32).exchange(
                client, LASTFM_TOKEN
            )

    with pytest.raises(LastfmError, match="start a new link"):
        asyncio.run(run())


def test_security_headers_secure_cookies_and_no_configuration_leaks(tmp_path):
    app = create_app(
        Settings(
            _env_file=None, data_dir=tmp_path, public_url="https://testserver"
        )
    )
    with TestClient(app, base_url="https://testserver") as client:
        response = client.get("/login")
        assert "Secure" in response.headers["set-cookie"]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "same-origin"
        assert (
            "frame-ancestors 'none'"
            in response.headers["content-security-policy"]
        )
        app.state.services.accounts.create_user(
            "admin", PASSWORD, bootstrap=True
        )
        policy = response.headers["content-security-policy"]
        assert "form-action 'self' https://metabrainz.org;" in policy
        assert "last.fm" not in policy
        login(client)
        page = client.get("/")
        assert "configure ListenBrainz linking" in page.text
        assert "/listenbrainz/link" not in page.text
        assert (
            client.post(
                "/listenbrainz/link", data={"csrf": csrf(page)}
            ).status_code
            == 503
        )
        response = client.get(
            "/listenbrainz/callback",
            params={"state": "s" * 43, "code": CODE},
        )
        assert response.status_code == 400


def test_management_bootstrap_and_reset_use_hidden_prompts(
    tmp_path, monkeypatch
):
    from lastbridge.manage import main

    monkeypatch.setenv("LASTBRIDGE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["manage", "bootstrap-admin", "admin"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda _: PASSWORD)
    main()
    assert make_accounts(tmp_path).user("admin")["admin"]
    monkeypatch.setattr("sys.argv", ["manage", "reset-password", "admin"])
    monkeypatch.setattr(
        "getpass.getpass", lambda _: "replacement browser password"
    )
    main()
    assert make_accounts(tmp_path).login(
        "admin", "replacement browser password", "test"
    )


@pytest.mark.parametrize("ending", ["logout", "expiry"])
def test_session_ending_during_provider_exchange_cannot_finish_link(
    service, monkeypatch, ending
):
    client, app, metabrainz = service
    login(client)
    state = start_link(client)
    session_token = client.cookies[COOKIE]
    original = metabrainz.userinfo

    async def userinfo(access_token):
        if ending == "logout":
            app.state.services.accounts.logout(session_token)
        else:
            with app.state.services.database.transaction() as connection:
                connection.execute("UPDATE sessions SET expires=0")
        return await original(access_token)

    monkeypatch.setattr(metabrainz, "userinfo", userinfo)
    assert finish_link(client, state).status_code == 400
    user = app.state.services.accounts.user("admin")
    assert (user["link_status"], user["listenbrainz_tokens"]) == (
        "unlinked",
        None,
    )


def test_account_page_escapes_provider_text_and_hides_other_user(service):
    client, app, _ = service
    login(client, "alice")
    store = app.state.services.accounts
    store.finish_link(
        digest(client.cookies[COOKIE]), "<script>user</script>", TOKENS
    )
    response = client.get("/")
    assert "&lt;script&gt;user&lt;/script&gt;" in response.text
    assert "<script>" not in response.text
    assert "Create user" not in response.text
    for value in (TOKENS["access"], TOKENS["refresh"]):
        assert value not in response.text
    assert "admin" not in response.text


def test_lastfm_network_error_does_not_expose_request_secrets(tmp_path):

    def fail(request):
        raise httpx.ReadTimeout(f"secret URL: {request.url}")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(fail)
        ) as client:
            return await Lastfm("1" * 32, "2" * 32).exchange(
                client, LASTFM_TOKEN
            )

    with pytest.raises(LastfmError) as error:
        asyncio.run(run())
    assert LASTFM_TOKEN not in str(error.value)
    assert "secret URL" not in str(error.value)


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.org/path",
        "https://u:p@example.org",
        "file:///tmp",
        "https://example.org?token=secret",
    ],
)
def test_public_origin_rejects_credentials_and_non_origin_urls(origin):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, public_url=origin)


@pytest.mark.parametrize(
    "key,secret",
    [
        ("sensitive-invalid-key", "2" * 32),
        ("1" * 32, "sensitive-invalid-secret"),
        ("1" * 32, ""),
        ("", "2" * 32),
    ],
)
def test_invalid_environment_credentials_are_rejected_safely(key, secret):
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, lastfm_api_key=key, lastfm_api_secret=secret)
    for value in (key, secret):
        if value:
            assert value not in str(error.value)


def test_empty_compose_credentials_are_optional():
    settings = Settings(
        _env_file=None, lastfm_api_key="", lastfm_api_secret=""
    )
    assert not Lastfm(
        settings.lastfm_api_key.get_secret_value(),
        settings.lastfm_api_secret.get_secret_value(),
    ).configured


def test_environment_credentials_enable_linking_and_are_redacted(
    tmp_path, monkeypatch
):
    client_id, secret = "metabrainz-client", "metabrainz-secret-value"
    monkeypatch.setenv("LASTBRIDGE_METABRAINZ_CLIENT_ID", client_id)
    monkeypatch.setenv("LASTBRIDGE_METABRAINZ_CLIENT_SECRET", secret)
    settings = Settings(_env_file=None, data_dir=tmp_path)
    assert secret not in repr(settings)
    assert secret not in settings.model_dump_json()
    app = create_app(settings)
    with TestClient(app) as client:
        metabrainz = app.state.services.metabrainz
        assert metabrainz.configured
        assert (metabrainz.client_id, metabrainz.client_secret) == (
            client_id,
            secret,
        )
        assert metabrainz.client is app.state.services.http_client
        assert secret not in repr(app.state.services)
        app.state.services.accounts.create_user(
            "admin", PASSWORD, bootstrap=True
        )
        login(client)
        response = client.get("/")
        assert "Link ListenBrainz</button>" in response.text
        assert "configure ListenBrainz linking" not in response.text
        assert secret not in response.text
        response = client.post(
            "/listenbrainz/link",
            data={"csrf": csrf(response)},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "client_id=metabrainz-client" in response.headers["location"]
        assert secret not in response.headers["location"]


def test_dotenv_credentials_are_loaded_locally(tmp_path, monkeypatch):
    monkeypatch.delenv("LASTBRIDGE_LASTFM_API_KEY", raising=False)
    monkeypatch.delenv("LASTBRIDGE_LASTFM_API_SECRET", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "LASTBRIDGE_LASTFM_API_KEY=" + "c" * 32 + "\n"
        "LASTBRIDGE_LASTFM_API_SECRET=" + "d" * 32 + "\n"
    )
    settings = Settings(_env_file=dotenv)
    assert settings.lastfm_api_key.get_secret_value() == "c" * 32
    assert settings.lastfm_api_secret.get_secret_value() == "d" * 32


def test_browser_form_origin_and_referrer_policy(service):
    client, _, _ = service
    response = client.get("/login")
    # no-referrer makes real browser navigation POSTs send Origin: null.
    # Preserve the origin for local forms; suppress external referrers instead.
    assert response.headers["referrer-policy"] == "same-origin"
    values = {
        "csrf": csrf(response),
        "username": "admin",
        "password": PASSWORD,
    }
    for origin in ("null", "http://foreign.invalid", "http://localhost:5274"):
        assert (
            client.post(
                "/login",
                data=values,
                headers={"Origin": origin},
                follow_redirects=False,
            ).status_code
            == 403
        )
    assert (
        client.post(
            "/login",
            data=values,
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        ).status_code
        == 303
    )


def test_opaque_authorization_code_is_exchanged_once(service):
    client, app, metabrainz = service
    login(client)
    state = start_link(client)
    code = "Synthetic_code-With.Chars~9/+="
    assert finish_link(client, state, code).status_code == 303
    assert metabrainz.calls[0][:2] == ("exchange", code)
    assert app.state.services.accounts.user("admin")["link_status"] == "linked"
    assert finish_link(client, state, code).status_code == 400
    assert len(metabrainz.calls) == 2


@pytest.mark.parametrize(
    "code", ["", "has whitespace", "bad\nvalue", "кирилиця", "x" * 4097]
)
def test_invalid_callback_code_does_not_consume_flow(service, code):
    client, _, metabrainz = service
    login(client)
    state = start_link(client)
    assert finish_link(client, state, code).status_code == 400
    assert not metabrainz.calls
    assert finish_link(client, state).status_code == 303


def test_opaque_non_hex_session_key_is_accepted_without_exposure():
    key = "Synthetic_session-Key_WithChars9"

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={"session": {"name": "provider-user", "key": key}},
                )
            )
        ) as client:
            return await Lastfm("1" * 32, "2" * 32).exchange(
                client, LASTFM_TOKEN
            )

    assert asyncio.run(run()) == ("provider-user", key)

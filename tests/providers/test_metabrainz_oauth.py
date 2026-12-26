import asyncio
import base64
import json
import logging
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from lastbridge.providers.agent import USER_AGENT
from lastbridge.providers.metabrainz.oauth import (
    MetaBrainz,
    challenge,
    new_verifier,
)
from lastbridge.shared.listening import ListenError

CLIENT_ID = "test-client-id"
SECRET = "test-client-secret-value"
CODE = "test-authorization-code"
ACCESS = "meba_test-access-token"
REFRESH = "test-refresh-token-1"
ROTATED = "test-refresh-token-2"
# RFC 7636 Appendix B.
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
CALLBACK = "https://music.example/listenbrainz/callback"
TOKENS = {
    "access_token": ACCESS,
    "token_type": "Bearer",
    "expires_in": 3600,
    "refresh_token": ROTATED,
    "scope": "profile listenbrainz:submit-listens",
}


def run(handler, method, *args, client_id=CLIENT_ID, secret=SECRET):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(record)
        ) as client:
            oauth = MetaBrainz(client, client_id, secret, clock=lambda: 1000)
            return await getattr(oauth, method)(*args)

    return asyncio.run(scenario()), seen


def answer(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


def raising(error):
    def handler(request):
        raise error("simulated", request=request)

    return handler


def form(request):
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def failure(handler, method, *args, **kwargs):
    with pytest.raises(ListenError) as error:
        run(handler, method, *args, **kwargs)
    return error.value


def test_pkce_challenge_matches_rfc_7636():
    assert challenge(VERIFIER) == CHALLENGE


def test_new_verifiers_are_random_and_valid():
    values = {new_verifier() for _ in range(20)}
    assert len(values) == 20
    for value in values:
        assert re.fullmatch(r"[A-Za-z0-9_-]{43,128}", value)
        challenge(value)


@pytest.mark.parametrize("value", ["short", "x" * 129, "a b" * 20])
def test_invalid_verifiers_are_rejected(value):
    with pytest.raises(ValueError):
        challenge(value)


def test_authorization_url_requests_code_with_s256_challenge():
    oauth = MetaBrainz(None, CLIENT_ID, SECRET)
    url = urlsplit(oauth.authorization_url(CALLBACK, "state-1", VERIFIER))
    assert (url.scheme, url.netloc, url.path) == (
        "https",
        "metabrainz.org",
        "/oauth2/authorize",
    )
    assert {k: v[0] for k, v in parse_qs(url.query).items()} == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": CALLBACK,
        "scope": "profile listenbrainz:submit-listens",
        "state": "state-1",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    assert SECRET not in oauth.authorization_url(CALLBACK, "s", VERIFIER)
    assert VERIFIER not in oauth.authorization_url(CALLBACK, "s", VERIFIER)


def test_configuration_and_repr_hide_the_secret():
    assert MetaBrainz(None, CLIENT_ID, SECRET).configured
    assert not MetaBrainz(None, CLIENT_ID, "").configured
    assert not MetaBrainz(None).configured
    assert SECRET not in repr(MetaBrainz(None, CLIENT_ID, SECRET))


def test_exchange_sends_code_verifier_with_basic_client_auth():
    tokens, (request,) = run(
        answer(TOKENS), "exchange", CODE, CALLBACK, VERIFIER
    )
    assert tokens == {"access": ACCESS, "refresh": ROTATED, "expires": 4600}
    assert request.method == "POST"
    assert str(request.url) == "https://metabrainz.org/oauth2/token"
    expected = base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
    assert request.headers["authorization"] == "Basic " + expected
    assert request.headers["user-agent"] == USER_AGENT
    assert form(request) == {
        "grant_type": "authorization_code",
        "code": CODE,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
    }


def test_basic_auth_form_encodes_credentials():
    _, (request,) = run(
        answer(TOKENS),
        "refresh",
        REFRESH,
        client_id="id:with space",
        secret="se/cret",
    )
    pair = base64.b64decode(
        request.headers["authorization"].removeprefix("Basic ")
    ).decode()
    assert pair == "id%3Awith%20space:se%2Fcret"


def test_refresh_returns_rotated_tokens():
    tokens, (request,) = run(answer(TOKENS), "refresh", REFRESH)
    assert tokens == {"access": ACCESS, "refresh": ROTATED, "expires": 4600}
    assert form(request) == {
        "grant_type": "refresh_token",
        "refresh_token": REFRESH,
    }
    assert request.headers["authorization"].startswith("Basic ")


def test_userinfo_reads_the_username_with_the_access_token():
    name, (request,) = run(
        answer({"sub": "12345", "username": "Some One"}), "userinfo", ACCESS
    )
    assert name == "Some One"
    assert request.method == "GET"
    assert str(request.url) == "https://metabrainz.org/oauth2/userinfo"
    assert request.headers["authorization"] == "Bearer " + ACCESS
    assert request.headers["user-agent"] == USER_AGENT


def test_revoke_sends_the_refresh_token():
    result, (request,) = run(
        lambda request: httpx.Response(200), "revoke", REFRESH
    )
    assert result is None
    assert str(request.url) == "https://metabrainz.org/oauth2/revoke"
    assert form(request) == {
        "token": REFRESH,
        "token_type_hint": "refresh_token",
    }
    assert request.headers["authorization"].startswith("Basic ")


REFRESHING = ("refresh", REFRESH)


@pytest.mark.parametrize(
    "handler,call,state,code",
    [
        (
            answer(
                {"error": "invalid_grant", "error_description": "used"}, 400
            ),
            REFRESHING,
            "relink",
            400,
        ),
        (
            answer({"error": "invalid_grant"}, 400),
            ("exchange", CODE, CALLBACK, VERIFIER),
            "relink",
            400,
        ),
        (answer({"error": "invalid_client"}, 401), REFRESHING, "failed", 401),
        (answer({"error": "busy"}, 503), REFRESHING, "pending", 503),
        (answer({"error": "slow"}, 429), REFRESHING, "pending", 429),
        (raising(httpx.ConnectError), REFRESHING, "pending", None),
        (raising(httpx.ReadTimeout), REFRESHING, "uncertain", None),
        (
            answer(TOKENS | {"refresh_token": None}),
            REFRESHING,
            "uncertain",
            None,
        ),
        (
            answer(TOKENS | {"access_token": "has space"}),
            REFRESHING,
            "uncertain",
            None,
        ),
        (
            answer(TOKENS | {"expires_in": "3600"}),
            REFRESHING,
            "uncertain",
            None,
        ),
        (
            answer(TOKENS | {"token_type": "mac"}),
            REFRESHING,
            "uncertain",
            None,
        ),
        (
            lambda request: httpx.Response(200, content=b" " * 70000),
            REFRESHING,
            "uncertain",
            None,
        ),
        (answer({}, 403), ("userinfo", ACCESS), "relink", 403),
        (answer({}, 401), ("userinfo", ACCESS), "relink", 401),
        (answer({}, 500), ("userinfo", ACCESS), "pending", 500),
        (answer({"username": ""}), ("userinfo", ACCESS), "pending", None),
        (answer({"username": "a\nb"}), ("userinfo", ACCESS), "pending", None),
        (answer({}, 500), ("revoke", REFRESH), "pending", 500),
        (answer({}, 400), ("revoke", REFRESH), "failed", 400),
    ],
)
def test_errors_map_to_link_states(handler, call, state, code):
    error = failure(handler, *call)
    assert (error.state, error.code) == (state, code)


def test_unconfigured_client_sends_nothing():
    for call in (REFRESHING, ("exchange", CODE, CALLBACK, VERIFIER)):
        with pytest.raises(ListenError) as error:
            run(answer(TOKENS), *call, client_id="", secret="")
        assert error.value.state == "failed"


def test_invalid_inputs_send_nothing():
    for call in (
        ("exchange", "bad code", CALLBACK, VERIFIER),
        ("refresh", "bad token"),
        ("userinfo", "bad token"),
    ):
        with pytest.raises(ListenError):
            run(answer(TOKENS), *call)
    result, seen = run(answer({}), "revoke", "bad token")
    assert result is None and not seen


def test_secrets_never_reach_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = (SECRET, CODE, VERIFIER, ACCESS, REFRESH, ROTATED)
    echo = json.dumps({"error": "invalid_grant", "error_description": SECRET})
    handlers = [
        lambda request: httpx.Response(400, content=echo.encode()),
        lambda request: httpx.Response(200, content=ROTATED.encode()),
        raising(httpx.ReadTimeout),
        answer({"error": REFRESH}, 500),
    ]
    messages = []
    for handler in handlers:
        for call in (
            ("exchange", CODE, CALLBACK, VERIFIER),
            REFRESHING,
            ("userinfo", ACCESS),
            ("revoke", REFRESH),
        ):
            try:
                run(handler, *call)
            except ListenError as error:
                messages.append(str(error))
                assert error.__cause__ is None
                assert error.__context__ is None or error.__suppress_context__
    text = "\n".join(messages + [r.getMessage() for r in caplog.records])
    for value in secrets:
        assert value not in text
    assert "metabrainz.org" not in "\n".join(messages)

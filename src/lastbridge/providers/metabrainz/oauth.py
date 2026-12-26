"""MetaBrainz OAuth 2.0: Authorization Code with PKCE.

lbbridge is a confidential client and authenticates with
client_secret_basic. Errors are ListenError states and never carry codes,
verifiers, tokens, the client secret, URLs or provider text.
"""

import asyncio
import base64
import hashlib
import json
import re
import secrets
import time
from urllib.parse import quote, urlencode

import httpx

from lastbridge.providers.agent import USER_AGENT
from lastbridge.shared.listening import ListenError

AUTHORIZE = "https://metabrainz.org/oauth2/authorize"
TOKEN = "https://metabrainz.org/oauth2/token"
USERINFO = "https://metabrainz.org/oauth2/userinfo"
REVOKE = "https://metabrainz.org/oauth2/revoke"
SCOPE = "profile listenbrainz:submit-listens"
MAX_BODY = 64 * 1024
TIMEOUT = 30
# Tokens are opaque; bound them to printable ASCII without spaces.
TOKEN_VALUE = re.compile(r"[\x21-\x7e]{1,4096}\Z")
VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}\Z")
UNSENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.WriteError,
    httpx.WriteTimeout,
)


class Malformed(Exception):
    pass


def new_verifier() -> str:
    """A PKCE code verifier: 64 unreserved characters."""
    return secrets.token_urlsafe(48)


def challenge(verifier: str) -> str:
    """The S256 PKCE challenge for a verifier (RFC 7636)."""
    if not VERIFIER.fullmatch(verifier):
        raise ValueError("invalid PKCE verifier")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def username(value):
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= 255
        or not value.isprintable()
        or value != value.strip()
    ):
        raise Malformed
    return value


class MetaBrainz:
    def __init__(
        self,
        client: httpx.AsyncClient | None,
        client_id: str = "",
        client_secret: str = "",
        clock=time.time,
    ) -> None:
        self.client, self.clock = client, clock
        self.client_id, self.client_secret = client_id, client_secret

    def __repr__(self) -> str:
        return f"MetaBrainz(configured={self.configured})"

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def authorization_url(self, redirect_uri, state, verifier) -> str:
        return (
            AUTHORIZE
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": self.client_id,
                    "redirect_uri": redirect_uri,
                    "scope": SCOPE,
                    "state": state,
                    "code_challenge": challenge(verifier),
                    "code_challenge_method": "S256",
                }
            )
        )

    def basic(self) -> str:
        # RFC 6749 2.3.1: form-encode both values before Basic encoding.
        pair = (
            quote(self.client_id, safe="")
            + ":"
            + quote(self.client_secret, safe="")
        )
        return "Basic " + base64.b64encode(pair.encode()).decode("ascii")

    async def send(self, method, url, *, data=None, bearer=None):
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if bearer is None:
            headers["Authorization"] = self.basic()
        else:
            headers["Authorization"] = "Bearer " + bearer
        try:
            async with (
                asyncio.timeout(TIMEOUT),
                self.client.stream(
                    method,
                    url,
                    data=data,
                    headers=headers,
                    follow_redirects=False,
                ) as response,
            ):
                status = response.status_code
                body = bytearray()
                async for chunk in response.aiter_bytes(16384):
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        raise Malformed
        except UNSENT:
            raise ListenError("pending") from None
        except httpx.HTTPError, TimeoutError, Malformed:
            raise ListenError("uncertain") from None
        return status, bytes(body)

    async def token(self, data):
        if not self.configured:
            raise ListenError("failed")
        status, body = await self.send("POST", TOKEN, data=data)
        if status == 429 or 500 <= status <= 599:
            raise ListenError("pending", status)
        if status != 200:
            try:
                error = json.loads(body)["error"]
            except ValueError, TypeError, KeyError:
                error = None
            if error == "invalid_grant":
                raise ListenError("relink", status)
            raise ListenError("failed", status)
        try:
            values = json.loads(body)
            access, refresh = values["access_token"], values["refresh_token"]
            expires_in = values["expires_in"]
            if (
                not isinstance(access, str)
                or not TOKEN_VALUE.fullmatch(access)
                or not isinstance(refresh, str)
                or not TOKEN_VALUE.fullmatch(refresh)
                or type(expires_in) is not int
                or not 1 <= expires_in <= 31_536_000
                or str(values.get("token_type", "")).casefold() != "bearer"
            ):
                raise Malformed
        except ValueError, TypeError, KeyError, Malformed:
            # The grant may be used up already; the caller decides.
            raise ListenError("uncertain") from None
        return {
            "access": access,
            "refresh": refresh,
            "expires": int(self.clock()) + expires_in,
        }

    async def exchange(self, code, redirect_uri, verifier):
        """Tokens for an authorization code from the callback."""
        if not isinstance(code, str) or not TOKEN_VALUE.fullmatch(code):
            raise ListenError("failed")
        challenge(verifier)
        return await self.token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            }
        )

    async def refresh(self, refresh_token):
        """New, rotated tokens; invalid_grant means the link is revoked."""
        if not isinstance(refresh_token, str) or not TOKEN_VALUE.fullmatch(
            refresh_token
        ):
            raise ListenError("relink")
        return await self.token(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )

    async def userinfo(self, access_token):
        """The MetaBrainz username for an access token."""
        if not isinstance(access_token, str) or not TOKEN_VALUE.fullmatch(
            access_token
        ):
            raise ListenError("relink")
        status, body = await self.send("GET", USERINFO, bearer=access_token)
        if status == 429 or 500 <= status <= 599:
            raise ListenError("pending", status)
        if status in (401, 403):
            raise ListenError("relink", status)
        if status != 200:
            raise ListenError("failed", status)
        try:
            return username(json.loads(body)["username"])
        except ValueError, TypeError, KeyError, Malformed:
            raise ListenError("pending") from None

    async def revoke(self, refresh_token):
        """Revoke a refresh token and the access tokens issued with it."""
        if not self.configured:
            raise ListenError("failed")
        if not isinstance(refresh_token, str) or not TOKEN_VALUE.fullmatch(
            refresh_token
        ):
            return
        status, _ = await self.send(
            "POST",
            REVOKE,
            data={"token": refresh_token, "token_type_hint": "refresh_token"},
        )
        if status == 429 or 500 <= status <= 599:
            raise ListenError("pending", status)
        if status != 200:
            raise ListenError("failed", status)

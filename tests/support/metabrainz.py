"""Scripted MetaBrainz OAuth server for feature tests; no network calls.

Refresh tokens rotate like the real server: each refresh returns a new
pair, and presenting a used refresh token revokes every token of the user.
"""

import copy

import pytest

from lastbridge.providers.metabrainz.oauth import MetaBrainz
from lastbridge.shared.listening import ListenError

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-value"


class FakeMetaBrainz:
    def __init__(
        self,
        username="listener",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        clock=lambda: 1_800_000_000,
    ):
        self.username, self.clock = username, clock
        self.real = MetaBrainz(None, client_id, client_secret)
        self.calls = []
        self.queued = {}
        self.issued = 0
        self.live = set()
        self.used = set()
        self.revoked = False

    @property
    def configured(self):
        return self.real.configured

    def authorization_url(self, redirect_uri, state, verifier):
        return self.real.authorization_url(redirect_uri, state, verifier)

    def respond(self, method, *results):
        """Queue results (values or exceptions) before the default."""
        if method not in ("exchange", "refresh", "userinfo", "revoke"):
            raise KeyError(method)
        self.queued.setdefault(method, []).extend(results)

    def scripted(self, method):
        queued = self.queued.get(method)
        if not queued:
            return None, False
        result = queued.pop(0)
        if isinstance(result, BaseException):
            raise copy.copy(result)
        return copy.deepcopy(result), True

    def issue(self):
        self.issued += 1
        refresh = f"fake-refresh-{self.issued}"
        self.live.add(refresh)
        return {
            "access": f"fake-access-{self.issued}",
            "refresh": refresh,
            "expires": int(self.clock()) + 3600,
        }

    async def exchange(self, code, redirect_uri, verifier):
        self.calls.append(("exchange", code, redirect_uri, verifier))
        result, found = self.scripted("exchange")
        if found:
            return result
        self.revoked = False
        return self.issue()

    async def refresh(self, refresh_token):
        self.calls.append(("refresh", refresh_token))
        result, found = self.scripted("refresh")
        if found:
            return result
        if refresh_token in self.used:
            # A reused refresh token looks like a leak: revoke everything.
            self.live.clear()
            self.revoked = True
            raise ListenError("relink", 400)
        if self.revoked or refresh_token not in self.live:
            raise ListenError("relink", 400)
        self.live.discard(refresh_token)
        self.used.add(refresh_token)
        return self.issue()

    async def userinfo(self, access_token):
        self.calls.append(("userinfo", access_token))
        result, found = self.scripted("userinfo")
        return result if found else self.username

    async def revoke(self, refresh_token):
        self.calls.append(("revoke", refresh_token))
        result, found = self.scripted("revoke")
        if found:
            return result
        self.live.discard(refresh_token)
        self.revoked = True


@pytest.fixture
def fake_metabrainz():
    return FakeMetaBrainz()

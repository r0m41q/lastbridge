import asyncio
import json
import logging
import time

from lastbridge.features.accounts.application.ports import (
    AccountStore,
    Cipher,
    TokenRefresher,
)
from lastbridge.shared.listening import ListenError

# Refresh when less than this many seconds of the access token remain.
EARLY = 60
# Reads per call; another read is needed only when the link changed.
ATTEMPTS = 3
logger = logging.getLogger(__name__)


def seal(cipher: Cipher, tokens: dict) -> str:
    return cipher.encrypt(
        json.dumps(
            {key: tokens[key] for key in ("access", "refresh", "expires")}
        )
    )


class ListenTokens:
    def __init__(
        self,
        repository: AccountStore,
        credentials: Cipher,
        oauth: TokenRefresher,
        clock=time.time,
    ):
        self.repository, self.credentials = repository, credentials
        self.oauth, self.clock = oauth, clock
        # One worker process, so an asyncio lock covers every refresh.
        self.locks: dict[int, asyncio.Lock] = {}

    async def bearer(self, user_id: int) -> str:
        """An access token valid for at least 60 more seconds.

        Raises ListenError: `relink` when the user must link again,
        `pending` when MetaBrainz should be asked again later.

        A refresh runs to its end even if the caller is cancelled, as by a
        deadline: MetaBrainz may already have replaced the refresh token,
        and sending the old one again revokes the link.
        """
        renewal = asyncio.create_task(self.renewed(user_id))
        # Its failure reaches the caller, unless the caller has given up.
        renewal.add_done_callback(
            lambda done: done.cancelled() or done.exception()
        )
        return await asyncio.shield(renewal)

    async def renewed(self, user_id: int) -> str:
        async with self.locks.setdefault(user_id, asyncio.Lock()):
            for _ in range(ATTEMPTS):
                sealed = self.repository.listen_tokens(user_id)
                if sealed is None:
                    raise ListenError("relink")
                tokens = json.loads(self.credentials.decrypt(sealed))
                if tokens["expires"] - self.clock() >= EARLY:
                    return tokens["access"]
                try:
                    fresh = await self.oauth.refresh(tokens["refresh"])
                except ListenError as error:
                    if error.state not in ("relink", "uncertain"):
                        # Refused or unreachable: the token is still unused.
                        raise ListenError("pending", error.code) from None
                    # Revoked, or possibly used up: never send it again.
                    if self.repository.revoke_tokens(user_id, sealed):
                        logger.warning(
                            "ListenBrainz link of user %d needs relinking",
                            user_id,
                        )
                        raise ListenError("relink", error.code) from None
                    continue
                if self.repository.replace_tokens(
                    user_id, sealed, seal(self.credentials, fresh)
                ):
                    return fresh["access"]
                # The link changed during the refresh; read it again.
            raise ListenError("pending")

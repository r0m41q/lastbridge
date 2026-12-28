from lastbridge.features.listen_sync.application.ports import (
    ListenAuth,
    ListenProvider,
    SyncStore,
)
from lastbridge.shared.listening import ListenError

# ListenError state -> report state. A refused or revoked link blocks the
# report until the user relinks the same account.
STATES = {
    "pending": "pending",
    "uncertain": "uncertain",
    "failed": "failed",
    "blocked": "blocked",
    "relink": "blocked",
}


def listen(job):
    """The listen ListenBrainz receives for one queued report."""
    return {
        "listened_at": job["timestamp"],
        "artist": job["artist"],
        "title": job["title"],
        "album": job["album"] or None,
        "duration_ms": job["duration"] * 1000 or None,
    }


class ReportDelivery:
    def __init__(
        self,
        repository: SyncStore,
        listens: ListenProvider,
        auth: ListenAuth,
        sent=None,
    ):
        self.repository, self.listens, self.auth = repository, listens, auth
        self.sent = sent

    async def deliver_one(self):
        claimed = self.repository.claim_delivery()
        if claimed is None:
            return False
        job, user = claimed
        if user is None:
            return True
        state, error = "sent", None
        try:
            token = await self.auth.bearer(user["id"])
            await self.listens.submit_listen(token, listen(job))
        except ListenError as failure:
            state, error = STATES[failure.state], str(failure)
            if failure.state == "relink":
                self.repository.invalidate(user)
        self.repository.complete_delivery(job, state, error)
        if state == "sent" and self.sent is not None:
            self.sent(job)
        return True

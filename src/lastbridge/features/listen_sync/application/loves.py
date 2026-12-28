from lastbridge.features.listen_sync.application.ports import (
    ListenAuth,
    ListenProvider,
    SyncStore,
)
from lastbridge.features.listen_sync.domain.loves import WAITING, feedback
from lastbridge.shared.listening import ListenError

RETRY = "ListenBrainz love change could not be confirmed; retry scheduled."


class LoveDelivery:
    def __init__(
        self, repository: SyncStore, listens: ListenProvider, auth: ListenAuth
    ):
        self.repository, self.listens, self.auth = repository, listens, auth

    async def deliver_one(self):
        claimed = self.repository.claim_love()
        if claimed is None:
            return False
        job, user = claimed
        if user is None:
            return True
        state, error, sent_msid = "sent", None, job["sent_msid"]
        try:
            token = await self.auth.bearer(user["id"])
            found = await self.listens.lookup(
                token, job["artist"], job["title"], job["album"]
            )
            identified = (
                found["recording_mbid"] if found else job["listen_mbid"]
            )
            plan = feedback(
                job["enabled"], identified, sent_msid, job["listen_msid"]
            )
            if plan is None:
                state, error = "blocked", WAITING
            else:
                calls, after = plan
                for score, field, value in calls:
                    await self.listens.set_feedback(
                        token, score, **{field: value}
                    )
                sent_msid = after
        except ListenError as failure:
            # Setting the desired love state is safe to repeat after an
            # ambiguous response, unlike adding a listen to history.
            if failure.state in ("pending", "uncertain"):
                state, error = "pending", RETRY
            else:
                state = "failed" if failure.state == "failed" else "blocked"
                error = str(failure)
            if failure.state == "relink":
                self.repository.invalidate(user)
        self.repository.complete_love(job, state, error, sent_msid)
        return True

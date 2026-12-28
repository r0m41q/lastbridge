"""Records what ListenBrainz made of the plays lbbridge sent.

Each active linked user gets a run every six hours. A run asks for the
listens at the times of the user's own sent plays, so listens from other
apps are never recorded. Run times and follow-ups live in memory: after a
restart every active user is checked once, and a lost follow-up is covered
by the next run.
"""

import heapq
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field

from lastbridge.features.listen_sync.application.ports import (
    ListenProvider,
    SyncStore,
)
from lastbridge.features.listen_sync.domain.checks import (
    FOLLOW_UPS,
    INTERVAL,
    LISTENS_PER_CHECK,
    SETTLE,
    match,
    select,
)
from lastbridge.shared.listening import ListenError
from lastbridge.shared.recordings import recording_key

DAY = 86400
# How often to look for users whose run is due.
SCAN = 60
logger = logging.getLogger(__name__)


@dataclass(order=True)
class FollowUp:
    due: float
    order: int
    user_id: int = field(compare=False)
    target: str = field(compare=False)
    play: dict = field(compare=False)


class ListenCheck:
    def __init__(
        self,
        repository: SyncStore,
        listens: ListenProvider,
        *,
        inactive_ttl: float = 7 * DAY,
        clock=time.time,
    ):
        self.repository, self.listens = repository, listens
        self.inactive_ttl, self.clock = inactive_ttl, clock
        self.last_run: dict[int, float] = {}
        self.requested: dict[int, None] = {}
        self.scan_at = -math.inf
        self.queue = deque()
        self.follow_ups: list[FollowUp] = []
        self.order = 0

    def request(self, user_id):
        """Check now: the user's run starts next, even when inactive."""
        self.requested[user_id] = None

    def sent(self, job):
        """Check a just-sent play soon when a love waits for the song."""
        key = recording_key(job["artist"], job["title"])
        if not self.repository.love_waiting(
            job["user_id"], job["target"], key
        ):
            return
        play = {
            "recording_key": key,
            "artist": job["artist"],
            "title": job["title"],
            "listened_at": job["timestamp"],
        }
        now = self.clock()
        for delay in FOLLOW_UPS:
            heapq.heappush(
                self.follow_ups,
                FollowUp(
                    now + delay,
                    self.order,
                    job["user_id"],
                    job["target"],
                    play,
                ),
            )
            self.order += 1

    async def check_one(self):
        """Check one play; False when nothing is due."""
        now = self.clock()
        if self.follow_ups and self.follow_ups[0].due <= now:
            due = heapq.heappop(self.follow_ups)
            try:
                await self.check(due.user_id, due.target, due.play, True)
            except ListenError as error:
                logger.info("Listen follow-up check failed: %s", error)
            return True
        if not self.queue:
            self.plan(now)
        if not self.queue:
            return False
        user_id, target, play = self.queue.popleft()
        try:
            await self.check(user_id, target, play)
        except ListenError as error:
            # The rest of this run waits for the user's next run.
            self.queue.clear()
            logger.info("Listen check stopped for user %d: %s", user_id, error)
        return True

    def plan(self, now):
        while not self.queue:
            user_id = self.next_user(now)
            if user_id is None:
                return
            self.last_run[user_id] = now
            name = self.repository.listen_name(user_id)
            if name is None:
                continue
            target = name.casefold()
            plays, recordings = self.repository.check_state(
                user_id, target, now - SETTLE
            )
            fresh, rechecks = select(plays, recordings)
            self.queue.extend(
                (user_id, target, play) for play in fresh + rechecks
            )

    def next_user(self, now):
        if self.requested:
            user_id = next(iter(self.requested))
            del self.requested[user_id]
            return user_id
        if now < self.scan_at:
            return None
        for user_id in self.repository.check_users(now - self.inactive_ttl):
            if now - self.last_run.get(user_id, -math.inf) >= INTERVAL:
                return user_id
        self.scan_at = now + SCAN
        return None

    async def check(self, user_id, target, play, follow_up=False):
        name = self.repository.listen_name(user_id)
        if name is None or name.casefold() != target:
            return
        if follow_up and self.repository.has_listen(user_id, target, play):
            return
        listens = await self.listens.listens(
            name, play["listened_at"] + 1, LISTENS_PER_CHECK
        )
        found = match(listens, play)
        # A follow-up that finds nothing leaves the play to the regular
        # run, which waits until ListenBrainz has had time to catch up.
        if found is None and follow_up:
            return
        self.repository.save_check(user_id, target, play, found, self.clock())

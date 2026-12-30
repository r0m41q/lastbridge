import asyncio

from lbbridge.features.discovery.application.filler import Filler
from lbbridge.features.discovery.application.lists import MixLists
from lbbridge.features.discovery.application.ports import (
    CatalogAccess,
    LibraryAccess,
    ListenAuth,
    ListenProvider,
    MixStore,
)
from lbbridge.features.discovery.domain.policy import DAY


class Mixes:
    def __init__(
        self,
        repository: MixStore,
        catalog: CatalogAccess,
        library: LibraryAccess,
        listens: ListenProvider,
        auth: ListenAuth,
        *,
        lookup_interval=120,
        refresh_interval=DAY,
        inactive_ttl=7 * DAY,
    ):
        self.repository = repository
        self.refresh_interval, self.inactive_ttl = (
            refresh_interval,
            inactive_ttl,
        )
        self.filler = Filler(
            repository,
            catalog,
            listens,
            auth,
            lookup_interval=lookup_interval,
            refresh_interval=refresh_interval,
            inactive_ttl=inactive_ttl,
        )
        self.task = None
        self.lists = MixLists(repository, catalog, library)

    def linked(self, user_id):
        if self.repository.linked(user_id):
            self.filler.wake.set()

    def touch(self, user_id):
        if self.repository.touch(user_id):
            self.filler.wake.set()

    def request(self, user_id):
        self.linked(user_id)
        self.touch(user_id)
        self.repository.request(user_id)
        self.filler.wake.set()

    def status(self, user_id):
        return self.repository.status(user_id)

    def without_playlist(self, user_id):
        return self.lists.without_playlist(user_id)

    def user(self, user_id):
        return self.repository.user(user_id)

    def local(self, user_id, target):
        return self.repository.local(user_id, target)

    def playlists(self, user, item_id=None):
        return self.lists.playlists(user, item_id)

    async def start(self):
        for user_id in self.repository.startup(self.refresh_interval):
            self.linked(user_id)
        self.task = asyncio.create_task(self.filler.run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

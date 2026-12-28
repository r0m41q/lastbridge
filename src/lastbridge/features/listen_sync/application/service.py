import asyncio
import contextlib
import time

from lastbridge.features.listen_sync.application.checks import (
    DAY,
    ListenCheck,
)
from lastbridge.features.listen_sync.application.delivery import (
    ReportDelivery,
)
from lastbridge.features.listen_sync.application.imports import LovedImports
from lastbridge.features.listen_sync.application.loves import LoveDelivery
from lastbridge.features.listen_sync.application.ports import (
    CatalogAccess,
    LibraryAccess,
    ListenAuth,
    ListenProvider,
    SecretCipher,
    SyncProvider,
    SyncStore,
)
from lastbridge.features.listen_sync.application.reporting import (
    prepare_report,
)
from lastbridge.features.listen_sync.application.worker import run


class ListenSync:
    def __init__(
        self,
        repository: SyncStore,
        catalog: CatalogAccess,
        library: LibraryAccess,
        remote: SyncProvider,
        cipher: SecretCipher,
        listens: ListenProvider,
        auth: ListenAuth,
        *,
        inactive_ttl: float = 7 * DAY,
        clock=time.time,
    ):
        self.repository, self.catalog, self.library, self.remote = (
            repository,
            catalog,
            library,
            remote,
        )
        self.listens, self.auth = listens, auth
        self.checks = ListenCheck(
            repository, listens, inactive_ttl=inactive_ttl, clock=clock
        )
        self.delivery = ReportDelivery(
            repository, listens, auth, sent=self.checks.sent
        )
        self.love_delivery = LoveDelivery(repository, remote, cipher)
        self.imports = LovedImports(repository, catalog, library, remote)
        self.tasks = []
        self.wake = asyncio.Event()

    def linked(self, user_id):
        if self.repository.linked(user_id):
            self.wake.set()

    def report(self, user, values):
        prepared, now = prepare_report(self.catalog, values)
        documents = self.library.decorate(user["id"], [s for s, _ in prepared])
        prepared = [
            (song, stamp)
            for song, (_, stamp) in zip(documents, prepared, strict=True)
        ]
        self.repository.record(user, values, prepared, now)
        if values.get("submission", "true") != "false":
            self.wake.set()

    def control(self, user_id, action):
        if action == "check-now":
            self.checks.request(user_id)
        else:
            self.repository.control(user_id, action)
        self.wake.set()

    def snapshot(self, user_id):
        return self.repository.snapshot(user_id)

    def loves(self, user_id):
        return self.repository.love_reports(user_id)

    def lastfm_ready(self):
        return self.remote.configured

    async def start(self):
        for user in self.repository.startup():
            self.linked(user["id"])
        self.tasks = [
            asyncio.create_task(self.loop(self.deliver_one)),
            asyncio.create_task(self.loop(self.import_one, self.lastfm_ready)),
            asyncio.create_task(self.loop(self.love_one, self.lastfm_ready)),
            asyncio.create_task(self.loop(self.check_one)),
        ]

    async def loop(self, operation, *ready):
        await run(self, operation, *ready)

    async def deliver_one(self):
        return await self.delivery.deliver_one()

    async def import_one(self):
        return await self.imports.import_one()

    async def love_one(self):
        return await self.love_delivery.deliver_one()

    async def check_one(self):
        return await self.checks.check_one()

    async def close(self):
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.tasks = []

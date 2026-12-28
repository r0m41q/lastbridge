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
    SyncStore,
)
from lastbridge.features.listen_sync.application.reporting import (
    prepare_report,
)
from lastbridge.features.listen_sync.application.worker import run
from lastbridge.features.listen_sync.domain.checks import unidentified


class ListenSync:
    def __init__(
        self,
        repository: SyncStore,
        catalog: CatalogAccess,
        library: LibraryAccess,
        listens: ListenProvider,
        auth: ListenAuth,
        *,
        inactive_ttl: float = 7 * DAY,
        clock=time.time,
    ):
        self.repository, self.catalog, self.library = (
            repository,
            catalog,
            library,
        )
        self.listens, self.auth = listens, auth
        self.checks = ListenCheck(
            repository, listens, inactive_ttl=inactive_ttl, clock=clock
        )
        self.delivery = ReportDelivery(
            repository, listens, auth, sent=self.checks.sent
        )
        self.love_delivery = LoveDelivery(repository, listens, auth)
        self.imports = LovedImports(repository, catalog, library, listens)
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

    def report_counts(self, user_id):
        return self.repository.report_counts(user_id)

    def unidentified(self, user_id):
        return unidentified(*self.repository.unidentified(user_id))

    async def start(self):
        for user in self.repository.startup():
            self.linked(user["id"])
        self.tasks = [
            asyncio.create_task(self.loop(self.deliver_one)),
            asyncio.create_task(self.loop(self.import_one)),
            asyncio.create_task(self.loop(self.love_one)),
            asyncio.create_task(self.loop(self.check_one)),
        ]

    async def loop(self, operation):
        await run(self, operation)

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

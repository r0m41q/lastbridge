from lastbridge.features.listen_sync.adapters.sqlite.repository import (
    SyncRepository,
)
from lastbridge.features.listen_sync.application.service import (
    ListenSync as ListenSyncService,
)


def make_sync(accounts, catalog, library, listens, auth):
    return ListenSyncService(
        SyncRepository(accounts.repository.database),
        catalog,
        library,
        listens,
        auth,
    )

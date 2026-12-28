from lastbridge.features.listen_sync.adapters.sqlite.repository import (
    SyncRepository,
)
from lastbridge.features.listen_sync.application.service import (
    ListenSync as ListenSyncService,
)
from lastbridge.providers.lastfm.session import LastfmSession


def make_sync(accounts, catalog, library, lastfm, client, listens, auth):
    return ListenSyncService(
        SyncRepository(accounts.repository.database),
        catalog,
        library,
        LastfmSession(lastfm, client),
        accounts,
        listens,
        auth,
    )

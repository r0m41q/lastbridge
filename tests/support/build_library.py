"""Explicit test composition using the production service and adapters."""

from lastbridge.features.library.adapters.sqlite.repository import (
    LibraryRepository,
)
from lastbridge.features.library.application.service import (
    Library as LibraryService,
)
from lastbridge.features.listen_sync.adapters.sqlite.loves import (
    LoveIntentWriter,
)


def make_library(accounts, catalog, policy):
    return LibraryService(
        LibraryRepository(
            accounts.repository.database, policy, LoveIntentWriter()
        ),
        catalog,
        policy,
    )

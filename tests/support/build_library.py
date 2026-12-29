"""Explicit test composition using the production service and adapters."""

from lbbridge.features.library.adapters.sqlite.repository import (
    LibraryRepository,
)
from lbbridge.features.library.application.service import (
    Library as LibraryService,
)
from lbbridge.features.listen_sync.adapters.sqlite.loves import (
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

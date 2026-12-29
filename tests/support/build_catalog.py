"""Explicit test composition using the production service and adapters."""

from lbbridge.features.catalog.adapters.http.artwork import ArtworkLookup
from lbbridge.features.catalog.adapters.sqlite.extras import (
    ArtistExtrasRepository,
)
from lbbridge.features.catalog.adapters.sqlite.repository import (
    CatalogRepository,
)
from lbbridge.features.catalog.adapters.subsonic.documents import (
    client_document,
)
from lbbridge.features.catalog.adapters.youtube.documents import (
    MetadataDocuments,
)
from lbbridge.features.catalog.adapters.youtube.provider import (
    MetadataProvider,
)
from lbbridge.features.catalog.application.service import (
    Catalog as CatalogService,
)


def make_catalog(accounts, provider=None):
    repository = CatalogRepository(
        accounts.repository.database, client_document
    )
    return CatalogService(
        repository,
        provider if provider is not None else MetadataProvider(),
        MetadataDocuments(repository),
        ArtworkLookup(repository),
        ArtistExtrasRepository(repository.database),
    )

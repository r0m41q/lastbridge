"""Explicit test composition using the production service and adapters."""

from lbbridge.features.radio.adapters.catalog import RadioCatalog
from lbbridge.features.radio.adapters.sqlite.repository import (
    RadioRepository,
)
from lbbridge.features.radio.application.service import Radio as RadioService


def make_radio(accounts, catalog, library, listens, auth):
    return RadioService(
        RadioRepository(accounts.repository.database),
        RadioCatalog(catalog),
        library,
        listens,
        auth,
    )

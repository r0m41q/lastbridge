"""Explicit test composition using the production service and adapters."""

from lastbridge.features.radio.adapters.catalog import RadioCatalog
from lastbridge.features.radio.adapters.sqlite.repository import (
    RadioRepository,
)
from lastbridge.features.radio.application.service import Radio as RadioService


def make_radio(accounts, catalog, library, listens, auth):
    return RadioService(
        RadioRepository(accounts.repository.database),
        RadioCatalog(catalog),
        library,
        listens,
        auth,
    )

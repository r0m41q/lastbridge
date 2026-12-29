"""Shared fixtures have one registration point, independent of test modules."""

pytest_plugins = (
    "support.accounts",
    "support.catalog",
    "support.artists",
    "support.audio",
    "support.library",
    "support.history",
    "support.sync",
    "support.listen_check",
    "support.radio",
    "support.mixes",
    "support.imports",
    "support.corrections",
    "support.enrichment",
    "support.listenbrainz",
    "support.metabrainz",
    "support.mix_filler",
)

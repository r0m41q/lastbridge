"""Assemble the feature-owned method registrations."""

from lbbridge.features.accounts.adapters.subsonic.handlers import (
    HANDLERS as accounts,
)
from lbbridge.features.catalog.adapters.subsonic.handlers import (
    HANDLERS as catalog,
)
from lbbridge.features.library.adapters.subsonic.albums import (
    HANDLERS as library_albums,
)
from lbbridge.features.library.adapters.subsonic.handlers import (
    HANDLERS as library,
)
from lbbridge.features.listen_sync.adapters.subsonic.handlers import (
    HANDLERS as listen_sync,
)
from lbbridge.features.lyrics.adapters.subsonic.handlers import (
    HANDLERS as lyrics,
)
from lbbridge.features.playback.adapters.subsonic.handlers import (
    HANDLERS as playback,
)
from lbbridge.features.playback.adapters.subsonic.queue import (
    HANDLERS as play_queue,
)
from lbbridge.features.playlists.adapters.subsonic.handlers import (
    HANDLERS as playlists,
)
from lbbridge.features.radio.adapters.subsonic.handlers import (
    HANDLERS as radio,
)
from lbbridge.features.radio.adapters.subsonic.stations import (
    HANDLERS as stations,
)

RADIO_STATION_METHODS = frozenset(stations)

HANDLERS = {
    **catalog,
    **lyrics,
    **listen_sync,
    **radio,
    **stations,
    **library,
    **accounts,
    **playlists,
    **playback,
    **play_queue,
    **library_albums,
}

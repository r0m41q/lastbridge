"""Public playlist identity and normalized import results."""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from lastbridge.shared.errors import CatalogError

DAY = 86400
MAX_ENTRIES = 1000
PLAYLIST_ID = r"(?:PL|OLAK5uy_|RDCLAK)[A-Za-z0-9_-]{8,120}"


@dataclass(frozen=True)
class Snapshot:
    title: str
    entries: list[dict]


def normalized_entries(entries):
    return [
        entry
        | {
            "source_key": entry.get("source_key")
            or f"unavailable:{entry['position']}",
        }
        for entry in entries
    ]


def reviewed_entries(entries, decisions):
    return [
        entry
        | {
            "song_id": decision["song_id"],
            "reason": None,
            **({"skipped": True} if decision.get("skipped") else {}),
            "reviewed": True,
        }
        if (decision := decisions.get(entry.get("source_key")))
        else entry
        for entry in entries
    ]


def refresh_days(value):
    if (
        not isinstance(value, str)
        or len(value) > 5
        or not value.isascii()
        or not value.isdecimal()
        or not 1 <= int(value) <= 36500
    ):
        raise CatalogError(10, "Refresh interval must be 1–36500 days")
    return int(value)


def retired_source(value):
    """Whether this was once a way to name a Last.fm playlist."""
    if not isinstance(value, str) or len(value) > 2048:
        return False
    value = value.strip()
    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return False
    return (
        re.fullmatch(r"[0-9]+", value) is not None
        or host == "last.fm"
        or host.endswith(".last.fm")
    )


def playlist_source(value):
    if retired_source(value):
        raise CatalogError(10, "Last.fm playlists can no longer be imported")
    try:
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError
        value = value.strip()
        if re.fullmatch(PLAYLIST_ID, value):
            return value
        url = urlsplit(value)
        query = parse_qs(url.query)
        (source,) = query.get("list", [])
        if (
            url.scheme != "https"
            or url.hostname
            not in {"music.youtube.com", "www.youtube.com", "youtube.com"}
            or url.port not in (None, 443)
            or url.username is not None
            or url.password is not None
            or url.path != "/playlist"
            or url.fragment
            or not re.fullmatch(PLAYLIST_ID, source)
        ):
            raise ValueError
        return source
    except ValueError, AttributeError, TypeError:
        raise CatalogError(10, "Enter a YouTube playlist URL or ID") from None

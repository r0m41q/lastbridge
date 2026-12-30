"""What each mix could contain, read from ListenBrainz.

Every source gives (artist, title) pairs in the order the mix should try
them, followed by the first listed artist when it is not the whole credit;
match() finds the playable songs of one. A ListenBrainz failure
is raised, never returned as an empty source: the caller then keeps the
mix it already has.
"""

from itertools import zip_longest

from lbbridge.features.discovery.application.ports import (
    CatalogAccess,
    ListenProvider,
)
from lbbridge.features.discovery.domain.models import Known, TasteSample
from lbbridge.features.discovery.domain.policy import JAMS, key, unique
from lbbridge.shared.listening import ListenError
from lbbridge.shared.recordings import normalize

TOP_ARTISTS = 3
SIMILAR_USERS = 3
# The less popular half of each artist's songs; 100 is the most popular.
POPULARITY = (0, 50)


def candidate(row):
    artist, title = row["artist"], row["title"]
    first = row.get("first_artist")
    if first and normalize(first) != normalize(artist):
        return artist, title, first
    return artist, title


def pairs(rows):
    return unique([candidate(row) for row in rows])


def interleave(groups):
    """The first row of each group, then the second of each, and so on."""
    turns = zip_longest(*groups)
    return [row for turn in turns for row in turn if row is not None]


def unheard(rows, known):
    return [
        pair
        for pair in pairs(
            row
            for row in rows
            if row["recording_mbid"] not in known.recordings
        )
        if key(pair) not in known.songs
    ]


async def named(listens, rows):
    """The rows with ListenBrainz's artist and title, where it has them."""
    names = await listens.recordings_metadata(
        [row["recording_mbid"] for row in rows]
    )
    return [
        row | names[row["recording_mbid"]]
        for row in rows
        if row["recording_mbid"] in names
    ]


async def known_songs(
    listens: ListenProvider, name: str, sample: TasteSample
) -> Known:
    """Everything discovery mixes leave out: the user's local plays, saved,
    loved and removed songs, and their ListenBrainz all-time top songs."""
    top = await listens.top_recordings(name, "all_time", 1000)
    return Known(
        sample.known | sample.removed | {key(pair) for pair in pairs(top)},
        {row["recording_mbid"] for row in top} - {None},
    )


async def jams(
    listens: ListenProvider, name: str, previous: dict[str, dict]
) -> dict[str, dict]:
    """{kind: {"mbid", "tracks"}} of the newest playlist of each type.

    `previous` is the last result. ListenBrainz publishes every new playlist
    under a new MBID, so one that is still the newest is not read again.
    """
    newest = {}
    for row in await listens.created_for(name):
        kind, created = row["source_patch"], row["created"] or 0
        if kind in JAMS and (
            kind not in newest or created > (newest[kind]["created"] or 0)
        ):
            newest[kind] = row
    result = {}
    for kind, row in newest.items():
        stored = previous.get(kind)
        if stored and stored["mbid"] == row["mbid"]:
            result[kind] = stored
            continue
        tracks = pairs(await listens.playlist(row["mbid"]))
        result[kind] = {"mbid": row["mbid"], "tracks": tracks}
    return result


async def recommended(
    listens: ListenProvider, name: str, known: Known
) -> list[tuple[str, ...]]:
    rows = await listens.recommendations(name, 200)
    rows = sorted(rows, key=lambda row: -row["score"])
    return unheard(await named(listens, rows), known)


async def similar_artists(
    listens: ListenProvider, name: str, token: str, known: Known
) -> list[tuple[str, ...]]:
    """Songs by artists similar to the top artists, never by a top artist.
    LB Radio answers only signed-in users: token is the mix owner's."""
    top = await listens.top_artists(name, "half_yearly", TOP_ARTISTS)
    top_ids = {row["artist_mbid"] for row in top} - {None}
    top_names = {normalize(row["artist"]) for row in top}
    groups = []
    for seed in top:
        if seed["artist_mbid"] is None:
            continue
        artists = {}
        for row in await listens.radio_artist(
            token, seed["artist_mbid"], "hard", 10, 3, *POPULARITY
        ):
            artists.setdefault(row["artist_mbid"], []).append(row)
        groups.append(interleave(artists.values()))
    return unheard(
        [
            row
            for row in await named(listens, interleave(groups))
            if top_ids.isdisjoint([row["artist_mbid"], *row["artist_mbids"]])
            and normalize(row["artist"]) not in top_names
        ],
        known,
    )


async def similar_listeners(
    listens: ListenProvider, name: str, known: Known
) -> list[tuple[str, ...]]:
    """Last month's top songs of the users with the closest taste."""
    groups = []
    for other in (await listens.similar_users(name))[:SIMILAR_USERS]:
        try:
            groups.append(
                await listens.top_recordings(other["user_name"], "month", 50)
            )
        except ListenError as failure:
            # The account was deleted or renamed after ListenBrainz last
            # compared users.
            if failure.code != 404:
                raise
    return unheard(interleave(groups), known)


async def fresh_releases(
    listens: ListenProvider, name: str
) -> list[tuple[str, ...]]:
    """Releases of the last 14 days, newest first: (artist, album title).

    Known songs are left out once an album's tracks are found. A release
    named like a known song may still hold new ones.
    """
    rows = await listens.fresh_releases(name, 14)
    rows = sorted(rows, key=lambda row: row["release_date"], reverse=True)
    return pairs(rows)


async def match(
    catalog: CatalogAccess, kind: str, candidate: tuple[str, ...]
) -> list[dict]:
    """The playable songs of one candidate: a release has several."""
    if kind == "fresh-releases":
        return await catalog.match_album(*candidate)
    return [await catalog.match_loved(*candidate)]

"""Which plays a listen check asks ListenBrainz about, without I/O.

A check looks up lbbridge's own sent plays by their time, so it only ever
records what ListenBrainz made of those plays.
"""

from lastbridge.shared.recordings import recording_key

# Every active linked user is checked this often.
INTERVAL = 6 * 3600
# A report must be this old before its play is checked.
SETTLE = 3600
NEW_PER_RUN = 50
RECHECKS_PER_RUN = 20
# Checks after sending a play of a song whose love waits for that play.
FOLLOW_UPS = (120, 600)
# Listens fetched for one play: the play itself and its neighbours.
LISTENS_PER_CHECK = 5
WAITING = "Waiting for a play of this song to reach ListenBrainz."


def latest_plays(plays):
    """The newest play of each song, keyed by recording key."""
    latest = {}
    for play in plays:
        key = recording_key(play["artist"], play["title"])
        if key in latest and latest[key]["listened_at"] >= play["listened_at"]:
            continue
        latest[key] = {
            "recording_key": key,
            "artist": play["artist"],
            "title": play["title"],
            "listened_at": play["listened_at"],
        }
    return latest


def select(plays, recordings, new=NEW_PER_RUN, rechecks=RECHECKS_PER_RUN):
    """The plays one run checks.

    First up to `new` songs never checked, or whose checked play was missing
    and that were played again since, oldest play first. Then up to
    `rechecks` songs ListenBrainz could not identify, least recently
    checked first, so links made on listenbrainz.org are noticed. Each
    entry is the song's latest play.
    """
    latest = latest_plays(plays)
    known = {row["recording_key"]: row for row in recordings}
    fresh = sorted(
        (
            play
            for key, play in latest.items()
            if key not in known
            or (
                known[key]["recording_msid"] is None
                and known[key]["listened_at"] < play["listened_at"]
            )
        ),
        key=lambda play: (play["listened_at"], play["recording_key"]),
    )[:new]
    unidentified = sorted(
        (
            row
            for key, row in known.items()
            if row["recording_msid"] and not row["recording_mbid"]
            if key in latest
        ),
        key=lambda row: (row["checked"], row["recording_key"]),
    )[:rechecks]
    return fresh, [latest[row["recording_key"]] for row in unidentified]


def match(listens, play):
    """The listen of this play: the same time and casefolded title."""
    title = play["title"].strip().casefold()
    for listen in listens:
        if (
            listen["listened_at"] == play["listened_at"]
            and (listen["title"] or "").casefold() == title
        ):
            return listen
    return None

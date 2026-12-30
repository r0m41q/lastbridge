from lbbridge.shared.recordings import recording_key

# ListenBrainz's names for its playlist types are also the mix kinds.
JAMS = ("daily-jams", "weekly-jams", "weekly-exploration")
# Mixes that leave out the songs the user already knows.
DISCOVERY = (
    "recommended",
    "similar-artists",
    "similar-listeners",
    "fresh-releases",
)
# Every mix, in the order clients list them: kind -> (name, description).
# A kind is part of its playlist's ID, so it never changes.
POLICIES = {
    "daily-jams": (
        "Daily Jams",
        "The Daily Jams playlist ListenBrainz makes for you.",
    ),
    "weekly-jams": (
        "Weekly Jams",
        "The Weekly Jams playlist ListenBrainz makes for you.",
    ),
    "weekly-exploration": (
        "Weekly Exploration",
        "The Weekly Exploration playlist ListenBrainz makes for you.",
    ),
    "recommended": (
        "Recommended for You",
        "ListenBrainz's recommendations for you, without songs you know.",
    ),
    "similar-artists": (
        "Similar Artists Radio",
        "Less popular songs by artists similar to your top ListenBrainz "
        "artists, without songs you know.",
    ),
    "similar-listeners": (
        "From Listeners Like You",
        "Last month's top songs of the ListenBrainz users with taste closest "
        "to yours, without songs you know.",
    ),
    "fresh-releases": (
        "Fresh Releases",
        "New releases of the last 14 days by artists you listen to on "
        "ListenBrainz, without songs you know.",
    ),
    "loved": (
        "Loved Tracks",
        "Matched ListenBrainz loves still saved in your library.",
    ),
}
# Said of a jams mix while ListenBrainz has no playlist of its type.
NO_PLAYLIST = (
    "ListenBrainz makes it once it has enough of your listening history."
)
# Daily Jams alone is made only for followers of this account.
TROI_BOT = "https://listenbrainz.org/user/troi-bot/"
FOLLOW = "It makes Daily Jams only for users who follow"
DAY = 86400
COOLDOWN = 300


def key(row):
    """Which recording a candidate is: its artist credit and title."""
    return recording_key(*row[:2])


def unique(rows):
    seen, result = set(), []
    for row in rows:
        identity = key(row)
        if identity not in seen:
            seen.add(identity)
            result.append(tuple(row))
    return result

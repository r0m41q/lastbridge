from uuid import UUID

SEED, SIMILAR = (str(UUID(int=i)) for i in (90_001, 90_002))
JAMS = ("daily-jams", "weekly-jams", "weekly-exploration")


def mbid(index):
    return str(UUID(int=index))


def listed(pair):
    """The first artist of a song scripted as (artist, title, first)."""
    return {"first_artist": pair[2]} if len(pair) > 2 else {}


def pairs(group, count, first=1):
    return [
        (f"{group} artist", f"{group} {i}")
        for i in range(first, first + count)
    ]


class Offer:
    """Scripts ListenBrainz so that each mix's source offers given songs."""

    def __init__(self, fake):
        self.fake = fake
        self.names = {}  # recording MBID -> (artist, title)
        self.created = {}  # user name or None for anyone -> playlists
        self.playlists = {}
        self.heard = []  # the user's all-time top recordings
        self.neighbour = []
        fake.default("created_for", self.created_for)
        fake.default("playlist", self.playlists.__getitem__)
        fake.default("recordings_metadata", self.metadata)
        fake.default("top_recordings", self.top_recordings)

    def recording(self, pair):
        identifier = mbid(len(self.names) + 1)
        self.names[identifier] = pair
        return identifier

    def metadata(self, recordings):
        return {
            recording: {
                "title": self.names[recording][1],
                "artist": self.names[recording][0],
                "album": None,
                "artist_mbids": [SIMILAR],
            }
            | listed(self.names[recording])
            for recording in recordings
            if recording in self.names
        }

    def created_for(self, name):
        return self.created.get(name, []) + self.created.get(None, [])

    def top_recordings(self, name, period, count):
        rows = self.neighbour if name == "neighbour" else self.heard
        return [
            {
                "artist": artist,
                "title": title,
                "album": None,
                "recording_mbid": self.recording((artist, title)),
            }
            for artist, title in rows
        ]

    def jams(self, kind, songs, name=None):
        """A playlist newer than every earlier one."""
        playlist = mbid(1_000_000 + len(self.playlists))
        self.created.setdefault(name, []).append(
            {
                "mbid": playlist,
                "source_patch": kind,
                "created": len(self.playlists),
                "title": kind,
            }
        )
        self.playlists[playlist] = [
            {
                "recording_mbid": self.recording(pair),
                "title": pair[1],
                "artist": pair[0],
                "album": None,
            }
            | listed(pair)
            for pair in songs
        ]

    def recommended(self, songs):
        self.fake.default(
            "recommendations",
            [
                {"recording_mbid": self.recording(pair), "score": 1 - i / 1e3}
                for i, pair in enumerate(songs)
            ],
        )

    def similar_artists(self, songs):
        self.fake.default(
            "top_artists",
            [{"artist": "Seed", "artist_mbid": SEED, "listen_count": 9}],
        )
        self.fake.default(
            "radio_artist",
            [
                {
                    "recording_mbid": self.recording(pair),
                    "artist_mbid": SIMILAR,
                    "artist": pair[0],
                    "listen_count": 1,
                }
                for pair in songs
            ],
        )

    def similar_listeners(self, songs):
        self.fake.default(
            "similar_users", [{"user_name": "neighbour", "similarity": 0.9}]
        )
        self.neighbour = list(songs)

    def releases(self, albums):
        """(artist, title) of each new release, newest first."""
        self.fake.default(
            "fresh_releases",
            [
                {
                    "artist": artist,
                    "title": title,
                    "release_date": f"2026-12-{28 - i:02d}",
                    "release_mbid": None,
                    "artist_mbids": [],
                }
                for i, (artist, title) in enumerate(albums)
            ],
        )

    def fresh_releases(self, catalog, albums):
        """{(artist, title): songs}, newest first."""
        self.releases(albums)
        catalog.albums.update(albums)

    def everything(self, catalog, count, releases=1):
        """Every source offers `count` songs of its own, and `releases`
        albums of 10 songs come out."""
        for kind in JAMS:
            self.jams(kind, pairs(kind, count))
        self.recommended(pairs("recommended", count))
        self.similar_artists(pairs("similar", count))
        self.similar_listeners(pairs("neighbour", count))
        self.fresh_releases(
            catalog,
            {
                ("fresh artist", f"Album {i}"): pairs(f"album {i}", 10)
                for i in range(releases)
            },
        )

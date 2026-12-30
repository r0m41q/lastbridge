import asyncio
import json
from uuid import UUID

import pytest
from support.catalog import ALBUM, CREDITS, SONG

from lbbridge.features.discovery.application import sources
from lbbridge.features.discovery.domain.models import Known, TasteSample
from lbbridge.features.discovery.domain.policy import key
from lbbridge.shared.errors import ProviderError
from lbbridge.shared.listening import ListenError
from lbbridge.shared.recordings import recording_key

NAME = "listener"
TOKEN = "listener-access-token"
NOTHING = Known(set(), set())
MASSIVE, TRICKY, PORTISHEAD = (str(UUID(int=i)) for i in (901, 902, 903))


def mbid(index):
    return str(UUID(int=index))


def song(index, artist="Artist", **changes):
    return {
        "artist": artist,
        "title": f"Song {index}",
        "album": None,
        "recording_mbid": mbid(index),
    } | changes


def pairs(*indexes, artist="Artist"):
    return [(artist, f"Song {index}") for index in indexes]


def created(kind, index, at):
    return {
        "mbid": mbid(index),
        "source_patch": kind,
        "created": at,
        "title": f"{kind} for {NAME}",
    }


def radio(index, artist_mbid, artist):
    return {
        "recording_mbid": mbid(index),
        "artist_mbid": artist_mbid,
        "artist": artist,
        "listen_count": 1,
    }


def top_artist(artist, artist_mbid):
    return {"artist": artist, "artist_mbid": artist_mbid, "listen_count": 9}


def name_recordings(fake, rows):
    """Answer metadata requests with {index: (artist, artist MBIDs)}."""

    def answer(recordings):
        return {
            mbid(index): {
                "title": f"Song {index}",
                "artist": artist,
                "album": None,
                "artist_mbids": list(artists),
            }
            for index, (artist, artists) in rows.items()
            if mbid(index) in recordings
        }

    fake.default("recordings_metadata", answer)


def read(function, *args):
    return asyncio.run(function(*args))


def arguments(fake, method):
    return [call.args for call in fake.methods(method)]


# Daily Jams, Weekly Jams and Weekly Exploration


def test_newest_playlist_of_each_type_in_its_order(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "created_for",
        [
            created("weekly-jams", 1, 100),
            created("weekly-jams", 2, 300),
            created("weekly-jams", 3, 200),
            created("daily-jams", 4, 50),
            # A playlist without a readable date is never the newest.
            created("daily-jams", 5, None),
            # Published at the same time: the one ListenBrainz lists first.
            created("weekly-exploration", 8, 400),
            created("weekly-exploration", 9, 400),
            created("top-discoveries-for-year", 6, 900),
            created(None, 7, 900),
        ],
    )
    tracks = {
        mbid(2): [song(9), song(3), song(5), song(3)],
        mbid(4): [song(8)],
        mbid(8): [song(6)],
    }
    fake.default("playlist", tracks.__getitem__)
    assert read(sources.jams, fake, NAME, {}) == {
        "weekly-jams": {"mbid": mbid(2), "tracks": pairs(9, 3, 5)},
        "daily-jams": {"mbid": mbid(4), "tracks": pairs(8)},
        "weekly-exploration": {"mbid": mbid(8), "tracks": pairs(6)},
    }
    assert arguments(fake, "created_for") == [(NAME,)]
    assert sorted(arguments(fake, "playlist")) == [
        (mbid(2),),
        (mbid(4),),
        (mbid(8),),
    ]


def test_only_a_changed_playlist_is_read_again(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "created_for",
        [created("weekly-jams", 1, 100), created("daily-jams", 2, 100)],
    )
    fake.default("playlist", [song(1), song(2)])
    first = read(sources.jams, fake, NAME, {})
    # The previous result comes back from the stored profile.
    stored = json.loads(json.dumps(first))
    fake.calls.clear()
    again = read(sources.jams, fake, NAME, stored)
    assert not fake.methods("playlist")
    assert json.loads(json.dumps(again)) == stored

    fake.default(
        "created_for",
        [
            created("weekly-jams", 1, 100),
            created("daily-jams", 2, 100),
            created("daily-jams", 3, 200),
        ],
    )
    fake.default("playlist", [song(7)])
    changed = read(sources.jams, fake, NAME, stored)
    assert arguments(fake, "playlist") == [(mbid(3),)]
    assert changed["daily-jams"] == {"mbid": mbid(3), "tracks": pairs(7)}
    assert changed["weekly-jams"] == stored["weekly-jams"]


def test_new_listenbrainz_user_has_no_jams(fake_listenbrainz):
    fake = fake_listenbrainz
    assert read(sources.jams, fake, NAME, {}) == {}
    # A type that ListenBrainz no longer offers is not kept.
    old = {"daily-jams": {"mbid": mbid(1), "tracks": pairs(1)}}
    assert read(sources.jams, fake, NAME, old) == {}
    assert not fake.methods("playlist")


# Songs the user already knows


def sample(**changes):
    return TasteSample(
        **{
            "loved": [],
            "known": set(),
            "removed": set(),
            "removed_ids": set(),
        }
        | changes
    )


def test_known_songs_join_local_and_listenbrainz_history(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "top_recordings", [song(1), song(2, recording_mbid=None), song(3)]
    )
    local = sample(known={"played", "saved"}, removed={"removed"})
    known = read(sources.known_songs, fake, NAME, local)
    assert known.songs == {"played", "saved", "removed"} | {
        key(pair) for pair in pairs(1, 2, 3)
    }
    assert known.recordings == {mbid(1), mbid(3)}
    assert arguments(fake, "top_recordings") == [(NAME, "all_time", 1000)]
    # The caller's sample is not changed.
    assert local.known == {"played", "saved"}


# Every source that suggests single songs: how to make it offer these songs.


def offer_recommended(fake, rows):
    fake.default(
        "recommendations",
        [
            {"recording_mbid": mbid(index), "score": 1 - place / 100}
            for place, index in enumerate(rows)
        ],
    )
    name_recordings(fake, {index: ("Artist", []) for index in rows})
    return sources.recommended


def similar_artists(listens, name, known):
    return sources.similar_artists(listens, name, TOKEN, known)


def offer_similar_artists(fake, rows):
    fake.default("top_artists", [top_artist("Massive Attack", MASSIVE)])
    fake.default("radio_artist", [radio(i, TRICKY, "Artist") for i in rows])
    name_recordings(fake, {index: ("Artist", [TRICKY]) for index in rows})
    return similar_artists


def offer_similar_listeners(fake, rows):
    fake.default("similar_users", [{"user_name": "a", "similarity": 0.5}])
    fake.default("top_recordings", [song(index) for index in rows])
    return sources.similar_listeners


OFFERS = pytest.mark.parametrize(
    "offer",
    [offer_recommended, offer_similar_artists, offer_similar_listeners],
)


@OFFERS
def test_known_songs_are_left_out(fake_listenbrainz, offer):
    source = offer(fake_listenbrainz, [1, 2, 3, 4, 5])
    assert read(source, fake_listenbrainz, NAME, NOTHING) == pairs(
        1, 2, 3, 4, 5
    )
    known = Known(
        # Played through lbbridge, spelled differently.
        {key(("ARTIST", "song 2"))},
        # In the ListenBrainz history, under a name that does not matter.
        {mbid(4)},
    )
    assert read(source, fake_listenbrainz, NAME, known) == pairs(1, 3, 5)


@OFFERS
def test_a_song_is_suggested_once(fake_listenbrainz, offer):
    source = offer(fake_listenbrainz, [1, 2, 1, 3])
    assert read(source, fake_listenbrainz, NAME, NOTHING) == pairs(1, 2, 3)


@OFFERS
def test_no_data_yet_gives_no_suggestions(fake_listenbrainz, offer):
    source = offer(fake_listenbrainz, [])
    assert read(source, fake_listenbrainz, NAME, NOTHING) == []


# Recommended for You


def test_recommendations_by_score_with_names(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "recommendations",
        [
            {"recording_mbid": mbid(index), "score": score}
            for index, score in ((1, 0.2), (2, 0.9), (3, 0.5), (4, 0.7))
        ],
    )
    # ListenBrainz has no names for recording 4.
    name_recordings(fake, {i: ("Artist", []) for i in (1, 2, 3)})
    assert read(sources.recommended, fake, NAME, NOTHING) == pairs(2, 3, 1)
    assert arguments(fake, "recommendations") == [(NAME, 200)]
    assert len(fake.methods("recordings_metadata")) == 1


# Similar Artists Radio


def test_similar_artists_leave_out_the_top_artists(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "top_artists",
        [
            top_artist("Massive Attack", MASSIVE),
            top_artist("Portishead", PORTISHEAD),
            # ListenBrainz did not identify this artist.
            top_artist("Lamb", None),
        ],
    )
    answers = {
        MASSIVE: [
            radio(1, MASSIVE, "Massive Attack"),
            radio(2, TRICKY, "Tricky"),
            # Similar to one top artist, but another top artist itself.
            radio(3, PORTISHEAD, "Portishead"),
            # A guest appearance is credited to both.
            radio(4, TRICKY, "Tricky"),
            radio(5, mbid(904), "Lamb"),
            # Credited under another name, without artist IDs.
            radio(7, PORTISHEAD, "Portishead"),
        ],
        PORTISHEAD: [radio(6, mbid(905), "Morcheeba")],
    }
    fake.default("radio_artist", lambda _, artist, *rest: answers[artist])
    name_recordings(
        fake,
        {
            1: ("Massive Attack", [MASSIVE]),
            2: ("Tricky", [TRICKY]),
            3: ("Portishead", [PORTISHEAD]),
            4: ("Tricky feat. Massive Attack", [TRICKY, MASSIVE]),
            5: ("LAMB", [mbid(904)]),
            6: ("Morcheeba", [mbid(905)]),
            7: ("Beth Gibbons", []),
        },
    )
    assert sorted(read(similar_artists, fake, NAME, NOTHING)) == [
        ("Morcheeba", "Song 6"),
        ("Tricky", "Song 2"),
    ]
    assert arguments(fake, "top_artists") == [(NAME, "half_yearly", 3)]
    # Less popular songs: the lower half of each artist's popularity, read
    # with the mix owner's token because LB Radio wants a signed-in user.
    assert arguments(fake, "radio_artist") == [
        (TOKEN, MASSIVE, "hard", 10, 3, 0, 50),
        (TOKEN, PORTISHEAD, "hard", 10, 3, 0, 50),
    ]


def test_similar_artists_take_turns(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "top_artists",
        [top_artist("One", MASSIVE), top_artist("Two", PORTISHEAD)],
    )
    a, b, c = (mbid(i) for i in (911, 912, 913))
    answers = {
        MASSIVE: [radio(i, a, "A") for i in (1, 2, 3)]
        + [radio(i, b, "B") for i in (4, 5)],
        PORTISHEAD: [radio(i, c, "C") for i in (6, 7)],
    }
    fake.default("radio_artist", lambda _, artist, *rest: answers[artist])
    name_recordings(
        fake,
        {i: ("A", [a]) for i in (1, 2, 3)}
        | {i: ("B", [b]) for i in (4, 5)}
        | {i: ("C", [c]) for i in (6, 7)},
    )
    songs = read(similar_artists, fake, NAME, NOTHING)
    # Top artists alternate, and so do the artists similar to each of them.
    assert [title for _, title in songs] == [
        f"Song {i}" for i in (1, 6, 4, 7, 2, 5, 3)
    ]


# From Listeners Like You


def test_three_closest_listeners_take_turns(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "similar_users",
        [
            {"user_name": name, "similarity": 1 - place / 10}
            for place, name in enumerate(("a", "b", "c", "d"))
        ],
    )
    answers = {
        "a": [song(1), song(2), song(3)],
        "b": [song(2), song(4)],
        "c": [song(5), song(6), song(7)],
    }
    fake.default("top_recordings", lambda name, *rest: answers[name])
    assert read(sources.similar_listeners, fake, NAME, NOTHING) == pairs(
        1, 2, 5, 4, 6, 3, 7
    )
    assert arguments(fake, "similar_users") == [(NAME,)]
    assert arguments(fake, "top_recordings") == [
        ("a", "month", 50),
        ("b", "month", 50),
        ("c", "month", 50),
    ]


def test_a_deleted_listener_is_skipped(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "similar_users",
        [{"user_name": name, "similarity": 0.5} for name in ("gone", "b")],
    )
    fake.respond("top_recordings", ListenError("failed", 404), [song(1)])
    assert read(sources.similar_listeners, fake, NAME, NOTHING) == pairs(1)


# Fresh Releases


def test_fresh_releases_newest_first(fake_listenbrainz):
    fake = fake_listenbrainz
    fake.default(
        "fresh_releases",
        [
            {"artist": artist, "title": title, "release_date": released}
            for artist, title, released in (
                ("A", "Old", "2026-12-16"),
                ("B", "First of the day", "2026-12-24"),
                ("C", "Second of the day", "2026-12-24"),
                ("D", "New year", "2027-01-02"),
                # Another edition of the same release.
                ("a", "OLD", "2026-12-20"),
            )
        ],
    )
    assert read(sources.fresh_releases, fake, NAME) == [
        ("D", "New year"),
        ("B", "First of the day"),
        ("C", "Second of the day"),
        ("a", "OLD"),
    ]
    assert arguments(fake, "fresh_releases") == [(NAME, 14)]


def test_fresh_releases_become_the_albums_playable_songs(
    catalog_service, fake_listenbrainz
):
    client, app, provider, _ = catalog_service
    fake_listenbrainz.default(
        "fresh_releases",
        [
            {
                "artist": CREDITS[0]["name"],
                "title": "RAM",
                "release_date": "2026-12-24",
            }
        ],
    )
    (release,) = read(sources.fresh_releases, fake_listenbrainz, NAME)
    songs = client.portal.call(
        sources.match, app.state.services.catalog, "fresh-releases", release
    )
    assert [s["title"] for s in songs] == [SONG["title"], "Other"]
    assert {s["album"] for s in songs} == {"RAM"}
    assert provider.calls[-1] == {"operation": "album", "source": ALBUM}


# Lookups


class Matches:
    async def match_loved(self, artist, title):
        if title == "Song 2":
            raise ProviderError("ambiguous_match")
        return {"id": f"{artist}/{title}"}

    async def match_album(self, artist, title):
        raise AssertionError("only releases are albums")


def test_single_songs_are_matched_as_songs():
    for kind in ("daily-jams", "recommended", "similar-listeners"):
        (pair,) = pairs(1)
        assert read(sources.match, Matches(), kind, pair) == [
            {"id": "Artist/Song 1"}
        ]
    with pytest.raises(ProviderError, match="ambiguous_match"):
        read(sources.match, Matches(), "recommended", ("Artist", "Song 2"))


# Outages


@pytest.mark.parametrize(
    "method,source",
    [
        ("created_for", sources.jams),
        ("playlist", sources.jams),
        ("top_recordings", sources.known_songs),
        ("recommendations", sources.recommended),
        ("recordings_metadata", sources.recommended),
        ("top_artists", similar_artists),
        ("radio_artist", similar_artists),
        ("recordings_metadata", similar_artists),
        ("similar_users", sources.similar_listeners),
        ("top_recordings", sources.similar_listeners),
        ("fresh_releases", sources.fresh_releases),
    ],
)
def test_an_outage_is_not_an_empty_source(fake_listenbrainz, method, source):
    fake = fake_listenbrainz
    fake.default("created_for", [created("daily-jams", 1, 1)])
    fake.default(
        "recommendations", [{"recording_mbid": mbid(1), "score": 1.0}]
    )
    fake.default("top_artists", [top_artist("Massive Attack", MASSIVE)])
    fake.default("radio_artist", [radio(1, TRICKY, "Tricky")])
    fake.default("similar_users", [{"user_name": "a", "similarity": 0.5}])
    fake.default(method, ListenError("pending", 503))
    rest = {
        sources.jams: ({},),
        sources.known_songs: (sample(),),
        sources.fresh_releases: (),
    }.get(source, (NOTHING,))
    with pytest.raises(ListenError) as failure:
        read(source, fake, NAME, *rest)
    assert failure.value.state == "pending"


def test_a_track_by_several_artists_carries_the_first(fake_listenbrainz):
    fake = fake_listenbrainz
    duet = {"artist": "A & B", "first_artist": "A"}
    alone = {"first_artist": "Artist"}
    fake.default("created_for", [created("weekly-jams", 1, 100)])
    fake.default("playlist", [song(1) | duet, song(2) | alone])
    assert read(sources.jams, fake, NAME, {})["weekly-jams"]["tracks"] == [
        ("A & B", "Song 1", "A"),
        ("Artist", "Song 2"),
    ]
    fake.default("recommendations", [{"recording_mbid": mbid(1), "score": 1}])
    fake.default(
        "recordings_metadata",
        {mbid(1): {"title": "Song 1", "artist_mbids": []} | duet},
    )
    assert read(sources.recommended, fake, NAME, NOTHING) == [
        ("A & B", "Song 1", "A")
    ]
    fake.default(
        "similar_users", [{"user_name": "neighbour", "similarity": 0.9}]
    )
    fake.default("top_recordings", [song(3) | duet])
    assert read(sources.similar_listeners, fake, NAME, NOTHING) == [
        ("A & B", "Song 3", "A")
    ]
    # Known songs are still told apart by the whole credit.
    known = read(
        sources.known_songs, fake, NAME, TasteSample([], *[set()] * 3)
    )
    assert recording_key("A & B", "Song 3") in known.songs

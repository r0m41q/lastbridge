import asyncio
import json
from itertools import pairwise

import pytest
from pydantic import ValidationError
from support.mix_filler import START, song_id
from support.mix_offer import JAMS, Offer, pairs
from support.sync import uid

from lbbridge.config import Settings
from lbbridge.features.discovery.application.filler import KINDS, Filler
from lbbridge.features.discovery.domain.models import TasteSample
from lbbridge.features.discovery.domain.policy import COOLDOWN, DAY, key
from lbbridge.shared.errors import CatalogError, ProviderError, StorageError
from lbbridge.shared.listening import ListenError

USER = 1
# ListenBrainz keeps the case of names; the mix target is casefolded.
NAME = "Listener"
HOUR = 3600
INTERVAL = 120


def ids(songs):
    return [song_id(*pair) for pair in songs]


def kind_of(lookup):
    """The mix a lookup was for, from the names Offer.everything gives."""
    artist = lookup[2]
    if artist == "fresh artist":
        return "fresh-releases"
    group = artist.removesuffix(" artist")
    return {
        "similar": "similar-artists",
        "neighbour": "similar-listeners",
    }.get(group, group)


def later(setup, days=1):
    """Move past the refresh interval, so the next refresh is due."""
    setup.time.now += days * DAY
    setup.catalog.lookups.clear()


# Mixes contain only confidently matched songs


@pytest.mark.parametrize(
    "outage",
    [CatalogError(), TimeoutError(), ProviderError("worker_failed")],
)
def test_provider_outage_during_refresh_keeps_the_songs(mix_filler, outage):
    setup = mix_filler
    previous = ids(pairs("old", 40))
    setup.store.add(USER, NAME, snapshot={"weekly-jams": previous})
    Offer(setup.listens).jams("weekly-jams", pairs("weekly", 40))
    setup.catalog.failure = outage
    setup.fill()
    assert len(setup.catalog.lookups) == 40
    assert setup.store.rows[USER]["running"] == 0
    assert setup.store.snapshot(USER)["weekly-jams"] == previous
    assert all(
        shown["weekly-jams"] == previous for _, shown in setup.store.writes
    )
    # Nothing was learned, so the next refresh asks again.
    assert setup.store.profile(USER)["cache"] == {}
    later(setup)
    setup.catalog.failure = None
    setup.fill()
    assert len(setup.catalog.lookups) == 40
    assert setup.store.snapshot(USER)["weekly-jams"] == ids(
        pairs("weekly", 40)
    )


def test_ambiguous_match_is_left_out(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    songs = pairs("weekly", 4)
    Offer(setup.listens).jams("weekly-jams", songs)
    setup.catalog.outcomes[songs[0]] = ProviderError("ambiguous_match")
    setup.catalog.outcomes[songs[1]] = ProviderError("no_match")
    # The only match cannot be played.
    setup.catalog.outcomes[songs[2]] = CatalogError(70, "unavailable")
    setup.fill()
    assert setup.store.snapshot(USER)["weekly-jams"] == ids(songs[3:])
    # These answers will not change soon: they are not asked again.
    later(setup)
    setup.fill()
    assert setup.catalog.lookups == []
    assert setup.store.snapshot(USER)["weekly-jams"] == ids(songs[3:])


def test_mix_with_songs_switches_when_its_refresh_is_finished(mix_filler):
    setup = mix_filler
    previous = ids(pairs("old", 45))
    setup.store.add(USER, NAME, snapshot={"daily-jams": previous})
    songs = pairs("daily", 60)
    Offer(setup.listens).jams("daily-jams", songs)
    setup.fill(lookups=10)
    assert setup.store.rows[USER]["running"] == 1
    assert setup.store.snapshot(USER)["daily-jams"] == previous
    setup.fill()
    # A mix holds 50 songs; the last 10 tracks are never looked up.
    assert len(setup.catalog.lookups) == 50
    assert setup.store.snapshot(USER)["daily-jams"] == ids(songs[:50])
    # Never a mixture of old and new songs.
    shown = {
        tuple(snapshot["daily-jams"]) for _, snapshot in setup.store.writes
    }
    assert shown == {tuple(previous), tuple(ids(songs[:50]))}


def test_empty_mix_shows_each_song_once_matched(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    songs = pairs("recommended", 5)
    Offer(setup.listens).recommended(songs)
    setup.catalog.outcomes[songs[1]] = ProviderError("no_match")
    setup.fill(lookups=1)
    assert setup.store.rows[USER]["running"] == 1
    assert setup.store.snapshot(USER)["recommended"] == ids(songs[:1])
    setup.fill(lookups=3)
    assert setup.store.snapshot(USER)["recommended"] == ids(songs[:3:2])


def test_lookups_get_the_first_of_several_artists(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    songs = [("A & B", "Duet", "A"), ("C", "Solo")]
    Offer(setup.listens).jams("weekly-jams", songs)
    setup.catalog.failure = TimeoutError()
    setup.fill()
    later(setup)
    setup.catalog.failure = None
    setup.catalog.first_artists.clear()
    # The stored playlist is not read again, and still names the artist.
    setup.fill()
    assert len(setup.listens.methods("playlist")) == 1
    assert setup.catalog.first_artists == {
        ("A & B", "Duet"): "A",
        ("C", "Solo"): None,
    }


def test_mix_holds_each_song_once_without_removed_ones(mix_filler):
    setup = mix_filler
    sample = TasteSample(
        [],
        {key(("a", "Heard"))},
        {key(("a", "Removed"))},
        {song_id("a", "Removed by ID")},
    )
    setup.store.add(USER, NAME, sample=sample)
    offer = Offer(setup.listens)
    offer.jams(
        "weekly-jams",
        [
            ("a", "Heard"),
            ("a", "Removed"),
            ("a", "Removed by ID"),
            ("a", "New"),
            ("a", "New (Album Version)"),
            ("A", "new"),
        ],
    )
    # Another name for a song the user knows.
    offer.recommended([("a", "Heard (Live)"), ("a", "Removed"), ("a", "New")])
    catalog = setup.catalog
    catalog.outcomes[("a", "New (Album Version)")] = catalog.song("a", "New")
    catalog.outcomes[("a", "Heard (Live)")] = catalog.song("a", "Heard")
    setup.fill()
    shown = setup.store.snapshot(USER)
    # The jams may hold songs the user knows; discovery mixes may not.
    assert shown["weekly-jams"] == [song_id("a", "Heard"), song_id("a", "New")]
    assert shown["recommended"] == [song_id("a", "New")]
    # Each mix's songs come from one lookup per name.
    looked_up = [(artist, title) for _, _, artist, title in catalog.lookups]
    assert sorted(looked_up) == sorted(
        [
            ("a", "Heard"),
            ("a", "Removed"),
            ("a", "Removed by ID"),
            ("a", "New"),
            ("a", "New (Album Version)"),
            ("a", "Heard (Live)"),
        ]
    )


def test_jams_without_a_playlist_are_empty(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME, snapshot={"daily-jams": ids(pairs("old", 3))})
    offer = Offer(setup.listens)
    offer.heard = [("a", "Heard")]
    offer.recommended([("a", "Heard")])
    setup.fill()
    assert setup.catalog.lookups == []
    # No candidates, or only known ones: the mix is empty, not kept.
    assert setup.store.snapshot(USER) == dict.fromkeys(KINDS, [])
    assert setup.store.rows[USER]["next_attempt"] == START + DAY


# Mix song lookups are paced


def test_first_fill_for_a_new_user(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    # 400 untried tracks: 6 sources of 55 songs and 7 albums of 10.
    Offer(setup.listens).everything(setup.catalog, 55, releases=7)
    setup.fill(until=START + HOUR)
    times = [lookup[0] for lookup in setup.catalog.lookups]
    assert sum(time < START + HOUR for time in times) == 30
    assert all(b - a >= INTERVAL for a, b in pairwise(times))
    # The mixes take turns.
    first = [kind_of(lookup) for lookup in setup.catalog.lookups[:7]]
    assert sorted(first) == sorted(KINDS)
    # Each empty mix already shows what was matched.
    shown = setup.store.snapshot(USER)
    assert all(
        len(shown[kind]) >= 4 for kind in KINDS if kind != "fresh-releases"
    )
    assert len(shown["fresh-releases"]) == 40


def test_two_users_filling_at_once(mix_filler):
    setup = mix_filler
    setup.store.add(1, "One")
    setup.store.add(2, "Two")
    offer = Offer(setup.listens)
    offer.jams("weekly-jams", pairs("one", 10), name="One")
    offer.jams("weekly-jams", pairs("two", 10), name="Two")
    setup.fill()
    times = [lookup[0] for lookup in setup.catalog.lookups]
    assert all(b - a >= INTERVAL for a, b in pairwise(times))
    owners = [lookup[2].split()[0] for lookup in setup.catalog.lookups]
    assert owners == ["one", "two"] * 10
    assert setup.store.snapshot(1)["weekly-jams"] == ids(pairs("one", 10))
    assert setup.store.snapshot(2)["weekly-jams"] == ids(pairs("two", 10))


def test_lookup_starts_count_from_the_previous_start(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    Offer(setup.listens).jams("weekly-jams", pairs("weekly", 3))
    slow = setup.catalog.match_loved

    async def match_loved(artist, title):
        found = await slow(artist, title)
        await setup.time.sleep(50)
        return found

    setup.catalog.match_loved = match_loved
    setup.fill()
    assert [lookup[0] - START for lookup in setup.catalog.lookups] == [
        0,
        INTERVAL,
        2 * INTERVAL,
    ]


def test_refresh_looks_up_only_new_tracks(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    offer = Offer(setup.listens)
    offer.jams("weekly-jams", pairs("weekly", 5))
    setup.fill()
    assert len(setup.catalog.lookups) == 5
    later(setup)
    # The new playlist keeps 3 of the songs and adds 2.
    offer.jams("weekly-jams", pairs("weekly", 5, first=3))
    setup.fill()
    assert [title for *_, title in setup.catalog.lookups] == [
        "weekly 6",
        "weekly 7",
    ]
    assert setup.store.snapshot(USER)["weekly-jams"] == ids(
        pairs("weekly", 5, first=3)
    )
    # Songs no longer offered are forgotten.
    assert set(setup.store.profile(USER)["cache"]) == {
        key(pair) for pair in pairs("weekly", 5, first=3)
    }


def test_mix_stops_at_50_songs_within_an_album(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    albums = {("c", f"Album {i}"): pairs(f"album {i}", 12) for i in range(6)}
    Offer(setup.listens).fresh_releases(setup.catalog, albums)
    setup.fill()
    assert len(setup.catalog.lookups) == 5
    assert (
        setup.store.snapshot(USER)["fresh-releases"]
        == [song_id(*pair) for songs in albums.values() for pair in songs][:50]
    )


def test_fresh_releases_hold_new_songs_of_each_album(mix_filler):
    setup = mix_filler
    sample = TasteSample(
        [],
        {key(("b", "Known"))},
        {key(("b", "Removed"))},
        {song_id("b", "Removed by ID")},
    )
    setup.store.add(USER, NAME, sample=sample)
    offer = Offer(setup.listens)
    album = [
        ("b", title)
        for title in ("New", "Known", "Removed", "Removed by ID", "Also new")
    ]
    offer.fresh_releases(
        setup.catalog,
        {("b", "Album"): album, ("b", "Earlier"): [("b", "Earlier song")]},
    )
    # A song named like the album, in another mix.
    offer.recommended([("b", "Album")])
    setup.fill()
    shown = setup.store.snapshot(USER)
    # Newest release first; the user's known and removed songs left out.
    assert shown["fresh-releases"] == [
        song_id("b", "New"),
        song_id("b", "Also new"),
        song_id("b", "Earlier song"),
    ]
    assert shown["recommended"] == [song_id("b", "Album")]
    assert sorted(kind for _, kind, *_ in setup.catalog.lookups) == [
        "album",
        "album",
        "song",
    ]
    later(setup)
    setup.fill()
    assert setup.catalog.lookups == []
    assert setup.store.snapshot(USER) == shown


# A source ListenBrainz did not answer keeps its mix


def kinds_kept(method):
    return {
        "created_for": JAMS,
        "top_recordings": KINDS[3:],
        "recommendations": ("recommended",),
        "radio_artist": ("similar-artists",),
        "top_artists": ("similar-artists",),
        "similar_users": ("similar-listeners",),
        "fresh_releases": ("fresh-releases",),
        "recordings_metadata": ("recommended", "similar-artists"),
    }[method]


@pytest.mark.parametrize(
    "method",
    [
        "created_for",
        "top_recordings",
        "recommendations",
        "radio_artist",
        "top_artists",
        "similar_users",
        "fresh_releases",
        "recordings_metadata",
    ],
)
def test_unanswered_source_keeps_its_mix(mix_filler, method):
    setup = mix_filler
    previous = {kind: [song_id("old", kind)] for kind in KINDS}
    old = {key(("gone", "Song")): [song_id("gone", "Song")]}
    setup.store.add(USER, NAME, snapshot=previous, profile={"cache": old})
    Offer(setup.listens).everything(setup.catalog, 10)
    # Such as MetaBrainz's browser check page.
    setup.listens.default(method, ListenError("pending"))
    setup.fill()
    shown = setup.store.snapshot(USER)
    kept = kinds_kept(method)
    assert {kind for kind in KINDS if shown[kind] == previous[kind]} == set(
        kept
    )
    assert all(len(shown[kind]) == 10 for kind in KINDS if kind not in kept)
    # That source may offer these songs again next time.
    assert set(old) <= set(setup.store.profile(USER)["cache"])
    if method == "created_for":
        assert setup.store.profile(USER)["jams"] == {}


def test_similar_artists_use_the_owners_token(mix_filler):
    setup = mix_filler
    setup.store.add(7, NAME)
    Offer(setup.listens).similar_artists(pairs("similar", 2))
    setup.fill()
    assert setup.auth.calls == [7]
    assert [
        call.args[0] for call in setup.listens.methods("radio_artist")
    ] == ["token-7"]
    assert setup.listens.methods("created_for")[0].args == (NAME,)
    assert setup.store.snapshot(7)["similar-artists"] == ids(
        pairs("similar", 2)
    )


def test_similar_artists_wait_while_the_link_cannot_be_used(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME, snapshot={"similar-artists": ["old"]})
    Offer(setup.listens).everything(setup.catalog, 10)

    async def bearer(user_id):
        raise ListenError("relink")

    setup.auth.bearer = bearer
    setup.fill()
    shown = setup.store.snapshot(USER)
    assert not setup.listens.methods("radio_artist")
    assert shown["similar-artists"] == ["old"]
    assert len(shown["recommended"]) == 10


def test_listenbrainz_outage_retries_in_five_minutes(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME, snapshot={"daily-jams": ["old"]})
    for method in setup.listens.script.defaults:
        setup.listens.default(method, ListenError("pending", 503))
    setup.fill()
    row = setup.store.rows[USER]
    assert (row["running"], row["next_attempt"]) == (0, START + COOLDOWN)
    assert row["error"] and not setup.store.writes
    assert setup.store.snapshot(USER) == {"daily-jams": ["old"]}
    assert setup.catalog.lookups == []


# A failed source is read again soon


def reads(setup):
    """How often each source was read."""
    listens = setup.listens
    return {
        "jams": len(listens.methods("created_for")),
        "known": sum(
            call.args[1] == "all_time"
            for call in listens.methods("top_recordings")
        ),
        "recommended": len(listens.methods("recommendations")),
        "similar-artists": len(listens.methods("top_artists")),
        "similar-listeners": len(listens.methods("similar_users")),
        "fresh-releases": len(listens.methods("fresh_releases")),
    }


@pytest.mark.parametrize(
    "method,source",
    [
        ("created_for", "jams"),
        ("playlist", "jams"),
        ("top_recordings", "known"),
        ("recommendations", "recommended"),
        ("recordings_metadata", "recommended"),
        ("top_artists", "similar-artists"),
        ("radio_artist", "similar-artists"),
        ("similar_users", "similar-listeners"),
        ("fresh_releases", "fresh-releases"),
    ],
)
def test_only_the_failed_source_is_read_again(mix_filler, method, source):
    setup = mix_filler
    setup.store.add(USER, NAME)
    Offer(setup.listens).everything(setup.catalog, 10)
    setup.listens.respond(method, ListenError("pending"))
    setup.fill()
    shown = setup.store.snapshot(USER)
    assert all(len(shown[kind]) == 10 for kind in KINDS)
    assert reads(setup) == dict.fromkeys(reads(setup), 1) | {source: 2}


@pytest.mark.parametrize("failures", [1, 2])
def test_a_failed_source_is_read_again_every_five_minutes(
    mix_filler, failures
):
    setup = mix_filler
    setup.store.add(USER, NAME, snapshot={"weekly-jams": ["old"]})
    offer = Offer(setup.listens)
    offer.everything(setup.catalog, 10)
    read_at, kept = [], []

    def created_for(name):
        read_at.append(setup.time.clock() - START)
        kept.append(setup.store.snapshot(USER)["weekly-jams"])
        if len(read_at) <= failures:
            return ListenError("pending", 503)
        return offer.created_for(name)

    setup.listens.default("created_for", created_for)
    setup.fill()
    assert read_at == [i * COOLDOWN for i in range(failures + 1)]
    # The mix kept its songs until its source answered.
    assert kept == [["old"]] * len(read_at)
    shown = setup.store.snapshot(USER)
    assert shown["weekly-jams"] == ids(pairs("weekly-jams", 10))
    # Waking for a retry starts no extra lookup.
    assert all(
        (at - START) % INTERVAL == 0 for at, *_ in setup.catalog.lookups
    )


def test_a_failed_token_is_asked_for_again(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    Offer(setup.listens).everything(setup.catalog, 10)
    bearer, asked = setup.auth.bearer, []

    async def once(user_id):
        asked.append(user_id)
        if len(asked) == 1:
            raise ListenError("pending")
        return await bearer(user_id)

    setup.auth.bearer = once
    setup.fill()
    assert len(setup.store.snapshot(USER)["similar-artists"]) == 10
    assert len(asked) == 2 and reads(setup)["recommended"] == 1


@pytest.mark.parametrize("state", ["failed", "blocked", "relink"])
def test_a_refused_source_waits_for_the_next_refresh(mix_filler, state):
    setup = mix_filler
    setup.store.add(USER, NAME)
    Offer(setup.listens).everything(setup.catalog, 10)
    setup.listens.default("recommendations", ListenError(state))
    setup.fill()
    assert reads(setup)["recommended"] == 1
    assert setup.store.rows[USER]["next_attempt"] == setup.time.clock() + DAY


def test_a_refresh_that_ends_first_is_due_again_in_five_minutes(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    offer = Offer(setup.listens)
    offer.jams("weekly-jams", pairs("weekly", 1))
    offer.recommended(pairs("recommended", 1))
    setup.listens.respond("recommendations", ListenError("pending"))
    setup.fill()
    row = setup.store.rows[USER]
    assert (row["running"], row["next_attempt"]) == (0, START + COOLDOWN)
    assert setup.store.snapshot(USER)["weekly-jams"] == ids(pairs("weekly", 1))
    setup.time.now = START + COOLDOWN
    setup.fill()
    shown = setup.store.snapshot(USER)
    assert shown["recommended"] == ids(pairs("recommended", 1))
    assert row["next_attempt"] == setup.time.clock() + DAY


def test_a_link_changed_before_the_retry_drops_the_old_refresh(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    offer = Offer(setup.listens)
    offer.everything(setup.catalog, 3)
    asked = []

    def created_for(name):
        asked.append(name)
        if len(asked) == 1:
            return ListenError("pending")
        if len(asked) == 2:
            setup.store.relink(USER, "Other")
        return offer.created_for(name)

    setup.listens.default("created_for", created_for)
    setup.fill()
    assert asked == [NAME, NAME, "Other"]
    assert len(setup.store.snapshot(USER)["weekly-jams"]) == 3


# Changed links


@pytest.mark.parametrize("name", ["Someone else", None])
def test_claim_for_an_old_link_reads_nothing(mix_filler, name):
    setup = mix_filler
    setup.store.add(USER, NAME)
    setup.store.users[USER]["listenbrainz_name"] = name
    setup.fill()
    assert setup.listens.calls == []
    assert setup.store.rows[USER]["running"] == 0


def test_claim_of_a_stale_row_is_skipped(mix_filler):
    setup = mix_filler
    # The store found a due row whose link changed, and set it aside.
    answers = [{}, None]
    setup.store.claim = lambda inactive_ttl: answers.pop(0)
    assert asyncio.run(setup.filler.step()) is True
    assert asyncio.run(setup.filler.step()) is False
    assert setup.listens.calls == []


def test_changed_link_stops_the_refresh(mix_filler):
    setup = mix_filler
    setup.store.add(USER, NAME)
    Offer(setup.listens).jams("weekly-jams", pairs("weekly", 10))
    setup.fill(lookups=3)
    setup.store.relink(USER, "Another")
    writes = len(setup.store.writes)
    setup.fill(lookups=4)
    # Nothing found for the old account is stored for the new one.
    assert len(setup.store.writes) == writes
    assert not setup.filler.refreshes
    assert setup.store.rows[USER]["running"] == 0


# The worker


def test_storage_outage_releases_claims_and_carries_on(mix_filler):
    setup = mix_filler
    store = setup.store
    store.add(USER, NAME)
    Offer(setup.listens).jams("weekly-jams", pairs("weekly", 3))
    progress, recover = store.progress, store.recover
    # Storing the first match fails, and so does releasing the claim.
    calls = {"progress": 0, "recover": 0}
    failing_call = {"progress": 2, "recover": 1}

    def failing(name, function):
        def call(*args):
            calls[name] += 1
            if calls[name] == failing_call[name]:
                raise StorageError()
            return function(*args)

        return call

    store.progress = failing("progress", progress)
    store.recover = failing("recover", recover)
    filler = Filler(
        store, setup.catalog, setup.listens, setup.auth, lookup_interval=0
    )

    async def scenario():
        worker = asyncio.create_task(filler.run())
        await asyncio.sleep(0.05)
        # The refresh is given up; its claim stays until recover works.
        assert len(setup.catalog.lookups) == 1 and not filler.refreshes
        assert store.rows[USER]["running"] == 1
        assert not worker.done()
        store.recover()
        assert store.rows[USER]["next_attempt"] == START + COOLDOWN
        setup.time.now += COOLDOWN
        filler.wake.set()
        await asyncio.sleep(0.05)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())
    assert store.snapshot(USER)["weekly-jams"] == ids(pairs("weekly", 3))
    assert store.rows[USER]["running"] == 0
    # The match stored before the outage was looked up again.
    assert len(setup.catalog.lookups) == 4


def test_repository_keeps_progress_only_for_the_current_link(sync_service):
    service = sync_service
    mixes = service[1].state.services.mixes
    repository, user_id = mixes.repository, uid(service)
    mixes.linked(user_id)
    job = repository.claim(7 * DAY)
    assert job["user_id"] == user_id
    profile = {"jams": {}, "cache": {"k": ["s"]}}
    assert repository.progress(job, profile, {"daily-jams": ["s"]}) is True
    row = repository.status(user_id)
    assert row["running"] == 1
    stored = json.loads(row["profile"])
    assert list(stored.pop("changed")) == ["daily-jams"]
    assert stored == profile
    assert json.loads(row["snapshot"]) == {"daily-jams": ["s"]}
    database = service[1].state.services.database
    with database.transaction() as connection:
        connection.execute(
            "UPDATE users SET link_status='relink' WHERE id=?", (user_id,)
        )
    # The link must be renewed: the refresh stops and its songs stay.
    assert repository.progress(job, profile, {"daily-jams": ["t"]}) is False
    row = repository.status(user_id)
    assert row["running"] == 0
    assert json.loads(row["snapshot"]) == {"daily-jams": ["s"]}
    with database.transaction() as connection:
        connection.execute(
            "UPDATE users SET link_status='linked',"
            "listenbrainz_name='other-lb' WHERE id=?",
            (user_id,),
        )
    # Before the new link is taken up, the old refresh writes nothing.
    assert repository.progress(job, profile, {"daily-jams": ["t"]}) is False
    mixes.linked(user_id)
    job = repository.claim(7 * DAY)
    # Another account: nothing of the old refresh reaches the new one.
    assert repository.progress({**job, "revision": 0}, profile, {}) is False
    assert repository.status(user_id)["running"] == 1


def test_a_restart_keeps_the_early_retry(sync_service):
    service = sync_service
    mixes = service[1].state.services.mixes
    repository, user_id = mixes.repository, uid(service)
    mixes.linked(user_id)
    job = repository.claim(7 * DAY)
    repository.publish(job, {}, {}, COOLDOWN)
    due = repository.status(user_id)["next_attempt"]
    repository.startup(DAY)
    assert repository.status(user_id)["next_attempt"] == due


# Settings


def test_lookup_interval_setting():
    assert Settings(_env_file=None).mix_lookup_seconds == 120
    for value in (10, 3600):
        settings = Settings(_env_file=None, mix_lookup_seconds=value)
        assert settings.mix_lookup_seconds == value
    for value in (9, 3601, "invalid"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, mix_lookup_seconds=value)


def test_lookup_interval_read_from_environment(monkeypatch):
    monkeypatch.setenv("LBBRIDGE_MIX_LOOKUP_SECONDS", "600")
    assert Settings(_env_file=None).mix_lookup_seconds == 600

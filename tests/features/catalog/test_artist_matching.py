"""A track by several artists may match a song crediting the first one."""

import pytest

from lbbridge.features.catalog.domain.matching import match_recording
from lbbridge.features.catalog.domain.models import Candidate, Recording
from lbbridge.shared.errors import ProviderError


def candidate(source, *artists):
    return Candidate(source, "Song", artists, "Album", 200, True)


def match(candidates, first="A"):
    recording = Recording("A & B", "Song", first_artist=first)
    return match_recording(recording, candidates)


@pytest.mark.parametrize("artists", [("A",), ("A", "B")])
def test_song_crediting_the_first_listed_artist_matches(artists):
    song = candidate("one", *artists)
    assert match([song]) == song


def test_without_an_artist_list_the_whole_credit_is_required():
    with pytest.raises(ProviderError, match="no_match"):
        match([candidate("one", "A", "B")], first=None)


def test_the_whole_credit_wins_over_the_first_artist():
    whole = candidate("whole", "A & B")
    assert match([candidate("one", "A"), whole]) == whole


def test_two_songs_by_the_first_artist_are_ambiguous():
    with pytest.raises(ProviderError, match="ambiguous_match"):
        match([candidate("one", "A"), candidate("two", "A", "B")])

from lbbridge.features.catalog.domain.models import (
    AlbumCandidate,
    Candidate,
    Recording,
)
from lbbridge.shared.errors import ProviderError
from lbbridge.shared.recordings import normalize, normalize_title


def credited(
    recording: Recording, artist: str, candidates: list[Candidate]
) -> dict[str, Candidate]:
    """The candidates that are this recording and credit the artist."""
    matches = {}
    for candidate in candidates:
        if not candidate.catalog_audio:
            continue
        if normalize_title(candidate.title) != normalize_title(
            recording.title
        ):
            continue
        if normalize(artist) not in {
            normalize(credit) for credit in candidate.artists
        }:
            continue
        if recording.album and normalize(candidate.album or "") != normalize(
            recording.album
        ):
            continue
        if recording.duration_seconds is not None and (
            candidate.duration_seconds is None
            or abs(candidate.duration_seconds - recording.duration_seconds) > 3
        ):
            continue
        matches[candidate.source_id] = candidate
    return matches


def match_recording(
    recording: Recording, candidates: list[Candidate]
) -> Candidate:
    """Fail closed on ambiguous versions; never strip live/remix qualifiers.

    Only when no candidate credits the whole artist credit does one
    crediting the first listed artist match.
    """
    matches = credited(recording, recording.artist, candidates)
    if not matches and recording.first_artist:
        matches = credited(recording, recording.first_artist, candidates)
    if not matches:
        raise ProviderError("no_match")
    if len(matches) > 1:
        raise ProviderError("ambiguous_match")
    return next(iter(matches.values()))


def match_album(
    artist: str, title: str, candidates: list[AlbumCandidate]
) -> AlbumCandidate:
    """The one album with this title that credits this artist, alone or as
    the whole credit. Editions, remixes and equal albums are refused."""

    def name(value, rule=normalize):
        # Names made only of symbols normalize to nothing: compare as is.
        return rule(value) or value.strip().casefold()

    matches = {}
    for candidate in candidates:
        if name(candidate.title, normalize_title) != name(
            title, normalize_title
        ):
            continue
        credits = {name(credit) for credit in candidate.artists}
        if name(artist) not in credits | {name(" ".join(candidate.artists))}:
            continue
        matches[candidate.source_id] = candidate
    if not matches:
        raise ProviderError("no_match")
    if len(matches) > 1:
        raise ProviderError("ambiguous_match")
    return next(iter(matches.values()))

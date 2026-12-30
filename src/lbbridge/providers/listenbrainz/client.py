"""ListenBrainz API calls through the shared limiter

Every call waits for the limiter, caps the response at 2 MiB and 30 s, and
raises ListenError without URLs, response bodies or tokens. Only calls that
act for a user, or that ListenBrainz keeps for signed-in users, send the
bearer token.
"""

import asyncio
import json
import math
import uuid
from datetime import datetime
from urllib.parse import quote

import httpx

from lbbridge.providers.agent import USER_AGENT
from lbbridge.providers.listenbrainz.limiter import PRIORITIES, Limiter
from lbbridge.shared.listening import ListenError

API = "https://api.listenbrainz.org"
MAX_BODY = 2 * 1024 * 1024
TIMEOUT = 30
# ListenBrainz refuses lookups whose names total more than 250 characters.
LOOKUP_LIMIT = 250
LOVES_PER_PAGE = 100
MAX_ITEMS = 1000
PLAYLIST_PREFIX = "https://listenbrainz.org/playlist/"
RECORDING_PREFIX = "https://musicbrainz.org/recording/"
PLAYLIST_EXTENSION = "https://musicbrainz.org/doc/jspf#playlist"
TRACK_EXTENSION = "https://musicbrainz.org/doc/jspf#track"
SUBMISSION_CLIENT = "lbbridge"
SUBMISSION_VERSION = "0.1.0"
STAT_RANGES = frozenset(
    {
        "this_week",
        "this_month",
        "this_year",
        "week",
        "month",
        "quarter",
        "year",
        "half_yearly",
        "all_time",
    }
)
RADIO_MODES = frozenset({"easy", "medium", "hard"})
# MetaBrainz's gateway sometimes answers with a page that asks a browser to
# prove itself, instead of passing the request on to ListenBrainz. Its form
# posts to this path.
BROWSER_CHECK = b"/__meb_verify"
# Nothing reached ListenBrainz, so even a write is safe to retry.
UNSENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.WriteError,
    httpx.WriteTimeout,
)


class Malformed(Exception):
    pass


def mbid(value):
    """A canonical lower-case UUID, or None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = str(uuid.UUID(value))
    except ValueError:
        return None
    return parsed if parsed == value.lower() else None


def text(value, limit=1024):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= limit else None


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise Malformed
    return value


def entries(value, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise Malformed
    if not all(isinstance(item, dict) for item in value):
        raise Malformed
    return value


def mapping(value):
    return value if isinstance(value, dict) else {}


def first_artist(artists, field="artist_credit_name"):
    """The first artist in ListenBrainz's own list, or None without one.
    It only widens matching, so a bad list never fails the read."""
    if not isinstance(artists, list) or not artists:
        return None
    return text(mapping(artists[0]).get(field))


def user(name):
    if not isinstance(name, str) or not 0 < len(name) <= 255:
        raise ValueError("invalid ListenBrainz user name")
    return quote(name, safe="")


def insufficient_scope(data):
    try:
        values = json.loads(data)
        return "insufficient scope" in str(values["error"]).casefold()
    except ValueError, TypeError, KeyError:
        return False


def browser_check(content_type, data):
    return "text/html" in content_type.casefold() and BROWSER_CHECK in data


def timestamp(value):
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except TypeError, ValueError, OverflowError:
        return None


class ListenBrainz:
    def __init__(
        self,
        client: httpx.AsyncClient,
        limiter: Limiter,
        priority: str = "background",
    ) -> None:
        if priority not in PRIORITIES:
            raise ValueError("unknown ListenBrainz priority")
        self.client, self.limiter, self.priority = client, limiter, priority

    def at(self, priority):
        """A client with another priority that shares this one's limiter."""
        return ListenBrainz(self.client, self.limiter, priority)

    async def call(
        self, method, path, *, token=None, params=None, body=None, write=False
    ):
        await self.limiter.turn(self.priority)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        try:
            async with (
                asyncio.timeout(TIMEOUT),
                self.client.stream(
                    method,
                    API + path,
                    params=params,
                    json=body,
                    headers=headers,
                    follow_redirects=False,
                ) as response,
            ):
                self.limiter.observe(response.status_code, response.headers)
                status = response.status_code
                content_type = response.headers.get("content-type", "")
                data = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    data.extend(chunk)
                    if len(data) > MAX_BODY:
                        raise Malformed
        except UNSENT:
            raise ListenError("pending") from None
        except httpx.HTTPError, TimeoutError, Malformed:
            raise ListenError("uncertain" if write else "pending") from None
        if browser_check(content_type, data):
            # ListenBrainz never saw the request, so even a write is safe to
            # send again. The check is not solved: everyone waits, as after
            # a rate limit, and the caller retries later.
            self.limiter.pause()
            raise ListenError("pending")
        if status == 204:
            return None
        if status == 200:
            try:
                return json.loads(data)
            except ValueError:
                raise ListenError(
                    "uncertain" if write else "pending"
                ) from None
        if status == 429 or 500 <= status <= 599:
            raise ListenError("pending", status)
        if status == 401:
            state = "blocked" if insufficient_scope(data) else "relink"
            raise ListenError(state, 401)
        if 400 <= status <= 499:
            raise ListenError("failed", status)
        raise ListenError("uncertain" if write else "pending", status)

    async def submit_listen(self, token, listen):
        """Send one finished play; listen holds listened_at, artist, title,
        and optionally album and duration_ms."""
        metadata = {
            "artist_name": listen["artist"],
            "track_name": listen["title"],
        }
        if listen.get("album"):
            metadata["release_name"] = listen["album"]
        info = {
            "submission_client": SUBMISSION_CLIENT,
            "submission_client_version": SUBMISSION_VERSION,
        }
        if listen.get("duration_ms"):
            info["duration_ms"] = int(listen["duration_ms"])
        metadata["additional_info"] = info
        body = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": int(listen["listened_at"]),
                    "track_metadata": metadata,
                }
            ],
        }
        values = await self.call(
            "POST", "/1/submit-listens", token=token, body=body, write=True
        )
        if not isinstance(values, dict) or values.get("status") != "ok":
            raise ListenError("uncertain")

    async def lookup(self, token, artist, title, album=None):
        """The recording ListenBrainz identifies for a song, or None."""
        artist, title = text(artist), text(title)
        if artist is None or title is None:
            return None
        if len(artist) + len(title) > LOOKUP_LIMIT:
            return None
        params = {"artist_name": artist, "recording_name": title}
        album = text(album)
        if album and len(artist) + len(title) + len(album) <= LOOKUP_LIMIT:
            params["release_name"] = album
        values = await self.call(
            "GET", "/1/metadata/lookup/", token=token, params=params
        )
        try:
            if values == {}:
                return None
            recording = mbid(values["recording_mbid"])
            artists = [mbid(value) for value in values["artist_mbids"]]
            if recording is None or None in artists:
                raise Malformed
            return {
                "recording_mbid": recording,
                "artist_mbids": artists,
                "title": text(values.get("recording_name")),
                "artist": text(values.get("artist_credit_name")),
                "album": text(values.get("release_name")),
            }
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def set_feedback(
        self, token, score, *, recording_mbid=None, recording_msid=None
    ):
        """Love (score 1) or clear (score 0) a recording or a listen ID."""
        if type(score) is not int or score not in (0, 1):
            raise ValueError("feedback score must be 0 or 1")
        if (recording_mbid is None) == (recording_msid is None):
            raise ValueError("give exactly one recording ID")
        key = "recording_mbid" if recording_mbid else "recording_msid"
        value = recording_mbid or recording_msid
        if mbid(value) is None:
            raise ValueError("invalid recording ID")
        values = await self.call(
            "POST",
            "/1/feedback/recording-feedback",
            token=token,
            body={key: value, "score": score},
            write=True,
        )
        if not isinstance(values, dict) or values.get("status") != "ok":
            raise ListenError("uncertain")

    async def loves(self, name, page):
        """One page of the user's loves and the number of pages."""
        if type(page) is not int or page < 1:
            raise ValueError("invalid page")
        offset = (page - 1) * LOVES_PER_PAGE
        values = await self.call(
            "GET",
            f"/1/feedback/user/{user(name)}/get-feedback",
            params={
                "score": "1",
                "metadata": "true",
                "count": str(LOVES_PER_PAGE),
                "offset": str(offset),
            },
        )
        try:
            feedback = entries(values["feedback"], LOVES_PER_PAGE)
            total = values["total_count"]
            if (
                type(total) is not int
                or not 0 <= total <= 10_000_000
                or values["offset"] != offset
            ):
                raise Malformed
            rows = []
            for item in feedback:
                if item.get("score") != 1:
                    raise Malformed
                metadata = mapping(item.get("track_metadata"))
                artist = text(metadata.get("artist_name"))
                title = text(metadata.get("track_name"))
                if artist is None or title is None:
                    continue
                identified = mapping(metadata.get("mbid_mapping"))
                rows.append(
                    {
                        "artist": artist,
                        "title": title,
                        "album": text(metadata.get("release_name")),
                        "recording_mbid": mbid(item.get("recording_mbid"))
                        or mbid(identified.get("recording_mbid")),
                        "recording_msid": mbid(item.get("recording_msid")),
                        "first_artist": first_artist(
                            identified.get("artists")
                        ),
                    }
                )
            return rows, math.ceil(total / LOVES_PER_PAGE)
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def listens(self, name, max_ts, count=5):
        """The user's listens before max_ts (exclusive), newest first."""
        if type(max_ts) is not int or max_ts < 1:
            raise ValueError("invalid max_ts")
        if type(count) is not int or not 1 <= count <= MAX_ITEMS:
            raise ValueError("invalid count")
        values = await self.call(
            "GET",
            f"/1/user/{user(name)}/listens",
            params={"max_ts": str(max_ts), "count": str(count)},
        )
        try:
            rows = []
            for listen in entries(values["payload"]["listens"], count):
                listened_at = listen["listened_at"]
                if type(listened_at) is not int or listened_at >= max_ts:
                    raise Malformed
                metadata = listen["track_metadata"]
                if not isinstance(metadata, dict):
                    raise Malformed
                info = mapping(metadata.get("additional_info"))
                identified = mapping(metadata.get("mbid_mapping"))
                rows.append(
                    {
                        "listened_at": listened_at,
                        "recording_msid": mbid(listen.get("recording_msid"))
                        or mbid(info.get("recording_msid")),
                        "recording_mbid": mbid(
                            identified.get("recording_mbid")
                        ),
                        "artist": text(metadata.get("artist_name")),
                        "title": text(metadata.get("track_name")),
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def created_for(self, name):
        """Playlists ListenBrainz generated for the user, without tracks."""
        values = await self.call(
            "GET",
            f"/1/user/{user(name)}/playlists/createdfor",
            params={"count": "100"},
        )
        try:
            rows = []
            for entry in entries(values["playlists"], 100):
                playlist = entry["playlist"]
                identifier = playlist["identifier"]
                if not isinstance(identifier, str) or not (
                    identifier.startswith(PLAYLIST_PREFIX)
                ):
                    raise Malformed
                found = mbid(identifier.removeprefix(PLAYLIST_PREFIX))
                if found is None:
                    raise Malformed
                extension = mapping(
                    mapping(playlist.get("extension")).get(PLAYLIST_EXTENSION)
                )
                algorithm = mapping(
                    mapping(extension.get("additional_metadata")).get(
                        "algorithm_metadata"
                    )
                )
                rows.append(
                    {
                        "mbid": found,
                        "source_patch": text(
                            algorithm.get("source_patch"), 100
                        ),
                        "created": timestamp(playlist.get("date")),
                        "title": text(playlist.get("title")),
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def playlist(self, playlist_mbid):
        """A public playlist's tracks in order."""
        if mbid(playlist_mbid) is None:
            raise ValueError("invalid playlist ID")
        values = await self.call("GET", f"/1/playlist/{playlist_mbid}")
        try:
            rows = []
            for track in entries(values["playlist"]["track"], 5000):
                identifiers = track.get("identifier")
                if isinstance(identifiers, str):
                    identifiers = [identifiers]
                if not isinstance(identifiers, list):
                    raise Malformed
                recording = next(
                    (
                        mbid(value.removeprefix(RECORDING_PREFIX))
                        for value in identifiers
                        if isinstance(value, str)
                        and value.startswith(RECORDING_PREFIX)
                    ),
                    None,
                )
                title = text(track.get("title"))
                artist = text(track.get("creator"))
                if recording is None or title is None or artist is None:
                    continue
                extension = mapping(
                    mapping(track.get("extension")).get(TRACK_EXTENSION)
                )
                extra = mapping(extension.get("additional_metadata"))
                rows.append(
                    {
                        "recording_mbid": recording,
                        "title": title,
                        "artist": artist,
                        "album": text(track.get("album")),
                        "first_artist": first_artist(extra.get("artists")),
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def recommendations(self, name, count=200):
        """Recommended recordings by score; empty when none exist yet."""
        if type(count) is not int or not 1 <= count <= MAX_ITEMS:
            raise ValueError("invalid count")
        values = await self.call(
            "GET",
            f"/1/cf/recommendation/user/{user(name)}/recording",
            params={"count": str(count)},
        )
        if values is None:
            return []
        try:
            rows = []
            for item in entries(values["payload"]["mbids"], count):
                recording = mbid(item.get("recording_mbid"))
                if recording is None:
                    raise Malformed
                rows.append(
                    {
                        "recording_mbid": recording,
                        "score": number(item["score"]),
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def recordings_metadata(self, recording_mbids):
        """Names for recordings; unknown recordings are left out."""
        wanted = list(dict.fromkeys(recording_mbids))
        if len(wanted) > MAX_ITEMS or any(mbid(v) is None for v in wanted):
            raise ValueError("invalid recording IDs")
        if not wanted:
            return {}
        values = await self.call(
            "POST",
            "/1/metadata/recording/",
            body={"recording_mbids": wanted, "inc": "artist release"},
        )
        try:
            if not isinstance(values, dict):
                raise Malformed
            result = {}
            for key in wanted:
                entry = mapping(values.get(key))
                credit = mapping(entry.get("artist"))
                title = text(mapping(entry.get("recording")).get("name"))
                artist = text(credit.get("name"))
                if title is None or artist is None:
                    continue
                artists = credit.get("artists", [])
                result[key] = {
                    "title": title,
                    "artist": artist,
                    "album": text(mapping(entry.get("release")).get("name")),
                    "artist_mbids": [
                        found
                        for item in entries(artists, 100)
                        if (found := mbid(item.get("artist_mbid")))
                    ],
                    "first_artist": first_artist(artists, "name"),
                }
            return result
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def statistics(self, name, entity, period, count):
        if period not in STAT_RANGES:
            raise ValueError("invalid statistics range")
        if type(count) is not int or not 1 <= count <= MAX_ITEMS:
            raise ValueError("invalid count")
        values = await self.call(
            "GET",
            f"/1/stats/user/{user(name)}/{entity}",
            params={"range": period, "count": str(count)},
        )
        if values is None:
            return []
        return entries(values["payload"][entity], count)

    async def top_artists(self, name, period="half_yearly", count=3):
        """The user's top artists; empty when not calculated yet."""
        try:
            rows = []
            for item in await self.statistics(name, "artists", period, count):
                artist = text(item.get("artist_name"))
                if artist is None:
                    raise Malformed
                rows.append(
                    {
                        "artist": artist,
                        "artist_mbid": mbid(item.get("artist_mbid")),
                        "listen_count": number(item.get("listen_count")),
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def top_recordings(self, name, period="all_time", count=1000):
        """The user's top recordings; empty when not calculated yet."""
        try:
            rows = []
            for item in await self.statistics(
                name, "recordings", period, count
            ):
                artist = text(item.get("artist_name"))
                title = text(item.get("track_name"))
                if artist is None or title is None:
                    raise Malformed
                rows.append(
                    {
                        "artist": artist,
                        "title": title,
                        "album": text(item.get("release_name")),
                        "recording_mbid": mbid(item.get("recording_mbid")),
                        "first_artist": first_artist(item.get("artists")),
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def similar_users(self, name):
        """Users with the closest taste, most similar first."""
        values = await self.call("GET", f"/1/user/{user(name)}/similar-users")
        try:
            rows = []
            for item in entries(values["payload"], 100):
                other = text(item.get("user_name"), 255)
                if other is None:
                    raise Malformed
                rows.append(
                    {
                        "user_name": other,
                        "similarity": number(item.get("similarity")),
                    }
                )
            rows.sort(key=lambda row: -row["similarity"])
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def fresh_releases(self, name, days=14):
        """Past releases of the last days by artists the user listens to,
        oldest first as ListenBrainz sorts them."""
        if type(days) is not int or not 1 <= days <= 90:
            raise ValueError("invalid days")
        values = await self.call(
            "GET",
            f"/1/user/{user(name)}/fresh_releases",
            params={
                "days": str(days),
                "future": "false",
                "sort": "release_date",
            },
        )
        if values is None:
            return []
        try:
            rows = []
            for item in entries(values["payload"]["releases"], 10_000):
                artist = text(item.get("artist_credit_name"))
                title = text(item.get("release_name"))
                released = text(item.get("release_date"), 10)
                if artist is None or title is None or released is None:
                    raise Malformed
                rows.append(
                    {
                        "artist": artist,
                        "title": title,
                        "release_date": released,
                        "release_mbid": mbid(item.get("release_mbid")),
                        "artist_mbids": [
                            found
                            for value in item.get("artist_mbids") or []
                            if (found := mbid(value))
                        ],
                    }
                )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

    async def radio_artist(
        self,
        token,
        artist_mbid,
        mode,
        max_similar_artists,
        max_recordings_per_artist,
        pop_begin,
        pop_end,
    ):
        """Recordings by the artist and similar artists. pop_begin and
        pop_end (0-100) select a popularity band within each artist. LB
        Radio answers only signed-in users, so this takes the user's token."""
        if mbid(artist_mbid) is None or mode not in RADIO_MODES:
            raise ValueError("invalid radio seed")
        counts = (max_similar_artists, max_recordings_per_artist)
        if any(type(v) is not int or not 0 <= v <= 100 for v in counts):
            raise ValueError("invalid radio size")
        if not 0 <= pop_begin < pop_end <= 100:
            raise ValueError("invalid popularity range")
        values = await self.call(
            "GET",
            f"/1/lb-radio/artist/{artist_mbid}",
            token=token,
            params={
                "mode": mode,
                "max_similar_artists": str(max_similar_artists),
                "max_recordings_per_artist": str(max_recordings_per_artist),
                "pop_begin": str(pop_begin),
                "pop_end": str(pop_end),
            },
        )
        try:
            if not isinstance(values, dict):
                raise Malformed
            rows = []
            for items in values.values():
                for item in entries(items, MAX_ITEMS):
                    recording = mbid(item.get("recording_mbid"))
                    artist = text(item.get("similar_artist_name"))
                    if recording is None or artist is None:
                        raise Malformed
                    rows.append(
                        {
                            "recording_mbid": recording,
                            "artist_mbid": mbid(
                                item.get("similar_artist_mbid")
                            ),
                            "artist": artist,
                            "listen_count": number(
                                item.get("total_listen_count")
                            ),
                        }
                    )
            return rows
        except KeyError, TypeError, Malformed:
            raise ListenError("pending") from None

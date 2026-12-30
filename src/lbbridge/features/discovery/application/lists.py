import json
from uuid import NAMESPACE_URL, uuid5

from lbbridge.features.discovery.application.ports import (
    CatalogAccess,
    LibraryAccess,
    MixStore,
)
from lbbridge.features.discovery.domain.policy import (
    DISCOVERY,
    FOLLOW,
    JAMS,
    NO_PLAYLIST,
    POLICIES,
    TROI_BOT,
    key,
)
from lbbridge.shared.dates import date
from lbbridge.shared.errors import CatalogError
from lbbridge.shared.identity import ID_PREFIX


class MixLists:
    def __init__(
        self,
        repository: MixStore,
        catalog: CatalogAccess,
        library: LibraryAccess,
    ):
        self.repository, self.catalog, self.library = (
            repository,
            catalog,
            library,
        )

    def status(self, user_id):
        return self.repository.status(user_id)

    def local(self, user_id, target):
        return self.repository.local(user_id, target)

    def without_playlist(self, user_id):
        """The jams mixes a linked user's ListenBrainz has not made."""
        row = self.status(user_id)
        if not row:
            return set()
        return set(JAMS) - set(json.loads(row["profile"]).get("jams", {}))

    def playlists(self, user, item_id=None):
        row = self.status(user["id"])
        snapshot = json.loads(row["snapshot"]) if row else {}
        profile = json.loads(row["profile"]) if row else {}
        target = (user["listenbrainz_name"] or "").casefold()
        sample = self.local(user["id"], target)
        result = []
        for kind, (name, description) in POLICIES.items():
            playlist_id = (
                "p"
                + uuid5(
                    NAMESPACE_URL, f"{ID_PREFIX}mix:{user['id']}:{kind}"
                ).hex
            )
            if item_id is not None and item_id != playlist_id:
                continue
            songs = (
                sample.loved
                if kind == "loved"
                else [
                    self.catalog.read(s, "song")["document"]
                    for s in snapshot.get(kind, [])
                ]
            )
            seen, tracks = set(), []
            for song in songs:
                recording = key((song.get("artist", ""), song["title"]))
                if (
                    recording in seen
                    or recording in sample.removed
                    or song["id"] in sample.removed_ids
                    or (kind in DISCOVERY and recording in sample.known)
                ):
                    continue
                seen.add(recording)
                tracks.append(song)
            stamp = row["created"] if row else 0
            changed = (
                max(
                    row["created"],
                    row["updated"],
                    profile.get("changed", {}).get(kind, 0),
                    user["library_changed"] / 1000,
                )
                if row
                else stamp
            )
            if kind in JAMS and kind not in profile.get("jams", {}):
                description += " " + NO_PLAYLIST
                if kind == "daily-jams":
                    description += f" {FOLLOW} troi-bot ({TROI_BOT})."
            document = {
                "id": playlist_id,
                "name": name,
                "owner": user["username"],
                "public": False,
                "readonly": True,
                "comment": description + " Server-managed; read only.",
                "created": date(stamp),
                "changed": date(changed),
                "songCount": len(tracks),
                "duration": sum(s.get("duration", 0) for s in tracks),
            }
            if tracks and tracks[0].get("coverArt"):
                document["coverArt"] = tracks[0]["coverArt"]
            if item_id is not None:
                document["entry"] = self.library.decorate(user["id"], tracks)
            result.append(document)
        if item_id is not None:
            if not result:
                raise CatalogError(70, "Playlist not found")
            return result[0]
        return result

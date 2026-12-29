import json
import time
from datetime import UTC, datetime

from lastbridge.features.catalog.domain.documents import (
    SOURCE,
    identity,
)
from lastbridge.shared.errors import CatalogError
from lastbridge.shared.recordings import normalize


class CatalogRepository:
    def __init__(self, database, document_policy):
        self.database = database
        self.document_policy = document_policy

    def stored(self, row):
        document = json.loads(row["document"])
        snapshot = document.pop("_artist_snapshot", None)
        return dict(row) | {
            "document": self.document_policy(row["kind"], document),
            "snapshot": snapshot,
        }

    def artists_named(self, name):
        with self.database.connection() as connection:
            return [
                dict(r)
                for r in connection.execute(
                    "SELECT * FROM catalog WHERE kind='artist'"
                )
                if json.loads(r["document"])["name"].strip().casefold() == name
            ]

    def song_named(self, artist, title):
        # SQLite's built-in lower() only handles ASCII. Normalize metadata
        # with the same Unicode rules for both parameters and stored names.
        with self.database.connection() as connection:
            connection.create_function(
                "recording_name",
                1,
                lambda value: (
                    normalize(value) if isinstance(value, str) else ""
                ),
                deterministic=True,
            )
            row = connection.execute(
                "SELECT id FROM catalog WHERE kind='song' "
                "AND recording_name(json_extract(document,'$.artist'))=? "
                "AND recording_name(json_extract(document,'$.title'))=? "
                "ORDER BY complete DESC, updated DESC, id LIMIT 1",
                (normalize(artist), normalize(title)),
            ).fetchone()
        return row["id"] if row else None

    def read(self, item_id, kind=None):
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM catalog WHERE id=?", (item_id,)
            ).fetchone()
        if row is None or (kind is not None and row["kind"] != kind):
            raise CatalogError(70, "Catalog item not found")
        return self.stored(row)

    def documents(self, item_ids):
        """Stored documents in the given order, without unknown IDs."""
        with self.database.connection() as connection:
            rows = {
                row["id"]: self.stored(row)["document"]
                for row in connection.execute(
                    "SELECT * FROM catalog WHERE id IN "
                    "(SELECT value FROM json_each(?))",
                    (json.dumps(item_ids),),
                )
            }
        return [rows[i] for i in item_ids if i in rows]

    def read_source(self, source, kind):
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM catalog WHERE source=? AND kind=?",
                (source, kind),
            ).fetchone()
        if row is None:
            raise CatalogError(70, "Catalog item not found")
        return self.stored(row)

    def put(
        self,
        kind,
        source,
        document,
        image=None,
        complete=False,
        *,
        snapshot=None,
    ):
        if not isinstance(source, str) or not SOURCE.fullmatch(source):
            raise CatalogError(70, "Catalog item unavailable")
        item_id = identity(kind, source)
        document = {k: v for k, v in document.items() if v is not None}
        document["id"] = item_id
        if image:
            document["coverArt"] = item_id
        with self.database.transaction() as connection:
            old = connection.execute(
                "SELECT document,image,complete FROM catalog WHERE id=?",
                (item_id,),
            ).fetchone()
            if old:
                # Sparse search rows must not erase hydrated album/song data.
                prior = json.loads(old["document"])
                old_snapshot = prior.pop("_artist_snapshot", None)
                snapshot = snapshot if snapshot is not None else old_snapshot
                document = (
                    document | prior
                    if old["complete"] and not complete
                    else prior | document
                )
                image = image or old["image"]
                complete = complete or bool(old["complete"])
            if kind == "album":
                document["created"] = (
                    json.loads(old["document"]).get("created") if old else None
                ) or datetime.now(UTC).isoformat().replace("+00:00", "Z")
            document = self.document_policy(kind, document)
            connection.execute(
                "INSERT INTO catalog VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET document=excluded.document,"
                "image=excluded.image,complete=excluded.complete,"
                "updated=excluded.updated",
                (
                    item_id,
                    kind,
                    source,
                    json.dumps(
                        document | {"_artist_snapshot": snapshot}
                        if kind == "artist" and snapshot is not None
                        else document
                    ),
                    image,
                    int(complete),
                    int(time.time()),
                ),
            )
        return document

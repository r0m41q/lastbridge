import json


class ArtistExtrasRepository:
    """Artist info and top songs, keyed by the artist's channel ID."""

    def __init__(self, database):
        self.database = database

    def read(self, source):
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM artist_extras WHERE source=?", (source,)
            ).fetchone()
        if row is None:
            return None
        return dict(row) | {
            name: json.loads(row[name]) if row[name] is not None else None
            for name in ("info", "tops")
        }

    def save_info(self, source, info, fetched):
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO artist_extras(source,info,info_fetched) "
                "VALUES(?,?,?) ON CONFLICT(source) DO UPDATE SET "
                "info=excluded.info,info_fetched=excluded.info_fetched",
                (source, json.dumps(info), fetched),
            )

    def save_tops(self, source, tops, fetched):
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO artist_extras(source,tops,tops_fetched) "
                "VALUES(?,?,?) ON CONFLICT(source) DO UPDATE SET "
                "tops=excluded.tops,tops_fetched=excluded.tops_fetched",
                (source, json.dumps(tops), fetched),
            )

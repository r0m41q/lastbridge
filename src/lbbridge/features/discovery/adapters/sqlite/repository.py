import json
import time

from lbbridge.features.discovery.domain.models import TasteSample
from lbbridge.features.discovery.domain.policy import COOLDOWN, key


class MixRepository:
    def __init__(self, database):
        self.database = database

    def linked(self, user_id):
        with self.database.transaction() as connection:
            user = connection.execute(
                "SELECT * FROM users WHERE id=?", (user_id,)
            ).fetchone()
            if user is None or not user["listenbrainz_name"]:
                return
            previous = connection.execute(
                "SELECT target FROM mixes WHERE user_id=?", (user_id,)
            ).fetchone()
            target = user["listenbrainz_name"].casefold()
            if not previous or previous[0] != target:
                connection.execute(
                    "INSERT INTO mix_activity VALUES(?,?) "
                    "ON CONFLICT(user_id) "
                    "DO UPDATE SET last_active=excluded.last_active",
                    (user_id, time.time()),
                )
            connection.execute(
                "INSERT INTO mixes(user_id,target,created) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET target=excluded.target,"
                "revision=revision+1,running=0,next_attempt=0,requested=0,"
                "updated=0,error=NULL,profile='{}',snapshot='{}' "
                "WHERE target!=excluded.target",
                (user_id, target, time.time()),
            )
        return True

    def touch(self, user_id):
        """Persist meaningful use at most once a minute; wake overdue work."""
        now = time.time()
        with self.database.transaction() as connection:
            changed = connection.execute(
                "INSERT INTO mix_activity SELECT user_id,? FROM mixes "
                "WHERE user_id=? ON CONFLICT(user_id) DO UPDATE "
                "SET last_active=excluded.last_active "
                "WHERE last_active<=?",
                (now, user_id, now - 60),
            ).rowcount
        return bool(changed)

    def request(self, user_id):
        now = time.time()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM mixes WHERE user_id=?", (user_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Link ListenBrainz first.")
            if row["running"] or row["requested"] > now - COOLDOWN:
                raise ValueError(
                    "A refresh is already running or queued, or was "
                    "requested within the last five minutes."
                )
            connection.execute(
                "UPDATE mixes SET next_attempt=0,requested=? WHERE user_id=?",
                (now, user_id),
            )

    def status(self, user_id):
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT m.*,COALESCE(a.last_active,0) AS last_active "
                "FROM mixes m LEFT JOIN mix_activity a ON a.user_id=m.user_id "
                "WHERE m.user_id=?",
                (user_id,),
            ).fetchone()
        user = self.user(user_id)
        return (
            dict(row)
            if row
            and user
            and row["target"] == (user["listenbrainz_name"] or "").casefold()
            else None
        )

    def user(self, user_id):
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE id=?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def local(self, user_id, target):
        with self.database.connection() as connection:
            loved = [
                json.loads(r[0])
                for r in connection.execute(
                    "SELECT c.document FROM loved_items l JOIN "
                    "catalog c ON c.id=l.song_id "
                    "JOIN favorites f ON f.user_id=l.user_id AND "
                    "f.item_id=l.song_id "
                    "WHERE l.user_id=? AND l.target=? "
                    "AND l.state IN ('matched','skipped') "
                    "GROUP BY c.id ORDER BY max(f.starred) DESC,c.id",
                    (user_id, target),
                )
            ]
            known = {
                r[0]
                for r in connection.execute(
                    "SELECT recording_key FROM loved_items WHERE "
                    "user_id=? AND target=?",
                    (user_id, target),
                )
            }
            for r in connection.execute(
                "SELECT DISTINCT artist,title FROM scrobbles WHERE user_id=?",
                (user_id,),
            ):
                known.add(key(r))
            for r in connection.execute(
                "SELECT DISTINCT c.document FROM favorite_tracks f "
                "JOIN catalog c ON c.id=f.song_id WHERE f.user_id=?",
                (user_id,),
            ):
                song = json.loads(r[0])
                known.add(key((song.get("artist", ""), song["title"])))
            removed = {
                r[0]
                for r in connection.execute(
                    "SELECT recording_key FROM love_removals WHERE user_id=?",
                    (user_id,),
                )
            }
            removed_ids = {
                r[0]
                for r in connection.execute(
                    "SELECT item_id FROM favorite_removals WHERE user_id=?",
                    (user_id,),
                )
            }
        return TasteSample(loved, known, removed, removed_ids)

    def active(self, connection, job):
        row = connection.execute(
            "SELECT m.target,m.revision,u.listenbrainz_name,"
            "u.link_status "
            "FROM mixes m "
            "JOIN users u ON u.id=m.user_id WHERE m.user_id=?",
            (job["user_id"],),
        ).fetchone()
        return bool(
            row
            and row["revision"] == job["revision"]
            and row["target"] == job["target"]
            and row["target"] == (row["listenbrainz_name"] or "").casefold()
            and row["link_status"] == "linked"
        )

    def startup(self, refresh_interval):
        with self.database.transaction() as connection:
            # Adopt interval changes without postponing queued manual work or
            # the early retry of a failed refresh or source.
            connection.execute(
                "UPDATE mixes SET next_attempt=updated+? "
                "WHERE updated>0 AND running=0 AND error IS NULL "
                "AND requested<=updated AND next_attempt>updated+?",
                (refresh_interval, COOLDOWN),
            )
            connection.execute(
                "UPDATE mixes SET running=0,next_attempt=?,"
                "error='Refresh interrupted; previous playlists "
                "kept.' WHERE running=1",
                (time.time() + 60,),
            )
            ids = [
                r[0]
                for r in connection.execute(
                    "SELECT id FROM users WHERE listenbrainz_name IS NOT NULL"
                )
            ]
        return ids

    def claim(self, inactive_ttl):
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT m.* FROM mixes m JOIN users u ON u.id=m.user_id "
                "JOIN mix_activity a ON a.user_id=m.user_id "
                "WHERE m.running=0 AND m.next_attempt<=? AND "
                "a.last_active>? AND "
                "u.link_status='linked' "
                "AND u.listenbrainz_tokens IS NOT NULL ORDER BY "
                "m.next_attempt,m.user_id LIMIT 1",
                (time.time(), time.time() - inactive_ttl),
            ).fetchone()
            if row is None:
                return None
            job = dict(row)
            if not self.active(connection, job):
                # A changed link is initialized on callback or next startup.
                connection.execute(
                    "UPDATE mixes SET next_attempt=? WHERE user_id=?",
                    (time.time() + COOLDOWN, job["user_id"]),
                )
                return {}
            connection.execute(
                "UPDATE mixes SET running=1,error=NULL WHERE user_id=?",
                (job["user_id"],),
            )
        return dict(job)

    def failed(self, job):
        with self.database.transaction() as connection:
            if self.active(connection, job):
                connection.execute(
                    "UPDATE mixes SET "
                    "running=0,next_attempt=?,error=? WHERE "
                    "user_id=?",
                    (
                        time.time() + COOLDOWN,
                        "Refresh unavailable; previous playlists "
                        "kept. Retrying in five minutes.",
                        job["user_id"],
                    ),
                )
            else:
                connection.execute(
                    "UPDATE mixes SET running=0 WHERE user_id=? "
                    "AND revision=?",
                    (job["user_id"], job["revision"]),
                )

    def stamped(self, connection, job, profile, snapshot):
        """The profile, noting when each mix's songs last changed: clients
        cache a playlist by its changed date."""
        row = connection.execute(
            "SELECT profile,snapshot FROM mixes WHERE user_id=?",
            (job["user_id"],),
        ).fetchone()
        shown = json.loads(row["snapshot"])
        changed = json.loads(row["profile"]).get("changed", {})
        now = time.time()
        changed |= {
            kind: now
            for kind, songs in snapshot.items()
            if songs != shown.get(kind, [])
        }
        return profile | {"changed": changed}

    def progress(self, job, profile, snapshot):
        """Keep a running refresh's matches and the songs shown so far.
        False, and the claim released, when the user's link changed."""
        with self.database.transaction() as connection:
            if not self.active(connection, job):
                connection.execute(
                    "UPDATE mixes SET running=0 WHERE user_id=? AND "
                    "revision=?",
                    (job["user_id"], job["revision"]),
                )
                return False
            profile = self.stamped(connection, job, profile, snapshot)
            connection.execute(
                "UPDATE mixes SET profile=?,snapshot=? WHERE user_id=?",
                (json.dumps(profile), json.dumps(snapshot), job["user_id"]),
            )
        return True

    def publish(self, job, profile, snapshot, refresh_interval):
        with self.database.transaction() as connection:
            if self.active(connection, job):
                profile = self.stamped(connection, job, profile, snapshot)
                connection.execute(
                    "UPDATE mixes SET "
                    "running=0,next_attempt=?,updated=?,error=NULL,"
                    "profile=?,snapshot=? WHERE user_id=?",
                    (
                        time.time() + refresh_interval,
                        time.time(),
                        json.dumps(profile),
                        json.dumps(snapshot),
                        job["user_id"],
                    ),
                )
            else:
                connection.execute(
                    "UPDATE mixes SET running=0 WHERE user_id=? AND "
                    "revision=?",
                    (job["user_id"], job["revision"]),
                )

    def recover(self):
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE mixes SET running=0,next_attempt=? WHERE running=1",
                (time.time() + COOLDOWN,),
            )

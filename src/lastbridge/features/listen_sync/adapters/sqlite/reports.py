from lastbridge.features.listen_sync.domain.loves import WAITING
from lastbridge.features.listen_sync.domain.reporting import initial_state
from lastbridge.shared.errors import CatalogError


class ReportRepository:
    def linked(self, user_id):
        """Create intent without waiting for provider reads."""
        with self.database.transaction() as connection:
            user = connection.execute(
                "SELECT * FROM users WHERE id=?", (user_id,)
            ).fetchone()
            if (
                not user
                or user["link_status"] != "linked"
                or not user["listenbrainz_name"]
                or not user["listenbrainz_tokens"]
            ):
                return
            target = user["listenbrainz_name"].casefold()
            connection.execute(
                "UPDATE scrobbles SET state='pending',"
                "next_attempt=0,error=NULL "
                "WHERE user_id=? AND target=? AND state='blocked'",
                (user_id, target),
            )
            connection.execute(
                "INSERT INTO love_imports(user_id,target) VALUES(?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "target=excluded.target,"
                "state='active',next_page=1,total_pages=NULL,fetched=0,"
                "next_attempt=0,error=NULL,revision=revision+1 "
                "WHERE target!=excluded.target",
                (user_id, target),
            )
            # A love waiting for its listen keeps waiting for the check.
            connection.execute(
                "UPDATE love_outbox SET state='pending',"
                "next_attempt=0,error=NULL "
                "WHERE user_id=? AND target=? AND state='blocked' "
                "AND error IS NOT ?",
                (user_id, target, WAITING),
            )
        return True

    def record(self, user, values, prepared, now):
        submission = values.get("submission", "true")
        times = values.get("time", [])
        if submission == "false":
            # Keep a local start marker for clients such as Feishin which omit
            # time on submissions. This is never sent as a now-playing listen.
            with self.database.transaction() as connection:
                connection.execute(
                    "DELETE FROM playback_starts WHERE timestamp<?",
                    (now - 86400,),
                )
                for song, stamp in prepared:
                    connection.execute(
                        "INSERT INTO playback_starts VALUES(?,?,?,?) "
                        "ON CONFLICT(user_id,song_id,client) DO UPDATE SET "
                        "timestamp=excluded.timestamp WHERE timestamp<?",
                        (
                            user["id"],
                            song["id"],
                            values.get("c", ""),
                            stamp,
                            now - 30,
                        ),
                    )
            return
        target = (user["listenbrainz_name"] or "").casefold()
        if not target:
            raise CatalogError(
                50, "Link ListenBrainz before submitting playback"
            )
        with self.database.transaction() as connection:
            for song, stamp in prepared:
                if not times:
                    started = connection.execute(
                        "SELECT timestamp FROM playback_starts "
                        "WHERE user_id=? "
                        "AND song_id=? AND client=? AND timestamp>=?",
                        (
                            user["id"],
                            song["id"],
                            values.get("c", ""),
                            now - max(3600, song.get("duration", 0) + 3600),
                        ),
                    ).fetchone()
                    if started:
                        stamp = started["timestamp"]
                # Clients omitting start time cannot provide an exact identity.
                # Bound retries, accepting this documented tradeoff.
                if (
                    not times
                    and connection.execute(
                        "SELECT 1 FROM scrobbles WHERE user_id=? AND target=? "
                        "AND song_id=? AND received>=?",
                        (user["id"], target, song["id"], now - 30),
                    ).fetchone()
                ):
                    continue
                duration = song.get("duration", 0)
                artist, title = song.get("artist", ""), song["title"]
                state, error = initial_state(duration, artist)
                connection.execute(
                    "INSERT OR IGNORE INTO scrobbles(user_id,target,song_id,"
                    "timestamp,received,artist,title,album,"
                    "duration,state,error) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        user["id"],
                        target,
                        song["id"],
                        stamp,
                        now,
                        artist,
                        title,
                        song.get("album", ""),
                        duration,
                        state,
                        error,
                    ),
                )

    def control(self, user_id, action):
        with self.database.transaction() as connection:
            if action in ("pause", "resume", "refresh", "retry-matches"):
                connection.execute(
                    "UPDATE love_imports SET revision=revision+1 "
                    "WHERE user_id=?",
                    (user_id,),
                )
                if action == "pause":
                    connection.execute(
                        "UPDATE love_imports SET state='paused' "
                        "WHERE user_id=?",
                        (user_id,),
                    )
                else:
                    if action == "refresh":
                        connection.execute(
                            "UPDATE love_imports SET next_page=1,"
                            "total_pages=NULL,"
                            "fetched=0 WHERE user_id=?",
                            (user_id,),
                        )
                    if action == "retry-matches":
                        connection.execute(
                            "UPDATE loved_items SET state='pending',"
                            "attempts=0,"
                            "next_attempt=0,error=NULL WHERE user_id=? "
                            "AND state='unmatched' AND target=(SELECT target "
                            "FROM love_imports WHERE user_id=?)",
                            (user_id, user_id),
                        )
                    connection.execute(
                        "UPDATE love_imports SET state='active',"
                        "next_attempt=0,"
                        "error=NULL WHERE user_id=?",
                        (user_id,),
                    )
            elif action == "retry-loves":
                connection.execute(
                    "UPDATE love_outbox SET state='pending',next_attempt=0,"
                    "error=NULL WHERE user_id=? AND state IN "
                    "('failed','blocked','pending') AND target=?",
                    (user_id, self.target(connection, user_id)),
                )
            elif action in ("retry-scrobbles", "retry-uncertain"):
                target = self.target(connection, user_id)
                states = (
                    ("uncertain",)
                    if action == "retry-uncertain"
                    else ("failed", "blocked", "pending")
                )
                for state in states:
                    connection.execute(
                        "UPDATE scrobbles SET state='pending',next_attempt=0,"
                        "error=NULL WHERE user_id=? AND state=? AND target=?",
                        (user_id, state, target),
                    )
            else:
                raise ValueError("Unknown sync action")

    @staticmethod
    def target(connection, user_id):
        """The user's ListenBrainz account, casefolded, or ''."""
        user = connection.execute(
            "SELECT listenbrainz_name FROM users WHERE id=?", (user_id,)
        ).fetchone()
        return (user["listenbrainz_name"] or "").casefold() if user else ""

    def snapshot(self, user_id):
        with self.database.connection() as connection:
            target = self.target(connection, user_id)
            job = connection.execute(
                "SELECT * FROM love_imports WHERE user_id=?", (user_id,)
            ).fetchone()
            counts, items = {}, []
            if job:
                counts = dict(
                    connection.execute(
                        "SELECT state,count(*) FROM loved_items "
                        "WHERE user_id=? "
                        "AND target=? GROUP BY state",
                        (user_id, job["target"]),
                    ).fetchall()
                )
                items = [
                    dict(r)
                    for r in connection.execute(
                        "SELECT recording_key,artist,title,state,error,"
                        "review_skipped "
                        "FROM loved_items "
                        "WHERE user_id=? AND target=? AND state IN "
                        "('unmatched','skipped') "
                        "ORDER BY artist,title LIMIT 200",
                        (user_id, job["target"]),
                    )
                ]
            # Reports of earlier accounts are play history only.
            reports = [
                dict(r)
                for r in connection.execute(
                    "SELECT id,target,title,timestamp,state,error,attempts "
                    "FROM scrobbles WHERE user_id=? AND target=? "
                    "ORDER BY id DESC LIMIT 100",
                    (user_id, target),
                )
            ]
        return dict(job) if job else None, counts, items, reports

    def report_counts(self, user_id):
        """The linked account's reports by state."""
        with self.database.connection() as connection:
            return dict(
                connection.execute(
                    "SELECT state,count(*) FROM scrobbles "
                    "WHERE user_id=? AND target=? GROUP BY state",
                    (user_id, self.target(connection, user_id)),
                ).fetchall()
            )

    def unidentified(self, user_id):
        """Checked songs with a listen ID and no recording, and the sent
        plays of each spelling."""
        with self.database.connection() as connection:
            target = self.target(connection, user_id)
            recordings = [
                dict(row)
                for row in connection.execute(
                    "SELECT recording_key,artist,title,listened_at "
                    "FROM listen_recordings WHERE user_id=? AND target=? "
                    "AND recording_msid IS NOT NULL "
                    "AND recording_mbid IS NULL",
                    (user_id, target),
                )
            ]
            plays = [
                dict(row)
                for row in connection.execute(
                    "SELECT artist,title,count(*) AS plays,"
                    "MAX(timestamp) AS latest FROM scrobbles "
                    "WHERE user_id=? AND target=? AND state='sent' "
                    "GROUP BY artist,title",
                    (user_id, target),
                )
            ]
        return recordings, plays

    def startup(self):
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE love_outbox SET state='pending',next_attempt=0 "
                "WHERE state='running'"
            )
            # A crash/cancellation after dispatch cannot prove remote failure.
            connection.execute(
                "UPDATE scrobbles SET state='uncertain',error="
                "'Interrupted delivery; review before retrying.' "
                "WHERE state='running'"
            )
            users = connection.execute(
                "SELECT id FROM users WHERE link_status='linked' "
                "AND listenbrainz_tokens IS NOT NULL"
            ).fetchall()
        return [dict(user) for user in users]

    def recover_delivery(self):
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE scrobbles SET state='uncertain',error="
                "'Storage interrupted delivery; review before "
                "retrying.' WHERE state='running'"
            )

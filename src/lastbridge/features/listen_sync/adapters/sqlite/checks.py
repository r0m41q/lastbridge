from lastbridge.features.listen_sync.adapters.sqlite.loves import release
from lastbridge.features.listen_sync.domain.loves import WAITING

LINKED = (
    "link_status='linked' AND listenbrainz_tokens IS NOT NULL "
    "AND listenbrainz_name IS NOT NULL"
)


class CheckRepository:
    def check_users(self, active_since):
        """Linked users who reported a play since active_since."""
        with self.database.connection() as connection:
            return [
                row[0]
                for row in connection.execute(
                    f"SELECT id FROM users u WHERE {LINKED} AND EXISTS "
                    "(SELECT 1 FROM scrobbles s WHERE s.user_id=u.id "
                    "AND s.received>?) ORDER BY id",
                    (active_since,),
                )
            ]

    def listen_name(self, user_id):
        with self.database.connection() as connection:
            row = connection.execute(
                f"SELECT listenbrainz_name FROM users WHERE id=? AND {LINKED}",
                (user_id,),
            ).fetchone()
        return row[0] if row else None

    def check_state(self, user_id, target, settled):
        """The latest sent play of each (artist, title) reported before
        settled, and what earlier checks recorded."""
        with self.database.connection() as connection:
            plays = [
                dict(row)
                for row in connection.execute(
                    "SELECT artist,title,MAX(timestamp) AS listened_at "
                    "FROM scrobbles WHERE user_id=? AND target=? "
                    "AND state='sent' AND received<=? GROUP BY artist,title",
                    (user_id, target, settled),
                )
            ]
            recordings = [
                dict(row)
                for row in connection.execute(
                    "SELECT recording_key,listened_at,recording_msid,"
                    "recording_mbid,checked FROM listen_recordings "
                    "WHERE user_id=? AND target=?",
                    (user_id, target),
                )
            ]
        return plays, recordings

    def has_listen(self, user_id, target, play):
        """Whether this play, or a later one, already has a listen ID."""
        with self.database.connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM listen_recordings WHERE user_id=? "
                    "AND target=? AND recording_key=? AND listened_at>=? "
                    "AND recording_msid IS NOT NULL",
                    (
                        user_id,
                        target,
                        play["recording_key"],
                        play["listened_at"],
                    ),
                ).fetchone()
                is not None
            )

    def save_check(self, user_id, target, play, found, now):
        with self.database.transaction() as connection:
            user = connection.execute(
                f"SELECT listenbrainz_name FROM users WHERE id=? AND {LINKED}",
                (user_id,),
            ).fetchone()
            if user is None or user[0].casefold() != target:
                return
            values = (
                user_id,
                target,
                play["recording_key"],
                play["artist"],
                play["title"],
                play["listened_at"],
                found["recording_msid"] if found else None,
                found["recording_mbid"] if found else None,
                now,
            )
            if found:
                connection.execute(
                    "INSERT INTO listen_recordings VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(user_id,target,recording_key) DO UPDATE SET "
                    "artist=excluded.artist,title=excluded.title,"
                    "listened_at=excluded.listened_at,"
                    "recording_msid=excluded.recording_msid,"
                    "recording_mbid=excluded.recording_mbid,"
                    "checked=excluded.checked",
                    values,
                )
                release(connection, user_id, target, play["recording_key"])
                return
            # A missing play keeps an earlier listen ID, and the play it was
            # found on, so the listens link still opens a real listen.
            connection.execute(
                "INSERT INTO listen_recordings VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id,target,recording_key) DO UPDATE SET "
                "checked=excluded.checked,"
                "artist=CASE WHEN recording_msid IS NULL "
                "THEN excluded.artist ELSE artist END,"
                "title=CASE WHEN recording_msid IS NULL "
                "THEN excluded.title ELSE title END,"
                "listened_at=CASE WHEN recording_msid IS NULL "
                "THEN excluded.listened_at ELSE listened_at END",
                values,
            )

    def love_waiting(self, user_id, target, key):
        with self.database.connection() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM love_outbox WHERE user_id=? AND target=? "
                    "AND recording_key=? AND enabled=1 AND state='blocked' "
                    "AND error=?",
                    (user_id, target, key, WAITING),
                ).fetchone()
                is not None
            )

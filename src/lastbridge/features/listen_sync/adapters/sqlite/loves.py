import time

from lastbridge.features.listen_sync.domain.loves import WAITING
from lastbridge.shared.recordings import recording_key


def release(connection, user_id, target, key):
    """Queue the song's love once its checked listen allows it: a love
    waiting for the listen, or a love on a listen ID once ListenBrainz has
    identified the recording.

    Both the listen check and love completion call this on their
    transaction, so a check that lands during a love request still counts.
    """
    connection.execute(
        "UPDATE love_outbox SET state='pending',revision=revision+1,"
        "attempts=0,next_attempt=0,error=NULL "
        "WHERE user_id=? AND target=? AND recording_key=? AND EXISTS "
        "(SELECT 1 FROM listen_recordings r "
        "WHERE r.user_id=love_outbox.user_id "
        "AND r.target=love_outbox.target "
        "AND r.recording_key=love_outbox.recording_key AND ("
        "(love_outbox.state='blocked' AND love_outbox.error=? "
        "AND (r.recording_msid IS NOT NULL "
        "OR r.recording_mbid IS NOT NULL)) "
        "OR (love_outbox.state='sent' AND love_outbox.enabled=1 "
        "AND love_outbox.sent_msid IS NOT NULL "
        "AND r.recording_mbid IS NOT NULL)))",
        (user_id, target, key, WAITING),
    )


class LoveIntentWriter:
    def record(self, connection, user_id, stored, enabled):
        user = connection.execute(
            "SELECT listenbrainz_name,link_status FROM users WHERE id=?",
            (user_id,),
        ).fetchone()
        if not user or not user["listenbrainz_name"]:
            return
        target = user["listenbrainz_name"].casefold()
        # Retain ListenBrainz's original credit/title when unliking an
        # import. Its album may differ from the provider's, so none is sent.
        original = connection.execute(
            "SELECT artist,title FROM loved_items WHERE user_id=? "
            "AND target=? AND song_id=? ORDER BY recording_key LIMIT 1",
            (user_id, target, stored["id"]),
        ).fetchone()
        document = dict(original) if original else stored["document"]
        artist, title = document.get("artist", ""), document.get("title", "")
        album = None if original else document.get("album") or None
        if not artist.strip() or not title.strip():
            return
        state = "pending" if user["link_status"] == "linked" else "blocked"
        connection.execute(
            "INSERT INTO love_outbox(user_id,target,recording_key,"
            "artist,title,album,enabled,state,updated) "
            "VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id,target,recording_key) DO UPDATE SET "
            "artist=excluded.artist,title=excluded.title,"
            "album=excluded.album,"
            "enabled=excluded.enabled,revision=love_outbox.revision+1,"
            "updated=excluded.updated,"
            "state=CASE WHEN love_outbox.state='running' THEN 'running' "
            "ELSE excluded.state END,attempts=0,next_attempt=0,error=NULL "
            "WHERE love_outbox.enabled!=excluded.enabled "
            "OR love_outbox.state IN ('failed','blocked')",
            (
                user_id,
                target,
                recording_key(artist, title),
                artist,
                title,
                album,
                int(enabled),
                state,
                time.time(),
            ),
        )


class LoveRepository:
    def claim_love(self):
        with self.database.transaction() as connection:
            job = connection.execute(
                "SELECT * FROM love_outbox WHERE state='pending' "
                "AND next_attempt<=? ORDER BY next_attempt,id LIMIT 1",
                (time.time(),),
            ).fetchone()
            if job is None:
                return None
            user = self.current_user(connection, job["user_id"], job["target"])
            if user is None:
                connection.execute(
                    "UPDATE love_outbox SET state='blocked',error="
                    "'Relink the original ListenBrainz account "
                    "to send this change.' "
                    "WHERE id=?",
                    (job["id"],),
                )
                return dict(job), None
            connection.execute(
                "UPDATE love_outbox SET state='running',attempts=attempts+1 "
                "WHERE id=?",
                (job["id"],),
            )
            # What the listen check found for the song's latest play.
            listen = connection.execute(
                "SELECT recording_msid,recording_mbid FROM listen_recordings "
                "WHERE user_id=? AND target=? AND recording_key=?",
                (job["user_id"], job["target"], job["recording_key"]),
            ).fetchone()
        ids = dict(listen) if listen else {}
        return dict(job) | {
            "listen_msid": ids.get("recording_msid"),
            "listen_mbid": ids.get("recording_mbid"),
        }, user

    def complete_love(self, job, state, error, sent_msid):
        with self.database.transaction() as connection:
            # A newer local edit must survive completion of an older request.
            # sent_msid is what ListenBrainz now holds, whatever the edit.
            connection.execute(
                "UPDATE love_outbox SET "
                "state=CASE WHEN revision=? THEN ? ELSE 'pending' END,"
                "error=CASE WHEN revision=? THEN ? ELSE NULL END,"
                "next_attempt=CASE WHEN revision=? THEN ? ELSE 0 END,"
                "sent_msid=? "
                "WHERE id=? AND state='running'",
                (
                    job["revision"],
                    state,
                    job["revision"],
                    error,
                    job["revision"],
                    time.time() + min(3600, 30 * 2 ** min(job["attempts"], 7)),
                    sent_msid,
                    job["id"],
                ),
            )
            release(
                connection, job["user_id"], job["target"], job["recording_key"]
            )

    def recover_loves(self):
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE love_outbox SET state='pending',next_attempt=0 "
                "WHERE state='running'"
            )

    def love_reports(self, user_id):
        """The linked account's latest love changes."""
        with self.database.connection() as connection:
            user = connection.execute(
                "SELECT listenbrainz_name FROM users WHERE id=?", (user_id,)
            ).fetchone()
            target = (user[0] or "").casefold() if user else ""
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT target,artist,title,enabled,state,attempts,error,"
                    "sent_msid IS NOT NULL AS by_listen "
                    "FROM love_outbox WHERE user_id=? AND target=? "
                    "ORDER BY updated DESC,id DESC LIMIT 100",
                    (user_id, target),
                )
            ]

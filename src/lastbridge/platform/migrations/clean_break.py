"""Migration 28: the clean break from Last.fm."""

import json

RETIRED = "Last.fm was retired; not sent."
# Delivery, retries and the sync page act on rows that carry the name of the
# linked account. A ListenBrainz name never starts with a space, so no link
# can pick these rows up again, not even one with the same username.
HISTORY = "' retired ' || id"
OLD_MIXES = ("comfort", "discover", "again")


def clean_break(connection):
    """Safe to run again: a second run finds nothing to change."""
    users = connection.execute(
        "SELECT id,listenbrainz_name FROM users"
    ).fetchall()
    for user in users:
        owner = (user["id"], (user["listenbrainz_name"] or "").casefold())
        connection.execute(
            "UPDATE scrobbles SET state='blocked',error=? "
            "WHERE user_id=? AND target!=? "
            "AND state IN ('pending','failed','blocked')",
            (RETIRED, *owner),
        )
        connection.execute(
            f"UPDATE scrobbles SET target={HISTORY} "
            "WHERE user_id=? AND target!=?",
            owner,
        )
        for table in (
            "love_outbox",
            "loved_items",
            "love_imports",
            "mixes",
            "radio",
        ):
            connection.execute(
                f"DELETE FROM {table} WHERE user_id=? AND target!=?", owner
            )
    for row in connection.execute(
        "SELECT user_id,snapshot FROM mixes"
    ).fetchall():
        snapshot = json.loads(row["snapshot"])
        kept = {k: v for k, v in snapshot.items() if k not in OLD_MIXES}
        if kept != snapshot:
            connection.execute(
                "UPDATE mixes SET snapshot=? WHERE user_id=?",
                (json.dumps(kept), row["user_id"]),
            )
    # A review can be undone for 15 minutes; the copy can hold old names.
    connection.execute("DELETE FROM recording_review_undo")
    connection.execute(
        "DELETE FROM playlist_imports WHERE source LIKE 'lastfm:%'"
    )
    connection.execute("DROP TABLE IF EXISTS used_link_tokens")
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(users)")
    }
    for name in ("lastfm_name", "lastfm_secret"):
        if name in columns:
            connection.execute(f"ALTER TABLE users DROP COLUMN {name}")
    connection.execute(
        "UPDATE users SET link_status='unlinked' "
        "WHERE listenbrainz_tokens IS NULL"
    )

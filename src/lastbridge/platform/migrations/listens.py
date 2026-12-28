SCHEMA = (
    # What ListenBrainz made of the latest checked play of each song that
    # lbbridge sent: its listen ID (MSID) and, once identified, its
    # MusicBrainz recording. Both are NULL when the play was not found.
    """CREATE TABLE IF NOT EXISTS listen_recordings (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        target TEXT NOT NULL, recording_key TEXT NOT NULL,
        artist TEXT NOT NULL, title TEXT NOT NULL,
        listened_at INTEGER NOT NULL,
        recording_msid TEXT, recording_mbid TEXT,
        checked REAL NOT NULL,
        PRIMARY KEY(user_id,target,recording_key)
    )""",
)

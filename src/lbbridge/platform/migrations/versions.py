import json

from lbbridge.platform.migrations.artists import SCHEMA as ARTIST_SCHEMA
from lbbridge.platform.migrations.audio import (
    DEFAULTS as AUDIO_DEFAULTS,
)
from lbbridge.platform.migrations.audio import (
    SCHEMA as AUDIO_SCHEMA,
)
from lbbridge.platform.migrations.clean_break import clean_break
from lbbridge.platform.migrations.discovery import SCHEMA as MIX_SCHEMA
from lbbridge.platform.migrations.enrichment import (
    SCHEMA as ENRICHMENT_SCHEMA,
)
from lbbridge.platform.migrations.import_queue import (
    SCHEMA as IMPORT_QUEUE_SCHEMA,
)
from lbbridge.platform.migrations.imports import SCHEMA as IMPORT_SCHEMA
from lbbridge.platform.migrations.listens import SCHEMA as LISTEN_SCHEMA
from lbbridge.platform.migrations.loves import SCHEMA as LOVE_SCHEMA
from lbbridge.platform.migrations.lyrics import SCHEMA as LYRICS_SCHEMA
from lbbridge.platform.migrations.media import SCHEMA as MEDIA_SCHEMA
from lbbridge.platform.migrations.playlists import SCHEMA as PLAYLIST_SCHEMA
from lbbridge.platform.migrations.radio import SCHEMA as RADIO_SCHEMA
from lbbridge.platform.migrations.recordings import (
    SCHEMA as RECORDING_SCHEMA,
)
from lbbridge.platform.migrations.stations import SCHEMA as STATION_SCHEMA
from lbbridge.platform.migrations.synchronization import (
    SCHEMA as SYNC_SCHEMA,
)
from lbbridge.shared.identity import CREDENTIAL_CHECK

SCHEMA = (
    "CREATE TABLE credential_check (value TEXT NOT NULL)",
    """CREATE TABLE users (
        id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0,
        client_secret TEXT, client_lookup TEXT UNIQUE,
        link_status TEXT NOT NULL DEFAULT 'unlinked'
            CHECK(link_status IN ('unlinked','linked','relink'))
    )""",
    """CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL
            REFERENCES users(id) ON DELETE CASCADE,
        csrf TEXT NOT NULL, expires INTEGER NOT NULL
    )""",
    """CREATE TABLE link_flows (
        state_hash TEXT PRIMARY KEY, session_hash TEXT NOT NULL
            REFERENCES sessions(token_hash) ON DELETE CASCADE,
        expires INTEGER NOT NULL
    )""",
    "CREATE TABLE used_link_tokens (token_hash TEXT PRIMARY KEY)",
    """CREATE TABLE login_limits (
        scope TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
        expires INTEGER NOT NULL
    )""",
)


def migrate(database, credentials):
    with database.transaction() as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > 28:
            raise RuntimeError("Database is newer than this application")
        if version == 0:
            for statement in SCHEMA:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO credential_check VALUES(?)",
                (credentials.encrypt(CREDENTIAL_CHECK),),
            )
            connection.execute("PRAGMA user_version=1")
        if version < 2:
            connection.execute(
                "CREATE TABLE catalog (id TEXT PRIMARY KEY, kind TEXT "
                "NOT NULL CHECK(kind IN ('artist','album','song')), "
                "source TEXT NOT NULL, document TEXT NOT NULL, "
                "image TEXT, "
                "complete INTEGER NOT NULL DEFAULT 0, updated INTEGER "
                "NOT NULL, UNIQUE(kind,source))"
            )
            connection.execute("PRAGMA user_version=2")
        if version < 3:
            connection.execute(
                "ALTER TABLE users ADD COLUMN library_changed "
                "INTEGER NOT NULL DEFAULT 0"
            )
            connection.execute(
                "CREATE TABLE favorites (user_id INTEGER NOT NULL "
                "REFERENCES users(id) ON DELETE CASCADE, item_id TEXT "
                "NOT NULL REFERENCES catalog(id), starred TEXT NOT NULL, "
                "PRIMARY KEY(user_id,item_id))"
            )
            connection.execute(
                "CREATE TABLE favorite_tracks (user_id INTEGER NOT NULL, "
                "favorite_id TEXT NOT NULL, song_id TEXT NOT NULL "
                "REFERENCES catalog(id), "
                "PRIMARY KEY(user_id,favorite_id,song_id), "
                "FOREIGN KEY(user_id,favorite_id) REFERENCES "
                "favorites(user_id,item_id) ON DELETE CASCADE)"
            )
            connection.execute(
                "CREATE TABLE save_jobs (source TEXT NOT NULL, policy "
                "TEXT NOT NULL CHECK(policy IN ('aac','opus')), state "
                "TEXT NOT NULL CHECK(state IN "
                "('pending','running','failed','complete')), attempts "
                "INTEGER NOT NULL DEFAULT 0, error TEXT, next_attempt "
                "REAL NOT NULL DEFAULT 0, PRIMARY KEY(source,policy))"
            )
            connection.execute("PRAGMA user_version=3")
        if version < 4:
            for statement in SYNC_SCHEMA:
                connection.execute(statement)
            connection.execute("PRAGMA user_version=4")
        if version < 5:
            connection.execute(MIX_SCHEMA)
            connection.execute("PRAGMA user_version=5")
        if version < 6:
            connection.execute(RADIO_SCHEMA)
            connection.execute("PRAGMA user_version=6")
        if version < 7:
            connection.execute(LYRICS_SCHEMA)
            connection.execute("PRAGMA user_version=7")
        if version < 8:
            for statement in PLAYLIST_SCHEMA:
                connection.execute(statement)
            connection.execute("PRAGMA user_version=8")
        if version < 9:
            connection.execute(
                "CREATE TABLE mix_activity (user_id INTEGER PRIMARY KEY "
                "REFERENCES users(id) ON DELETE CASCADE, "
                "last_active REAL NOT NULL)"
            )
            connection.execute("PRAGMA user_version=9")
        if version < 10:
            for statement in IMPORT_SCHEMA:
                connection.execute(statement)
            connection.execute("PRAGMA user_version=10")
        if version < 11:
            connection.execute(MEDIA_SCHEMA)
            connection.execute("PRAGMA user_version=11")
        if version < 12:
            connection.execute(AUDIO_SCHEMA)
            connection.execute(
                "INSERT OR IGNORE INTO audio_settings "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                AUDIO_DEFAULTS,
            )
            connection.execute("PRAGMA user_version=12")
        if version < 13:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(audio_settings)"
                )
            }
            if "youtube_fallback" not in columns:
                connection.execute(
                    "ALTER TABLE audio_settings RENAME TO audio_settings_old"
                )
                connection.execute(AUDIO_SCHEMA)
                connection.execute(
                    "INSERT INTO audio_settings "
                    "(id,provider,stream_provider,download_provider,policy,"
                    "cache_bytes,file_max_bytes,free_reserve_bytes,"
                    "timeout_seconds,youtube_fallback,jumo_base_url,"
                    "jumo_region,jumo_quality) "
                    "SELECT id,provider,provider,provider,policy,"
                    "cache_bytes,file_max_bytes,free_reserve_bytes,"
                    "timeout_seconds,1,"
                    "'https://jumo-dl.pages.dev','','original' "
                    "FROM audio_settings_old"
                )
                connection.execute("DROP TABLE audio_settings_old")
            connection.execute("PRAGMA user_version=13")
        if version < 14:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(audio_settings)"
                )
            }
            if "stream_provider" not in columns:
                connection.execute(
                    "ALTER TABLE audio_settings ADD COLUMN "
                    "stream_provider TEXT NOT NULL DEFAULT 'youtube' "
                    "CHECK(stream_provider IN ('youtube','jumo'))"
                )
                connection.execute(
                    "ALTER TABLE audio_settings ADD COLUMN "
                    "download_provider TEXT NOT NULL DEFAULT 'youtube' "
                    "CHECK(download_provider IN ('youtube','jumo'))"
                )
                connection.execute(
                    "UPDATE audio_settings SET stream_provider=provider,"
                    "download_provider=provider"
                )
            connection.execute("PRAGMA user_version=14")
        if version < 15:
            connection.execute(
                "ALTER TABLE audio_settings RENAME TO audio_settings_old"
            )
            connection.execute(AUDIO_SCHEMA)
            connection.execute(
                "INSERT INTO audio_settings ("
                "id,provider,stream_provider,download_provider,policy,"
                "cache_bytes,file_max_bytes,free_reserve_bytes,"
                "timeout_seconds,youtube_fallback,jumo_base_url,"
                "jumo_region,jumo_quality) SELECT "
                "id,provider,stream_provider,download_provider,policy,"
                "cache_bytes,file_max_bytes,free_reserve_bytes,"
                "timeout_seconds,youtube_fallback,jumo_base_url,"
                "jumo_region,jumo_quality FROM audio_settings_old"
            )
            connection.execute("DROP TABLE audio_settings_old")
            connection.execute("PRAGMA user_version=15")
        if version < 16:
            for statement in LOVE_SCHEMA:
                connection.execute(statement)
            connection.execute("PRAGMA user_version=16")
        if version < 17:
            connection.execute(STATION_SCHEMA)
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(playlist_imports)"
                )
            }
            if "custom_title" not in columns:
                connection.execute(
                    "ALTER TABLE playlist_imports ADD COLUMN custom_title TEXT"
                )
            connection.execute("PRAGMA user_version=17")
        if version < 18:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(playlist_imports)"
                )
            }
            for name, definition in IMPORT_QUEUE_SCHEMA.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE playlist_imports "
                        f"ADD COLUMN {name} {definition}"
                    )
            if "state" not in columns:
                for row in connection.execute(
                    "SELECT id,entries,created FROM playlist_imports"
                ).fetchall():
                    entries = json.loads(row["entries"])
                    connection.execute(
                        "UPDATE playlist_imports SET processed=?,total=?,"
                        "matched=?,queued_at=? WHERE id=?",
                        (
                            len(entries),
                            len(entries),
                            sum(bool(e.get("song_id")) for e in entries),
                            row["created"],
                            row["id"],
                        ),
                    )
            connection.execute(
                "UPDATE playlist_imports SET token=NULL WHERE state='complete'"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS playlist_import_queue ON "
                "playlist_imports(state,next_attempt,queued_at)"
            )
            connection.execute("PRAGMA user_version=18")
        if version < 19:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS play_queues ("
                "user_id INTEGER PRIMARY KEY "
                "REFERENCES users(id) ON DELETE CASCADE, "
                "document TEXT NOT NULL)"
            )
            connection.execute("PRAGMA user_version=19")
        if version < 20:
            for statement in RECORDING_SCHEMA:
                connection.execute(statement)
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(loved_items)")
            }
            if "manual_song_id" not in columns:
                connection.execute(
                    "ALTER TABLE loved_items ADD COLUMN manual_song_id "
                    "TEXT REFERENCES catalog(id)"
                )
            connection.execute("PRAGMA user_version=20")
        if version < 21:
            connection.execute(ENRICHMENT_SCHEMA)
            connection.execute("PRAGMA user_version=21")
        if version < 22:
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(loved_items)")
            }
            if "review_skipped" not in columns:
                connection.execute(
                    "ALTER TABLE loved_items ADD COLUMN review_skipped "
                    "INTEGER NOT NULL DEFAULT 0 CHECK(review_skipped IN (0,1))"
                )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS recording_review_undo ("
                "user_id INTEGER PRIMARY KEY REFERENCES users(id) "
                "ON DELETE CASCADE, token TEXT NOT NULL, "
                "document TEXT NOT NULL, expires REAL NOT NULL)"
            )
            connection.execute("PRAGMA user_version=22")
        if version < 23:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(internet_radio_stations)"
                )
            }
            if "artwork_url" not in columns:
                connection.execute(
                    "ALTER TABLE internet_radio_stations ADD COLUMN "
                    "artwork_url TEXT NOT NULL DEFAULT ''"
                )
            connection.execute("PRAGMA user_version=23")
        if version < 24:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(playlist_imports)"
                )
            }
            for name, definition in (
                (
                    "refresh_days",
                    "INTEGER NOT NULL DEFAULT 1 "
                    "CHECK(refresh_days BETWEEN 1 AND 36500)",
                ),
                ("last_checked", "REAL NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE playlist_imports ADD COLUMN "
                        f"{name} {definition}"
                    )
            connection.execute(
                "UPDATE playlist_imports SET last_checked=updated "
                "WHERE last_checked=0"
            )
            connection.execute("PRAGMA user_version=24")
        if version < 25:
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(users)")
            }
            for name in ("listenbrainz_name", "listenbrainz_tokens"):
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE users ADD COLUMN {name} TEXT"
                    )
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(link_flows)")
            }
            if "verifier" not in columns:
                # Unfinished flows of the old link have no PKCE verifier.
                connection.execute("DELETE FROM link_flows")
                connection.execute(
                    "ALTER TABLE link_flows ADD COLUMN verifier TEXT"
                )
            connection.execute("PRAGMA user_version=25")
        if version < 26:
            for statement in LISTEN_SCHEMA:
                connection.execute(statement)
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(love_outbox)")
            }
            if "sent_msid" not in columns:
                # The listen ID a love was sent to when ListenBrainz could
                # not identify the song.
                connection.execute(
                    "ALTER TABLE love_outbox ADD COLUMN sent_msid TEXT"
                )
            if "album" not in columns:
                # The starred song's album, for the recording lookup.
                connection.execute(
                    "ALTER TABLE love_outbox ADD COLUMN album TEXT"
                )
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(loved_items)")
            }
            if "first_artist" not in columns:
                # The first artist ListenBrainz lists for a loved track.
                connection.execute(
                    "ALTER TABLE loved_items ADD COLUMN first_artist TEXT"
                )
            connection.execute("PRAGMA user_version=26")
        if version < 27:
            for statement in ARTIST_SCHEMA:
                connection.execute(statement)
            connection.execute("PRAGMA user_version=27")
        if version < 28:
            clean_break(connection)
            connection.execute("PRAGMA user_version=28")
        check = connection.execute(
            "SELECT value FROM credential_check"
        ).fetchone()[0]
        if credentials.decrypt(check) != CREDENTIAL_CHECK:
            raise RuntimeError("Credential key does not match database")

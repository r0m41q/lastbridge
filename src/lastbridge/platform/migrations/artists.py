SCHEMA = (
    # What artist info and top songs need from YouTube Music, by channel ID.
    # `info` and `tops` are JSON; `tops` lists catalog song IDs.
    """CREATE TABLE IF NOT EXISTS artist_extras (
        source TEXT PRIMARY KEY,
        info TEXT, info_fetched REAL,
        tops TEXT, tops_fetched REAL
    )""",
)

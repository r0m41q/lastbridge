from datetime import UTC, datetime
from urllib.parse import quote

IMPORT_ACTIONS = (
    ("pause", "Pause import"),
    ("resume", "Resume import"),
    ("refresh", "Refresh ListenBrainz loves"),
    ("retry-matches", "Retry unmatched recordings"),
)
# Report states as the page names them; waiting includes sending.
REPORT_STATES = (
    ("Sent", ("sent",)),
    ("Waiting", ("pending", "running")),
    ("Blocked", ("blocked",)),
    ("Failed", ("failed",)),
    ("Uncertain", ("uncertain",)),
)


def played_at(timestamp):
    moment = datetime.fromtimestamp(timestamp, UTC)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def listens_link(name, listened_at):
    """The user's ListenBrainz listens, starting at this play."""
    return (
        f"https://listenbrainz.org/user/{quote(name, safe='')}/"
        f"?max_ts={listened_at + 1}"
    )


def sync_view(sync, user):
    job, counts, items, reports = sync.snapshot(user["id"])
    totals = sync.report_counts(user["id"])
    name = user["listenbrainz_name"]
    unidentified = sync.unidentified(user["id"]) if name else []
    return {
        "job": job,
        "counts": sorted(counts.items()),
        "items": items,
        "reports": reports,
        "report_counts": [
            (label, sum(totals.get(state, 0) for state in states))
            for label, states in REPORT_STATES
        ],
        "unidentified": [
            song
            | {
                "played": played_at(song["latest"]),
                "link": listens_link(name, song["listened_at"]),
            }
            for song in unidentified
        ],
        "loves": sync.loves(user["id"]),
        "import_actions": IMPORT_ACTIONS,
    }

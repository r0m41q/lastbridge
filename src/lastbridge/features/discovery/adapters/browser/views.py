from lastbridge.features.discovery.domain.policy import POLICIES
from lastbridge.shared.dates import date


def mixes_view(mixes, user):
    status = mixes.status(user["id"])
    items = mixes.playlists(user)
    return {
        "cards": [
            {
                "kind": kind,
                "description": description,
                "name": name,
                "count": item["songCount"],
            }
            for item, (kind, (name, description)) in zip(
                items, POLICIES.items(), strict=True
            )
        ],
        "status": status,
        "refresh_hours": mixes.refresh_interval // 3600,
        "inactive_days": mixes.inactive_ttl // 86400,
        "state": "refreshing"
        if status and status["running"]
        else "waiting for next refresh",
        "last": date(status["updated"])
        if status and status["updated"]
        else "Not yet",
        "next_time": date(status["next_attempt"])
        if status and status["next_attempt"]
        else "Queued",
    }

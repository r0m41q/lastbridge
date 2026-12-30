"""What every layer may know about the listening service: its errors,
which never carry URLs, bodies or tokens, and where a user's profile is."""

from urllib.parse import quote


def profile_url(name):
    """The ListenBrainz profile of a user."""
    return f"https://listenbrainz.org/user/{quote(name, safe='')}/"


MESSAGES = {
    "pending": "ListenBrainz could not be reached; retry scheduled.",
    "uncertain": "ListenBrainz delivery is uncertain; review before retrying.",
    "failed": "ListenBrainz rejected this request.",
    "blocked": "ListenBrainz refused this request: the link lacks permission.",
    "relink": "ListenBrainz access was revoked; link ListenBrainz again.",
}


class ListenError(Exception):
    """A ListenBrainz or MetaBrainz failure mapped to a delivery state.

    The message is fixed per state, plus the HTTP status when known, so
    provider text, request URLs and credentials cannot leak into logs,
    stored errors or pages.
    """

    def __init__(self, state: str, code: int | None = None) -> None:
        if state not in MESSAGES:
            raise ValueError("unknown listening error state")
        if type(code) is not int or not 100 <= code <= 599:
            code = None
        self.state, self.code = state, code
        message = MESSAGES[state]
        if code is not None:
            message = f"{message[:-1]} (HTTP {code})."
        super().__init__(message)

    def __reduce__(self):
        return type(self), (self.state, self.code)

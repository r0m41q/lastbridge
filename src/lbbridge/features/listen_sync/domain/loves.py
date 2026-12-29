"""Which ListenBrainz feedback carries out a love change, without I/O.

ListenBrainz keeps a love on a recording (MBID) or, for a song it could
not identify, on a listen ID (MSID). A love goes to the identified
recording when there is one. Otherwise it stays on the listen ID it was
sent to, or goes to the song's checked listen. A love that moves to the
recording is removed from its listen ID afterwards.
"""

WAITING = "Waiting for a play of this song to reach ListenBrainz."


def feedback(enabled, identified, sent_msid, listen_msid):
    """The (score, field, ID) calls for one love change, in order, and the
    listen ID the love is on afterwards. None while a love has no ID.

    identified is the song's recording MBID, sent_msid the listen ID a
    love was sent to, and listen_msid the ID of the song's checked listen.
    """
    if enabled:
        if identified:
            calls = [(1, "recording_mbid", identified)]
            if sent_msid:
                calls.append((0, "recording_msid", sent_msid))
            return calls, None
        msid = sent_msid or listen_msid
        if msid is None:
            return None
        return [(1, "recording_msid", msid)], msid
    calls = []
    if sent_msid:
        calls.append((0, "recording_msid", sent_msid))
    if identified:
        calls.append((0, "recording_mbid", identified))
    elif listen_msid and listen_msid != sent_msid:
        calls.append((0, "recording_msid", listen_msid))
    return calls, None

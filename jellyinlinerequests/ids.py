"""Stub Jellyfin ids.

A stub id is the only record this service keeps for a missing title. It is
32 hex characters, the same shape Jellyfin uses for item ids:

    a11e5ee7 KK SS TTTTTTTT 000000000000

KK is the kind: movie 01, series 02, season 03, episode 04.
SS is the season. It is 00 for a movie or series, and also for the one
episode that means "request the whole series".
TTTTTTTT is the TMDB id.

Clients, Traefik, and this service all recognize a stub by the a11e5ee7
prefix. parse() is stricter than is_fake(): a well-formed prefix is not
enough if the kind or season cannot describe a real stub.
"""

PREFIX = "a11e5ee7"

MOVIE = 0x01
SERIES = 0x02
SEASON = 0x03
EPISODE = 0x04

_KINDS = {MOVIE, SERIES, SEASON, EPISODE}


def normalize(item_id):
    return (item_id or "").replace("-", "").lower()


def is_fake(item_id):
    value = normalize(item_id)
    return len(value) == 32 and value.startswith(PREFIX) and value[20:] == "0" * 12


def make(kind, tmdb_id, season=0):
    if kind not in _KINDS:
        raise ValueError(f"unknown kind {kind}")
    if not 0 <= int(tmdb_id) <= 0xFFFFFFFF:
        raise ValueError(f"tmdb id out of range: {tmdb_id}")
    if not 0 <= int(season) <= 0xFF:
        raise ValueError(f"season out of range: {season}")
    return f"{PREFIX}{kind:02x}{int(season):02x}{int(tmdb_id):08x}{'0' * 12}"


def parse(item_id):
    """Return (kind, season, tmdb_id) or None."""
    value = normalize(item_id)
    if not is_fake(value):
        return None
    kind = int(value[8:10], 16)
    season = int(value[10:12], 16)
    tmdb_id = int(value[12:20], 16)
    if kind not in _KINDS:
        return None
    # Season 0 is not a real season. Episode season 0 is the playable item
    # used when series Play requests the whole show.
    if kind == SEASON and season == 0:
        return None
    if kind in (MOVIE, SERIES) and season != 0:
        return None
    return kind, season, tmdb_id


def mentions_fake(text):
    """True when a path or query value contains the stub prefix.

    Traefik uses the same prefix to decide that a request belongs here.
    """
    return PREFIX in normalize(text)

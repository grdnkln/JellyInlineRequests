"""Fake Jellyfin ids.

Each id is 32 hex characters:

    a11e5ee7 KK SS TTTTTTTT 000000000000

KK is the kind, SS is the season (00 when the item is not a season,
or when an episode stands for a request of the whole series),
and TTTTTTTT is the TMDB id. The id is the only state the shim keeps.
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
    # Episode season 0 is the playable item for requesting the whole series.
    if kind == SEASON and season == 0:
        return None
    if kind in (MOVIE, SERIES) and season != 0:
        return None
    return kind, season, tmdb_id


def mentions_fake(text):
    return PREFIX in normalize(text)

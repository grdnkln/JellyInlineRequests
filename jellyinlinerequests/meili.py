"""Translate a Jellyfin search request into a Meilisearch query.

The Jellyfin Meilisearch plugin owns the index. Documents use the short
item types Jellyfin uses, such as Movie and Person. Displayed attributes
are only id and itemType, so a hit cannot be returned to the client as-is.
The caller hydrates those ids through Jellyfin, which also applies the
user's library permissions.

The filters here follow that plugin: include types win, exclusions apply
only when the client named no types, and a parent id matches the indexed
ancestor chain so a library or series search still finds nested episodes.

This module does not send the query. app.meili_search does that, including
the per-type queries used when a client asks for several item types.
"""

import re

TYPE_RE = re.compile(r"^[A-Za-z]+$")
GUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")

# These routes return one item type even when the client sends no
# IncludeItemTypes. /Items and /Search/Hints use the query string instead.
PATH_TYPES = {
    ("persons",): ("Person",),
    ("artists",): ("MusicArtist",),
    ("artists", "albumartists"): ("MusicArtist",),
    ("studios",): ("Studio",),
    ("genres",): ("Genre",),
}

ITEM_PATHS = {
    ("items",),
    ("search", "hints"),
}


def path_parts(path):
    return tuple(part.lower() for part in path.split("/") if part)


def handles(path):
    """True when this service can answer the search from Meilisearch."""
    parts = path_parts(path)
    if parts in PATH_TYPES or parts in ITEM_PATHS:
        return True
    return len(parts) == 3 and parts[0] == "users" and parts[2] == "items"


def hints_path(path):
    return path_parts(path) == ("search", "hints")


def _csv(raw):
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def _types(raw):
    types = []
    for part in _csv(raw):
        if TYPE_RE.match(part) and part not in types:
            types.append(part)
    return types


def requested_types(path, query):
    parts = path_parts(path)
    if parts in PATH_TYPES:
        return list(PATH_TYPES[parts])
    return _types(query.get("includeitemtypes"))


def scope_filter(query, include_types):
    """Parent, media, and exclusion filters, without the item-type clause.

    Mixed searches add their own itemType filter to each per-type query,
    so the shared scope must not also pin the type.
    """
    filters = []
    if not include_types:
        for item_type in _types(query.get("excludeitemtypes")):
            filters.append(f'itemType != "{item_type}"')
    parent = (query.get("parentid") or "").strip()
    if parent and GUID_RE.match(parent):
        filters.append(f'ancestorIds = "{parent.replace("-", "").lower()}"')
    media = _types(query.get("mediatypes"))
    if len(media) == 1:
        filters.append(f'mediaType = "{media[0]}"')
    elif len(media) > 1:
        joined = " OR ".join(f'mediaType = "{item_type}"' for item_type in media)
        filters.append(f"({joined})")
    return " AND ".join(filters) if filters else None


def build_filter(path, query):
    """Full Meilisearch filter for a search that asks for one type, or none.

    Include types win. Exclusions apply only when the client did not ask
    for specific types. A parent id matches the indexed ancestor chain.
    """
    filters = []
    types = requested_types(path, query)
    if len(types) == 1:
        filters.append(f'itemType = "{types[0]}"')
    elif len(types) > 1:
        joined = ", ".join(f'"{item_type}"' for item_type in types)
        filters.append(f"itemType IN [{joined}]")
    else:
        for item_type in _types(query.get("excludeitemtypes")):
            filters.append(f'itemType != "{item_type}"')

    parent = (query.get("parentid") or "").strip()
    if parent and GUID_RE.match(parent):
        filters.append(f'ancestorIds = "{parent.replace("-", "").lower()}"')

    media = _types(query.get("mediatypes"))
    if len(media) == 1:
        filters.append(f'mediaType = "{media[0]}"')
    elif len(media) > 1:
        joined = " OR ".join(f'mediaType = "{item_type}"' for item_type in media)
        filters.append(f"({joined})")

    return " AND ".join(filters) if filters else None


def search_limit(query, cap):
    """Client limit, bounded by MEILI_SEARCH_LIMIT. A missing limit means 100."""
    raw = query.get("limit")
    try:
        limit = int(raw) if raw not in (None, "") else 100
    except ValueError:
        limit = 100
    if limit < 1:
        limit = 1
    return min(limit, max(1, int(cap)))


def search_offset(query):
    try:
        offset = int(query.get("startindex") or 0)
    except ValueError:
        offset = 0
    return max(0, offset)


def per_type_quota(hits, type_count, total_limit, type_limit=None):
    """Keep one item type from filling a mixed hit list.

    Mixed search no longer uses this. app.meili_search asks Meilisearch
    once per requested type, because a quota applied after one mixed query
    still missed later movies and shows when episodes filled the first hits.
    The helper remains as the older post-filter, in case a caller still has
    one combined hit list.
    """
    if type_count <= 1:
        return hits[:total_limit]
    per_type = min(max(20, total_limit // max(1, type_count)), total_limit)
    if type_limit:
        per_type = min(per_type, max(1, int(type_limit)))
    selected = []
    taken = {}
    for hit in hits:
        item_type = hit.get("itemType") or ""
        if taken.get(item_type, 0) >= per_type:
            continue
        taken[item_type] = taken.get(item_type, 0) + 1
        selected.append(hit)
        if len(selected) >= total_limit:
            break
    return selected


def as_hint(item):
    """Reshape a hydrated Jellyfin item into the Search/Hints response.

    The hints route uses a flatter image and series shape than /Items.
    """
    hint = dict(item)
    tags = hint.get("ImageTags") or {}
    if tags.get("Primary"):
        hint["PrimaryImageTag"] = tags["Primary"]
    hint.pop("ImageTags", None)
    parent_backdrops = hint.get("ParentBackdropImageTags") or []
    backdrops = hint.get("BackdropImageTags") or []
    if parent_backdrops:
        hint["BackdropImageTag"] = parent_backdrops[0]
    if backdrops:
        hint["BackdropImageTag"] = backdrops[0]
    if hint.get("AlbumId"):
        hint["BackdropImageItemId"] = hint["AlbumId"]
    elif hint.get("ParentBackdropItemId"):
        hint["BackdropImageItemId"] = hint["ParentBackdropItemId"]
    else:
        hint["BackdropImageItemId"] = hint.get("Id")
    if hint.get("SeriesName"):
        hint["Series"] = hint["SeriesName"]
    hint["ItemId"] = hint.get("Id")
    hint.pop("ParentBackdropImageTags", None)
    hint.pop("BackdropImageTags", None)
    hint.pop("IsFolder", None)
    return hint

"""Turn a Jellyfin search request into a Meilisearch query.

The jellyfin2 index stores short item types such as Movie and Person.
Search hits are ids. The shim asks Jellyfin for those ids afterwards,
the same way JellySearch did, and never forwards the search term.
"""

import re

TYPE_RE = re.compile(r"^[A-Za-z]+$")
GUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")

# Paths whose search results are one item type even when the client
# does not send IncludeItemTypes.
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
    """Parent, media, and exclusion filters, without the item-type clause."""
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
    """Match the jellyfin2 Meilisearch plugin filters.

    Include types win. Exclusions apply only when the client did not
    ask for specific types. A parent id matches the indexed ancestor
    chain, so a library or series search still finds nested episodes.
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
    """Keep one type from filling a mixed search.

    The browser asks for as many as 800 hits in one request and then
    renders every row. A per-type cap keeps movies and shows visible
    and stops a broad word from hydrating hundreds of episodes.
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

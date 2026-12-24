"""Jellyfin search shim that turns a missing title into a Seerr request.

Traefik sends this process searches and any request that mentions a stub
id. dispatch() is the only router:

- A GET with searchTerm, and no stub id, goes to handle_search().
- A request that mentions a stub id is answered here: item JSON, images,
  seasons, the single playable episode, PlaybackInfo, and the status video.
- Anything else is proxied to Jellyfin unchanged.

handle_search() uses Meilisearch when MEILI_SEARCH=1 and a key is set.
Otherwise, and whenever that direct search fails, it proxies the search
to Jellyfin. Both paths then add Seerr stubs through add_stubs().

Play does not happen on the details page. handle_stream() is the request
point: it submits to Seerr when needed, then returns a status video.

Process memory holds Seerr search results, details, poster bytes, and the
set of requests already submitted. Stub ids carry the TMDB id, so a
restart can rebuild an item without a database. The submitted set does
not survive a restart; Seerr's own status is what stops a second request
after that.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from yarl import URL

from jellyinlinerequests import ids, meili, render
from jellyinlinerequests.gate import requests_open

LOG = logging.getLogger("jellyinlinerequests")

SEARCH_KEYS = {"searchterm"}
# Android TV fetches the status video with neither an Authorization header
# nor an api_key. PlaybackInfo stores the signed-in user under this ticket
# and returns it as the media-source ETag. The TV client copies that ETag
# into the stream URL as tag.
PLAY_TICKET_TTL = 600
# Query keys that can carry a stub id. Traefik matches the same names,
# including the capitalizations clients actually send.
ID_QUERY_KEYS = {
    "ids", "seasonid", "parentid", "seriesid", "id", "itemid", "mediasourceid",
}
# Seerr media status values. 4 and 5 mean the title is already in the
# library, or partly there, so it is not offered as a stub.
AVAILABLE = {4, 5}
PENDING = {2, 3}
# Bump when stub poster URLs must miss the client image cache.
IMAGE_TAG = "inline3"
# Seerr page 1 is the only search page read. These caps apply after the
# adult, availability, and blocklist filters.
STUB_LIMIT = 5
# A slow Seerr search must not hold the Jellyfin results. On timeout the
# search returns library hits and no stubs.
SEERR_TIMEOUT = 1.5
CACHE_SECONDS = 20
# Library hits of the same kind shown before that kind's Seerr cards.
STUB_INSERT_AT = 10
# Jellyfin returns 414 when one ids query URL gets too long.
HYDRATE_CHUNK = 100
# Hydration asks Jellyfin for known ids. Search, sort, and paging would
# make Jellyfin search again or drop ids.
HYDRATE_DROP = {"searchterm", "sortby", "sortorder", "limit", "startindex"}

HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "content-encoding",
}


def _query(request):
    """Lower-case the query string. Repeated item-type filters are joined.

    aiohttp keeps only the last value of a repeated key. The web client
    sends IncludeItemTypes once per type, so keeping one value would hide
    Movie and Series and drop every request stub.
    """
    query = {}
    types = []
    excluded = []
    for key, value in request.query.items():
        lowered = key.lower()
        if lowered == "includeitemtypes":
            types.append(value)
        elif lowered == "excludeitemtypes":
            excluded.append(value)
        else:
            query[lowered] = value
    if types:
        query["includeitemtypes"] = ",".join(types)
    if excluded:
        query["excludeitemtypes"] = ",".join(excluded)
    return query


def _token(request):
    header = request.headers.get("Authorization") or request.headers.get("X-Emby-Authorization") or ""
    match = re.search(r'Token="([^"]+)"', header)
    if match:
        return match.group(1)
    for name in ("X-Emby-Token", "X-MediaBrowser-Token"):
        if request.headers.get(name):
            return request.headers[name]
    q = _query(request)
    return q.get("api_key") or q.get("apikey") or ""


def _auth_header(request):
    token = _token(request)
    if request.headers.get("Authorization"):
        return request.headers["Authorization"]
    if token:
        return f'MediaBrowser Token="{token}"'
    return ""


class App:
    """Process-wide clients and short-lived caches.

    cache holds Seerr search pages and ratings. details holds Seerr movie
    and show payloads. art holds TMDB image bytes. submitted remembers
    requests this process already sent. locks serialize import and submit
    for one user or one title.
    """

    def __init__(self, session, settings):
        self.session = session
        self.settings = settings
        self.cache = {}
        self.locks = {}
        self.art = {}
        self.details = {}
        self.submitted = set()
        self.prewarm_tasks = set()
        self.play_tickets = {}

    def lock_for(self, key):
        lock = self.locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self.locks[key] = lock
        return lock

    async def jellyfin(self, request, method=None, path=None, data=None):
        """Call Jellyfin as the current client.

        Accept-Encoding is forced to identity. Forwarding Jellyfin's
        Content-Encoding after the body has already been decompressed
        made clients fail to read the proxied response.
        """
        url = self.settings["jellyfin"] + (path or request.path_qs)
        headers = {"Accept-Encoding": "identity"}
        auth = _auth_header(request)
        if auth:
            headers["Authorization"] = auth
        if request.headers.get("Content-Type"):
            headers["Content-Type"] = request.headers["Content-Type"]
        timeout = aiohttp.ClientTimeout(total=30)
        async with self.session.request(
            method or request.method,
            url,
            headers=headers,
            data=data,
            timeout=timeout,
            allow_redirects=False,
        ) as resp:
            body = await resp.read()
            return resp.status, resp.headers, body

    async def jellyfin_json(self, request, path):
        status, _, body = await self.jellyfin(request, "GET", path)
        if status != 200 or not body:
            return status, None
        try:
            return status, json.loads(body)
        except Exception:
            return status, None

    async def current_user(self, request):
        if not _token(request):
            return None
        status, payload = await self.jellyfin_json(request, "/Users/Me")
        if status != 200 or not payload or not payload.get("Id"):
            return None
        return payload

    def issue_play_ticket(self, user, item_id):
        """Remember the PlaybackInfo user for a stream request that has no token."""
        self.drop_expired_tickets()
        ticket = secrets.token_hex(16)
        self.play_tickets[ticket] = (user, ids.normalize(item_id), time.time() + PLAY_TICKET_TTL)
        return ticket

    def drop_expired_tickets(self):
        now = time.time()
        expired = [ticket for ticket, (_, _, expires) in self.play_tickets.items() if expires <= now]
        for ticket in expired:
            del self.play_tickets[ticket]

    def ticket_user(self, ticket, item_id):
        if not ticket:
            return None
        self.drop_expired_tickets()
        found = self.play_tickets.get(ticket)
        if not found:
            return None
        user, bound, _expires = found
        if bound != ids.normalize(item_id):
            return None
        return user

    async def play_user(self, request, item_id):
        """User for a Play. Prefer the request token, then the PlaybackInfo ticket."""
        user = await self.current_user(request)
        if user is not None:
            return user
        return self.ticket_user(_query(request).get("tag") or "", item_id)

    async def seerr(self, method, path, user_id=None, json_body=None, timeout=15):
        headers = {"X-Api-Key": self.settings["seerr_key"], "Accept": "application/json"}
        if user_id is not None:
            headers["X-API-User"] = str(user_id)
        # aiohttp decodes %27 back to an apostrophe unless the URL is marked
        # encoded. Seerr then rejects the query.
        url = URL(self.settings["seerr"] + path, encoded=True)
        try:
            async with self.session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                body = await resp.read()
                payload = None
                if body:
                    try:
                        payload = json.loads(body)
                    except Exception:
                        payload = None
                return resp.status, payload
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            LOG.warning("seerr %s %s failed: %s", method, path, exc)
            return 0, None

    async def seerr_user(self, jellyfin_user_id, create):
        jid = ids.normalize(jellyfin_user_id)
        status, payload = await self.seerr("GET", f"/api/v1/user/jellyfin/{jid}")
        if status == 200 and payload:
            return payload
        if status != 404 or not create:
            return None
        # Import asks Seerr to copy the user from the Jellyfin server Seerr
        # is connected to. A user id from a different Jellyfin is not found
        # there, and Seerr still saves a blank account. SEERR_IMPORT_USERS=0
        # leaves that account uncreated.
        if not self.settings.get("import_users", True):
            LOG.info("seerr has no account for jellyfin user %s", jid)
            return None
        async with self.lock_for("import:" + jid):
            status, payload = await self.seerr("GET", f"/api/v1/user/jellyfin/{jid}")
            if status == 200 and payload:
                return payload
            status, _ = await self.seerr(
                "POST",
                "/api/v1/user/import-from-jellyfin",
                json_body={"jellyfinUserIds": [jid]},
            )
            if status not in (200, 201):
                LOG.warning("import of jellyfin user %s failed: %s", jid, status)
                return None
            status, payload = await self.seerr("GET", f"/api/v1/user/jellyfin/{jid}")
            if status == 200 and payload:
                return payload
            LOG.warning("import of jellyfin user %s did not link an account", jid)
            return None

    async def cached_search(self, term):
        """Seerr page 1 for this term, cached briefly.

        One client search issues many requests with the same term. Page 2
        and later are not read, so a missing title that Seerr ranks below
        the first 20 mixed results is not offered.
        """
        now = time.monotonic()
        hit = self.cache.get(term)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        status, payload = await self.seerr(
            "GET",
            # urlencode would turn spaces into '+'. Seerr rejects that form.
            "/api/v1/search?" + urlencode({"query": term, "page": 1}, quote_via=quote),
            timeout=SEERR_TIMEOUT,
        )
        results = []
        if status == 200 and payload:
            results = payload.get("results") or []
        self.cache[term] = (now, results)
        return results

    def meili_ready(self):
        """Direct Meilisearch search needs the flag, a URL, and a key."""
        return bool(
            self.settings.get("meili_search")
            and self.settings.get("meili")
            and self.settings.get("meili_key")
        )

    def meili_cap(self, query):
        """Hits to request for one search row or one item type."""
        client_limit = meili.search_limit(query, self.settings.get("meili_limit") or 800)
        type_limit = int(self.settings.get("meili_type_limit") or 20)
        return min(client_limit, max(1, type_limit))

    async def meili_query(self, body):
        url = (
            self.settings["meili"]
            + "/indexes/"
            + quote(self.settings.get("meili_index") or "jellyfin", safe="")
            + "/search"
        )
        headers = {
            "Authorization": "Bearer " + self.settings["meili_key"],
            "Content-Type": "application/json",
        }
        try:
            async with self.session.request(
                "POST",
                url,
                headers=headers,
                json=body,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                raw = await resp.read()
                if resp.status != 200:
                    LOG.warning("meilisearch search failed: %s", resp.status)
                    return None
                return json.loads(raw)
        except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as exc:
            LOG.warning("meilisearch search failed: %s", exc)
            return None

    def meili_body(self, term, query, limit, filt):
        """Keyword search body matching the Jellyfin Meilisearch plugin.

        The plugin's semantic search is not used here. That plugin embeds
        the query inside Jellyfin and sends the vector with the request.
        This body has no vector, so Meilisearch stays on keyword ranking.
        """
        body = {
            "q": term,
            "limit": limit,
            "offset": meili.search_offset(query),
            "matchingStrategy": self.settings.get("meili_strategy") or "frequency",
            "showRankingScore": True,
            "attributesToRetrieve": ["id", "itemType"],
        }
        if filt:
            body["filter"] = filt
        threshold = int(self.settings.get("meili_min_score") or 0)
        if threshold > 0:
            body["rankingScoreThreshold"] = threshold / 100
        return body

    async def meili_search(self, term, query, path):
        """Return library ids for this search, or None if Meilisearch failed.

        None tells handle_search() to fall back to Jellyfin. An empty id
        list is a successful search with no library hits.
        """
        limit = self.meili_cap(query)
        types = meili.requested_types(path, query)
        scope = meili.scope_filter(query, types)
        if len(types) > 1:
            # One query per type, each capped on its own. A single mixed
            # query can fill the limit with episodes and never reach the
            # later movies or shows.
            bodies = []
            for item_type in types:
                type_filter = f'itemType = "{item_type}"'
                filt = type_filter if not scope else f"{type_filter} AND {scope}"
                bodies.append(self.meili_body(term, query, limit, filt))
            payloads = await asyncio.gather(*[self.meili_query(body) for body in bodies])
            if any(payload is None for payload in payloads):
                return None
            hits = []
            total = 0
            for payload in payloads:
                hits.extend(payload.get("hits") or [])
                total += int(payload.get("estimatedTotalHits") or 0)
            hits.sort(key=lambda hit: -(hit.get("_rankingScore") or 0))
        else:
            payload = await self.meili_query(
                self.meili_body(term, query, limit, meili.build_filter(path, query))
            )
            if payload is None:
                return None
            hits = (payload.get("hits") or [])[:limit]
            total = int(payload.get("estimatedTotalHits") or len(hits))
        ids_found = []
        for hit in hits:
            item_id = ids.normalize(hit.get("id"))
            if item_id and item_id not in ids_found:
                ids_found.append(item_id)
        return {"ids": ids_found, "total": total}

    async def blocked(self, tmdb_id):
        """True only when Seerr confirms the title is blocklisted.

        A timeout or any status other than 200 leaves the title eligible.
        Search should still offer a stub if the blocklist lookup fails.
        """
        status, _ = await self.seerr("GET", f"/api/v1/blocklist/{int(tmdb_id)}", timeout=SEERR_TIMEOUT)
        return status == 200

    async def art_bytes(self, poster_path):
        if not poster_path:
            return None
        if poster_path in self.art:
            return self.art[poster_path]
        url = "https://image.tmdb.org/t/p/w500" + poster_path
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        if len(self.art) > 200:
            self.art.clear()
        self.art[poster_path] = data
        return data

    async def media_details(self, kind, tmdb_id):
        key = (kind, int(tmdb_id))
        now = time.monotonic()
        hit = self.details.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        path = f"/api/v1/movie/{tmdb_id}" if kind == ids.MOVIE else f"/api/v1/tv/{tmdb_id}"
        status, payload = await self.seerr("GET", path)
        if status != 200:
            return None
        self.details[key] = (now, payload)
        return payload

    def forget_details(self, kind, tmdb_id):
        self.details.pop((kind, int(tmdb_id)), None)

    def server_id(self):
        return self.settings.get("server_id") or ""


def title_of(details, fallback=""):
    return details.get("title") or details.get("name") or fallback


def year_of(details):
    date = details.get("releaseDate") or details.get("firstAirDate") or ""
    return int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None


def premiere_date(details):
    raw = details.get("releaseDate") or details.get("firstAirDate") or ""
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        return raw[:10] + "T00:00:00.0000000Z"
    return None


def parental_rating(details):
    """Parental rating for the details page.

    Prefer the Canadian certification, then the US one, then any country
    Seerr returned. Movie certifications come from release dates; show
    certifications come from content ratings.
    """
    found = {}
    for row in ((details.get("contentRatings") or {}).get("results") or []):
        rating = (row.get("rating") or "").strip()
        country = row.get("iso_3166_1")
        if country and rating:
            found[country] = rating
    for row in ((details.get("releases") or {}).get("results") or []):
        country = row.get("iso_3166_1")
        cert = (row.get("rating") or "").strip()
        dates = row.get("release_dates") or []
        theatrical = [
            item for item in dates
            if item.get("type") == 3 and (item.get("certification") or "").strip()
        ]
        pool = theatrical or [
            item for item in dates if (item.get("certification") or "").strip()
        ]
        if not cert and pool:
            cert = pool[0]["certification"].strip()
        if country and cert:
            found[country] = cert
    for country in ("CA", "US"):
        if found.get(country):
            return found[country]
    for rating in found.values():
        if rating:
            return rating
    return None


def critic_rating(details):
    score = ((details.get("_ratings") or {}).get("rt") or {}).get("criticsScore")
    if isinstance(score, (int, float)):
        return score
    return None


def community_rating(details):
    vote = details.get("voteAverage")
    if isinstance(vote, (int, float)) and vote > 0:
        return vote
    score = ((details.get("_ratings") or {}).get("imdb") or {}).get("criticsScore")
    if isinstance(score, (int, float)) and score > 0:
        return score
    return None


def external_urls(kind, details):
    urls = []
    tmdb_id = details.get("id")
    external = details.get("externalIds") or {}
    imdb = details.get("imdbId") or external.get("imdbId")
    if imdb:
        urls.append({"Name": "IMDb", "Url": f"https://www.imdb.com/title/{imdb}"})
    if tmdb_id:
        path = "movie" if kind == ids.MOVIE else "tv"
        urls.append({
            "Name": "TheMovieDb",
            "Url": f"https://www.themoviedb.org/{path}/{int(tmdb_id)}",
        })
    tvdb = external.get("tvdbId")
    if tvdb:
        urls.append({
            "Name": "TheTVDB",
            "Url": f"https://thetvdb.com/dereferrer/series/{tvdb}",
        })
    rt_url = ((details.get("_ratings") or {}).get("rt") or {}).get("url")
    if rt_url:
        urls.append({"Name": "Rotten Tomatoes", "Url": rt_url})
    homepage = (details.get("homepage") or "").strip()
    if homepage:
        urls.append({"Name": "Homepage", "Url": homepage})
    return urls


def provider_ids(details):
    external = details.get("externalIds") or {}
    providers = {}
    tmdb_id = details.get("id")
    if tmdb_id:
        providers["Tmdb"] = str(tmdb_id)
    imdb = details.get("imdbId") or external.get("imdbId")
    if imdb:
        providers["Imdb"] = str(imdb)
    if external.get("tvdbId"):
        providers["Tvdb"] = str(external["tvdbId"])
    return providers


def media_status(details):
    info = details.get("mediaInfo") or {}
    return info.get("status")


def season_status(details, season):
    """Seerr status of one season, or None when that season is untouched.

    Prefer mediaInfo.seasons. When that list is empty, look at the
    requests that name this season. The show-level status is not used:
    Seerr marks the show processing after a single season request, and
    treating that as the season status made every season look requested.
    Request status 1 or 2 is reported as media status 3, processing.
    """
    info = details.get("mediaInfo") or {}
    for row in info.get("seasons") or []:
        if row.get("seasonNumber") == season:
            return row.get("status")
    pending = False
    completed = False
    for req in info.get("requests") or []:
        seasons = _request_seasons(req)
        if season not in seasons:
            continue
        status = req.get("status")
        if status in (1, 2):
            pending = True
        elif status == 5:
            completed = True
    if pending:
        return 3
    if completed:
        return 5
    return None


def requested(details, season=None):
    if season:
        return season_status(details, season) in PENDING
    if media_status(details) in PENDING:
        return True
    for row in (details.get("mediaInfo") or {}).get("seasons") or []:
        if row.get("status") in PENDING:
            return True
    for req in (details.get("mediaInfo") or {}).get("requests") or []:
        if req.get("status") in (1, 2) and _request_seasons(req):
            return True
    return False


def requestable_seasons(details):
    numbers = []
    for row in details.get("seasons") or []:
        number = row.get("seasonNumber") or 0
        if number <= 0:
            continue
        status = season_status(details, number)
        if status in AVAILABLE or status in PENDING:
            continue
        numbers.append(number)
    return numbers


def _request_seasons(req):
    numbers = []
    for row in req.get("seasons") or []:
        number = row.get("seasonNumber") if isinstance(row, dict) else row
        if isinstance(number, int) and number > 0:
            numbers.append(number)
    return numbers


def download_progress_text(details, season=None):
    """Download percentage and client status from Seerr, when a grab is underway."""
    info = details.get("mediaInfo") or {}
    rows = list(info.get("downloadStatus") or []) + list(info.get("downloadStatus4k") or [])
    if season:
        matched = []
        for row in rows:
            number = row.get("seasonNumber")
            if number in (None, season):
                matched.append(row)
        if any(row.get("seasonNumber") == season for row in rows):
            rows = [row for row in rows if row.get("seasonNumber") == season]
        else:
            rows = matched
    parts = []
    for row in rows:
        parts.append(_download_row_text(row))
    parts = [part for part in parts if part]
    if len(parts) > 2:
        return _download_group_text(rows)
    return " ".join(parts)


def _download_percent(row):
    size = row.get("size") or 0
    left = row.get("sizeLeft") or 0
    if size <= 0:
        return None
    return int(round(max(0, min(size, size - left)) * 100 / size))


def _download_row_text(row):
    status = str(row.get("status") or "").strip().lower()
    percent = _download_percent(row)
    if status in ("", "downloading"):
        if percent is None:
            return "Download is in progress."
        return f"Download is {percent}% complete."
    if status == "paused":
        if percent is None:
            return "Download paused."
        return f"Download paused at {percent}%."
    if status in ("queued", "delay"):
        return "Download queued."
    if status == "warning":
        if percent is None:
            return "Download stalled."
        return f"Download stalled at {percent}%."
    if status == "completed":
        return "Download is complete and being imported."
    if status == "failed":
        return "Download failed."
    if percent is None:
        return f"Download {status}."
    return f"Download {status} at {percent}%."


def _download_group_text(rows):
    size = sum((row.get("size") or 0) for row in rows)
    left = sum((row.get("sizeLeft") or 0) for row in rows)
    statuses = sorted({str(row.get("status") or "").strip().lower() for row in rows if row.get("status")})
    status = statuses[0] if len(statuses) == 1 else ""
    count = len(rows)
    percent = None
    if size > 0:
        percent = int(round(max(0, min(size, size - left)) * 100 / size))
    if status in ("", "downloading"):
        if percent is None:
            return f"{count} downloads are in progress."
        return f"{count} downloads are {percent}% complete."
    if status == "paused":
        if percent is None:
            return f"{count} downloads paused."
        return f"{count} downloads paused at {percent}%."
    if percent is None:
        return f"{count} downloads in progress."
    return f"{count} downloads {percent}% complete."


def matching_requests(details, season=None):
    info = details.get("mediaInfo") or {}
    requests = []
    for req in info.get("requests") or []:
        seasons = _request_seasons(req)
        if season and seasons and season not in seasons:
            continue
        requests.append(req)
    return requests


def request_date_text(details, season=None):
    """Local calendar date of the matching Seerr request."""
    stamps = []
    for req in matching_requests(details, season):
        raw = req.get("createdAt")
        if not raw:
            continue
        try:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        stamps.append(stamp)
    if not stamps:
        return ""
    local = min(stamps).astimezone(ZoneInfo("America/Toronto"))
    return f"{local.strftime('%B')} {local.day}, {local.year}"


def request_status_text(details, season=None):
    """Short Seerr state for a title that is already requested."""
    requests = matching_requests(details, season)
    statuses = [req.get("status") for req in requests]
    media = season_status(details, season) if season else media_status(details)
    if 1 in statuses:
        return "The request is waiting for approval."
    if 4 in statuses and media in PENDING:
        return "The request failed."
    if media == 2:
        return "The request is waiting for approval."
    progress = download_progress_text(details, season)
    if progress:
        return progress
    return "Waiting for the download to start."


def series_coming_soon(details):
    """True when the series page should show the Coming soon state.

    A show can be processing because one season was requested. Play stays
    available while any season is still requestable.
    """
    if requestable_seasons(details):
        return False
    if requested(details):
        return True
    for row in details.get("seasons") or []:
        number = row.get("seasonNumber") or 0
        if number > 0 and season_status(details, number) in PENDING:
            return True
    return False


def coming_soon_subject(kind, season=None):
    if season:
        return f"Season {season}"
    if kind == ids.SERIES:
        return "This show"
    return "This movie"


def details_coming_soon(kind, details, season=None):
    subject = coming_soon_subject(kind, season)
    date = request_date_text(details, season)
    status = request_status_text(details, season)
    if date:
        return f"{subject} is coming soon! It was requested on {date}. {status}"
    return f"{subject} is coming soon! {status}"


def play_coming_soon(kind, details, season=None):
    if season:
        noun = f"Season {season}"
    elif kind == ids.SERIES:
        noun = "This show"
    else:
        noun = "This movie"
    date = request_date_text(details, season)
    status = request_status_text(details, season)
    if date:
        headline = f"Coming soon! {noun} was requested on {date}."
    else:
        headline = f"Coming soon! {noun} was requested."
    return headline + "\n" + status


def library_notice(kind, details, season=None):
    if season:
        if season_status(details, season) in AVAILABLE:
            return f"Season {season} is already in the library."
        if requested(details, season):
            return details_coming_soon(kind, details, season)
        return f"Press Play to Request Season {season}."
    noun = "movie" if kind == ids.MOVIE else "show"
    if kind == ids.SERIES:
        if series_coming_soon(details):
            return details_coming_soon(kind, details)
        return "This show is not in the library yet. Press Play to request the entire series."
    if requested(details, season):
        return details_coming_soon(kind, details, season)
    return f"This {noun} is not in the library yet. Press Play to request it."


def existing_play_message(media_type, details, season=None):
    """Status line when Play does not need to submit a new request."""
    if media_type == "tv" and season:
        if season_status(details, season) in AVAILABLE:
            return library_notice(ids.SEASON, details, season)
        if requested(details, season):
            return play_coming_soon(ids.SEASON, details, season)
        return None
    if media_type == "tv":
        if series_coming_soon(details):
            return play_coming_soon(ids.SERIES, details)
        if media_status(details) in AVAILABLE and not requestable_seasons(details):
            return "This show is already in the library."
        return None
    if media_status(details) in AVAILABLE or requested(details):
        if media_status(details) in AVAILABLE:
            return "This movie is already in the library."
        return play_coming_soon(ids.MOVIE, details)
    return None


def prefixed_overview(kind, details, season=None):
    notice = library_notice(kind, details, season)
    overview = (details.get("overview") or "").strip()
    if overview:
        return notice + "\n\n" + overview
    return notice


def user_data(item_id):
    return {
        "PlaybackPositionTicks": 0,
        "PlayCount": 0,
        "IsFavorite": False,
        "Played": False,
        "Key": item_id,
        "ItemId": item_id,
    }


def without_nulls(value):
    """Drop nulls the way Jellyfin omits an unset field.

    A present null is not the same as a missing field for every client.
    Lists also drop null entries, which some TV clients reject outright.
    """
    if isinstance(value, dict):
        return {key: without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [without_nulls(item) for item in value if item is not None]
    return value


def query_result(items):
    """Jellyfin list envelope. StartIndex is required by the Kotlin SDK."""
    return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}


def name_guid(kind, name):
    """One GenreItems or Studios entry.

    The Android TV SDK reads both lists as NameGuidPair, and Id is required.
    A name-only object makes the details page fail to load. The id is a
    stable UUID for the name, because these stubs have no Jellyfin genre
    or studio item.
    """
    return {
        "Name": name,
        "Id": uuid.uuid5(uuid.NAMESPACE_URL, f"jellyinlinerequests:{kind}:{name}").hex,
    }


def base_dto(item_id, name, item_type, server_id, details=None):
    details = details or {}
    parsed = ids.parse(item_id)
    kind = parsed[0] if parsed else ids.MOVIE
    genres = [row.get("name") for row in details.get("genres") or [] if row.get("name")]
    studios = details.get("networks") or details.get("productionCompanies") or []
    tagline = (details.get("tagline") or "").strip()
    dto = {
        "Name": name,
        "SortName": name,
        "ServerId": server_id,
        "Id": item_id,
        "Type": item_type,
        "ImageTags": {"Primary": IMAGE_TAG},
        "BackdropImageTags": [IMAGE_TAG] if details.get("backdropPath") else [],
        "UserData": user_data(item_id),
        "ProviderIds": provider_ids(details),
        "Overview": details.get("overview") or "",
        "PrimaryImageAspectRatio": 2 / 3,
        "ProductionYear": year_of(details),
        "PremiereDate": premiere_date(details),
        "CommunityRating": community_rating(details),
        "CriticRating": critic_rating(details),
        "OfficialRating": parental_rating(details),
        "LocationType": "FileSystem",
        "People": [],
        "Genres": genres,
        "GenreItems": [name_guid("genre", genre) for genre in genres],
        "Studios": [name_guid("studio", row.get("name")) for row in studios if row.get("name")],
        "Taglines": [tagline] if tagline else [],
        "Tags": [row.get("name") for row in details.get("keywords") or [] if row.get("name")],
        "RemoteTrailers": [],
        "ExternalUrls": external_urls(kind, details),
        "Chapters": [],
        "LockedFields": [],
    }
    return dto


def _csv(raw):
    return {part.strip().lower() for part in (raw or "").split(",") if part.strip()}


def profile_supports(profile, container, codec):
    for entry in profile.get("DirectPlayProfiles") or []:
        if (entry.get("Type") or "").lower() != "video":
            continue
        containers = _csv(entry.get("Container"))
        codecs = _csv(entry.get("VideoCodec"))
        if container in containers and (not codecs or codec in codecs):
            return True
    return False


def playback_format(profile):
    """Choose MP4 or WebM from the client's direct-play profile.

    A missing profile keeps H.264. A profile that lists neither H.264 nor
    VP9 also gets H.264, because that is the file most clients can play.
    VP9 is used only when the profile can play WebM/VP9 and cannot play
    MP4/H.264.
    """
    if not profile:
        return "mp4"
    if profile_supports(profile, "mp4", "h264"):
        return "mp4"
    if profile_supports(profile, "webm", "vp9"):
        return "webm"
    return "mp4"


def media_stream(**fields):
    """One PlaybackInfo stream, including fields the Android app requires.

    Jellyfin for Android parses PlaybackInfo with kotlinx serialization.
    A missing non-null field fails that parse. The app then shows a black
    player and never requests the video.
    """
    stream = {
        "IsInterlaced": False,
        "IsDefault": True,
        "IsForced": False,
        "IsHearingImpaired": False,
        "IsOriginal": False,
        "IsExternal": False,
        "IsTextSubtitleStream": False,
        "SupportsExternalStream": False,
        "VideoRange": "SDR",
        "VideoRangeType": "SDR",
        "AudioSpatialFormat": "None",
    }
    stream.update(fields)
    return stream


def media_source(item_id, fmt="mp4"):
    ticks = int(render.VIDEO_SECONDS * 10_000_000)
    if fmt == "webm":
        container = "webm"
        streams = [
            media_stream(
                Codec="vp9", Type="Video", Index=0,
                Width=1920, Height=1080, DisplayTitle="1080p VP9",
                PixelFormat="yuv420p",
            ),
            media_stream(
                Codec="opus", Type="Audio", Index=1,
                Channels=2, SampleRate=48000, DisplayTitle="Opus stereo",
                VideoRange="Unknown", VideoRangeType="Unknown",
            ),
        ]
    else:
        container = "mp4"
        streams = [
            media_stream(
                Codec="h264", Type="Video", Index=0,
                Width=1920, Height=1080, DisplayTitle="1080p H264",
                Profile="Baseline", Level=40, PixelFormat="yuv420p",
                IsAVC=True,
            ),
            media_stream(
                Codec="aac", Type="Audio", Index=1,
                Channels=2, SampleRate=44100, Profile="LC",
                DisplayTitle="AAC stereo",
                VideoRange="Unknown", VideoRangeType="Unknown",
            ),
        ]
    return {
        "Protocol": "File",
        "Id": item_id,
        "Path": f"/videos/{item_id}/stream.{container}",
        "Type": "Default",
        "Container": container,
        "Name": "Request status",
        "IsRemote": False,
        "RunTimeTicks": ticks,
        "ReadAtNativeFramerate": False,
        "IgnoreDts": False,
        "IgnoreIndex": False,
        "GenPtsInput": False,
        "SupportsDirectPlay": True,
        "SupportsDirectStream": True,
        "SupportsTranscoding": False,
        "IsInfiniteStream": False,
        "RequiresOpening": False,
        "RequiresClosing": False,
        "RequiresLooping": False,
        "SupportsProbing": False,
        "TranscodingSubProtocol": "http",
        "HasSegments": False,
        "DefaultAudioStreamIndex": 1,
        "UseMostCompatibleTranscodingProfile": False,
        "VideoType": "VideoFile",
        "MediaStreams": streams,
        "MediaAttachments": [],
        "Formats": [],
        "RequiredHttpHeaders": {},
    }


def attach_source(dto):
    source = media_source(dto["Id"])
    dto["MediaSources"] = [source]
    dto["MediaStreams"] = source["MediaStreams"]
    dto["Container"] = source["Container"]
    dto["VideoType"] = "VideoFile"
    dto["PlayAccess"] = "Full"
    return dto


def movie_dto(tmdb_id, details, server_id):
    item_id = ids.make(ids.MOVIE, tmdb_id)
    dto = base_dto(item_id, title_of(details), "Movie", server_id, details)
    runtime = details.get("runtime")
    ticks = int(render.VIDEO_SECONDS * 10_000_000)
    if isinstance(runtime, (int, float)) and runtime > 0:
        ticks = int(runtime * 60 * 10_000_000)
    dto.update({
        "IsFolder": False,
        "MediaType": "Video",
        "RunTimeTicks": ticks,
        "CanDownload": False,
        "Overview": prefixed_overview(ids.MOVIE, details),
    })
    return without_nulls(attach_source(dto))


def series_dto(tmdb_id, details, server_id):
    item_id = ids.make(ids.SERIES, tmdb_id)
    seasons = [s for s in details.get("seasons") or [] if s.get("seasonNumber")]
    dto = base_dto(item_id, title_of(details), "Series", server_id, details)
    dto.update({
        "IsFolder": True,
        "ChildCount": len(seasons),
        "MediaType": "Unknown",
        "Status": "Continuing" if details.get("inProduction") else "Ended",
        "Overview": prefixed_overview(ids.SERIES, details),
    })
    return without_nulls(dto)


def season_dto(tmdb_id, season, details, server_id):
    item_id = ids.make(ids.SEASON, tmdb_id, season)
    dto = base_dto(item_id, f"Season {season}", "Season", server_id, details)
    dto.update({
        "IsFolder": True,
        "IndexNumber": season,
        "SeriesId": ids.make(ids.SERIES, tmdb_id),
        "SeriesName": title_of(details),
        "ChildCount": 1,
        "ParentId": ids.make(ids.SERIES, tmdb_id),
        "MediaType": "Unknown",
        "Overview": prefixed_overview(ids.SERIES, details, season),
    })
    return without_nulls(dto)


def episode_dto(tmdb_id, season, details, server_id):
    item_id = ids.make(ids.EPISODE, tmdb_id, season)
    if season:
        name = f"Request Season {season}"
        overview = library_notice(ids.SERIES, details, season)
        season_id = ids.make(ids.SEASON, tmdb_id, season)
        season_name = f"Season {season}"
        parent_id = season_id
    else:
        name = "Request Series"
        overview = library_notice(ids.SERIES, details)
        season_id = None
        season_name = None
        parent_id = ids.make(ids.SERIES, tmdb_id)
    dto = base_dto(item_id, name, "Episode", server_id, details)
    dto.update({
        "IsFolder": False,
        "MediaType": "Video",
        "IndexNumber": 1,
        "SeriesId": ids.make(ids.SERIES, tmdb_id),
        "SeriesName": title_of(details),
        "Overview": overview,
        "RunTimeTicks": int(render.VIDEO_SECONDS * 10_000_000),
        "CanDownload": False,
        "ParentId": parent_id,
    })
    if season_id:
        dto["SeasonId"] = season_id
        dto["SeasonName"] = season_name
        dto["ParentIndexNumber"] = season
    return without_nulls(attach_source(dto))


def _csv_set(raw):
    return {part.strip() for part in (raw or "").split(",") if part.strip()}


def wanted_types(query):
    """Movie and Series values this search is allowed to add as stubs.

    IncludeItemTypes wins when the client sends it. The Videos row sends
    MediaTypes=Video and ExcludeItemTypes=Movie, with no include list.
    A missing include list means Movie and Series only when the client
    also sent no media type. Otherwise that Videos row received the same
    stubs as the main search.
    """
    excluded = _csv_set(query.get("excludeitemtypes"))
    included = _csv_set(query.get("includeitemtypes"))
    if included:
        types = included
    elif query.get("mediatypes"):
        types = {"Movie"} if "Video" in _csv_set(query.get("mediatypes")) else set()
    else:
        types = {"Movie", "Series"}
    return types - excluded


def eligible_search(query, path):
    """True when this search should receive Seerr stubs.

    Later pages, parent-scoped searches, and searches that cannot show a
    movie or a show are left as library results only.
    """
    parts = [part.lower() for part in path.split("/") if part]
    items_path = parts == ["items"] or (len(parts) == 3 and parts[0] == "users" and parts[2] == "items")
    if not items_path:
        return False
    if not (query.get("searchterm") or "").strip():
        return False
    start = query.get("startindex") or "0"
    if start not in ("", "0"):
        return False
    if query.get("parentid"):
        return False
    types = wanted_types(query)
    return bool(types & {"Movie", "Series"})


def result_kind(row):
    media = row.get("mediaType")
    if media == "movie":
        return ids.MOVIE
    if media == "tv":
        return ids.SERIES
    return None


async def pick_stubs(app, rows, types):
    """Choose Seerr rows to show, at most STUB_LIMIT movies and shows.

    rows is Seerr page 1 only. Movies and shows have separate caps because
    Seerr often ranks several shows above the matching movie. A shared cap
    filled up on those shows and hid the movie.

    Blocklist checks run together after the cheap filters. A title already
    marked available is skipped here. add_stubs() also drops a TMDB id that
    is already on a hydrated library item, which covers a library hit whose
    Seerr status was missing.
    """
    pending = []
    for row in rows:
        kind = result_kind(row)
        if kind is None:
            continue
        if kind == ids.MOVIE and "Movie" not in types:
            continue
        if kind == ids.SERIES and "Series" not in types:
            continue
        if row.get("adult"):
            continue
        info = row.get("mediaInfo") or {}
        if info.get("status") in AVAILABLE:
            continue
        pending.append((kind, row))
    if not pending:
        return []
    blocked = await asyncio.gather(*[app.blocked(row["id"]) for _, row in pending])
    chosen = []
    counts = {ids.MOVIE: 0, ids.SERIES: 0}
    for (kind, row), is_blocked in zip(pending, blocked):
        if is_blocked or counts[kind] >= STUB_LIMIT:
            continue
        chosen.append((kind, row))
        counts[kind] += 1
        if counts[ids.MOVIE] >= STUB_LIMIT and counts[ids.SERIES] >= STUB_LIMIT:
            break
    return chosen


def request_user_id(request):
    parts = path_parts(request.path)
    if len(parts) == 3 and parts[0].lower() == "users" and parts[2].lower() == "items":
        return parts[1]
    query = _query(request)
    return query.get("userid") or ""


async def hydrate_ids(app, request, item_ids, user_id):
    """Load Jellyfin items for Meilisearch ids, in Meilisearch order.

    The caller's token is forwarded, so Jellyfin drops items this user
    cannot see. The search term is not forwarded: these ids are already
    the search result. Chunks stay at HYDRATE_CHUNK because one long ids
    URL makes Jellyfin return 414. A failed chunk fails the whole search
    so handle_search() can fall back to Jellyfin.
    """
    if not item_ids:
        return []
    kept = []
    for key, value in request.query.items():
        if key.lower() in HYDRATE_DROP or key.lower() == "ids":
            continue
        kept.append((key, value))
    if meili.hints_path(request.path) and not any(key.lower() == "fields" for key, _ in kept):
        kept.append(("fields", "PrimaryImageAspectRatio"))
    path = f"/Users/{user_id}/Items" if user_id else "/Items"
    chunks = [item_ids[i:i + HYDRATE_CHUNK] for i in range(0, len(item_ids), HYDRATE_CHUNK)]

    async def one(chunk):
        pairs = list(kept)
        pairs.append(("ids", ",".join(chunk)))
        status, payload = await app.jellyfin_json(request, path + "?" + urlencode(pairs))
        if status != 200 or not isinstance(payload, dict):
            return None
        return payload.get("Items") or []

    pages = await asyncio.gather(*[one(chunk) for chunk in chunks])
    if any(page is None for page in pages):
        return None
    found = {}
    for page in pages:
        for item in page:
            found[ids.normalize(item.get("Id"))] = item
    return [found[item_id] for item_id in item_ids if item_id in found]


async def merge_stubs(app, request, query, payload):
    if not eligible_search(query, request.path):
        return payload
    user = await app.current_user(request)
    if user is None:
        return payload
    term = query["searchterm"].strip()
    rows = await app.cached_search(term)
    return await add_stubs(app, request, query, payload, rows)


def insert_kind_stubs(items, kind, stubs):
    """Insert one kind's stubs after that kind's first STUB_INSERT_AT hits.

    The web client splits the combined list into Movies and Shows. Inserting
    at a combined index put Seerr shows ahead of the only library show when
    movies filled the first positions. If this kind has fewer library hits
    than STUB_INSERT_AT, its stubs are appended.
    """
    if not stubs:
        return items
    out = []
    seen = 0
    inserted = False
    for item in items:
        if item.get("Type") == kind:
            if not inserted and seen >= STUB_INSERT_AT:
                out.extend(stubs)
                inserted = True
            seen += 1
        out.append(item)
    if not inserted:
        out.extend(stubs)
    return out


async def add_stubs(app, request, query, payload, rows):
    """Add Seerr stubs to a library search payload and update the total."""
    stubs = await pick_stubs(app, rows, wanted_types(query))
    items = list(payload.get("Items") or [])
    existing = {(item.get("ProviderIds") or {}).get("Tmdb") for item in items}
    server_id = items[0].get("ServerId") if items else app.server_id()
    if not server_id:
        server_id = (await server_id_lookup(app, request)) or ""
    added = []
    for kind, row in stubs:
        if str(row["id"]) in existing:
            continue
        if kind == ids.MOVIE:
            added.append(movie_dto(row["id"], row, server_id))
        else:
            added.append(series_dto(row["id"], row, server_id))
    movie_stubs = [item for item in added if item.get("Type") == "Movie"]
    series_stubs = [item for item in added if item.get("Type") == "Series"]
    items = insert_kind_stubs(items, "Movie", movie_stubs)
    items = insert_kind_stubs(items, "Series", series_stubs)
    payload["Items"] = items
    added = len(added)
    if "TotalRecordCount" in payload:
        payload["TotalRecordCount"] = int(payload.get("TotalRecordCount") or 0) + added
    return payload


async def proxy_search(app, request):
    status, headers, body = await app.jellyfin(request)
    query = _query(request)
    if status != 200 or not eligible_search(query, request.path):
        return proxy_response(status, headers, body)
    user = await app.current_user(request)
    if user is None:
        return proxy_response(status, headers, body)
    try:
        payload = json.loads(body)
    except Exception:
        return proxy_response(status, headers, body)
    payload = await merge_stubs(app, request, query, payload)
    return web.json_response(payload)


async def meili_search_response(app, request):
    """Answer a search from Meilisearch, or return None to fall back.

    Meilisearch and Seerr run together. User lookup runs with them unless
    the client already sent the user id and a token. Hydration still uses
    that token, so a forged user id cannot read another user's library.
    """
    query = _query(request)
    term = (query.get("searchterm") or "").strip()
    if not term:
        return None
    eligible = eligible_search(query, request.path)
    user_id = request_user_id(request)
    # Skip /Users/Me when the client already sent both the user id and a
    # token. The token is what hydration trusts.
    user_task = None
    if user_id and _token(request):
        user = {"Id": user_id}
    else:
        user_task = asyncio.create_task(app.current_user(request))
        user = None
    seerr_task = asyncio.create_task(app.cached_search(term)) if eligible else None
    found = await app.meili_search(term, query, request.path)
    if found is None:
        if user_task:
            user_task.cancel()
        if seerr_task:
            seerr_task.cancel()
        return None
    if user_task:
        user = await user_task
        if not user_id:
            user_id = (user or {}).get("Id") or ""
    items = await hydrate_ids(app, request, found["ids"], user_id)
    if items is None:
        if seerr_task:
            seerr_task.cancel()
        return None
    if meili.hints_path(request.path):
        hints = [meili.as_hint(item) for item in items]
        return web.json_response({"SearchHints": hints, "TotalRecordCount": found["total"]})
    payload = {
        "Items": items,
        "TotalRecordCount": found["total"],
        "StartIndex": meili.search_offset(query),
    }
    if eligible and user is not None and seerr_task is not None:
        rows = await seerr_task
        payload = await add_stubs(app, request, query, payload, rows)
    elif seerr_task is not None:
        seerr_task.cancel()
    return web.json_response(payload)


async def handle_search(app, request):
    """Search entry point. Direct Meilisearch first, then the Jellyfin proxy."""
    if app.meili_ready() and meili.handles(request.path):
        response = await meili_search_response(app, request)
        if response is not None:
            return response
        LOG.warning("meilisearch search fell back to jellyfin")
    return await proxy_search(app, request)


async def server_id_lookup(app, request):
    status, _, body = await app.jellyfin(request, "GET", "/System/Info/Public")
    if status != 200:
        return ""
    try:
        return json.loads(body).get("Id") or ""
    except Exception:
        return ""


def proxy_response(status, headers, body):
    out = web.Response(status=status, body=body)
    for key, value in headers.items():
        if key.lower() not in HOP and key.lower() != "content-type":
            out.headers[key] = value
    if headers.get("Content-Type"):
        out.headers["Content-Type"] = headers["Content-Type"]
    return out


def path_parts(path):
    return [part for part in path.split("/") if part]


def fake_in_request(request):
    if ids.mentions_fake(request.path):
        return True
    for key, value in request.query.items():
        if key.lower() in ID_QUERY_KEYS and ids.mentions_fake(value):
            return True
    return False


async def details_for(app, kind, tmdb_id):
    details = await app.media_details(ids.MOVIE if kind == ids.MOVIE else ids.SERIES, tmdb_id)
    return details


async def with_ratings(app, kind, tmdb_id, details):
    """Attach Rotten Tomatoes, and IMDb when Seerr has it, for the details page."""
    key = f"ratings:{kind}:{tmdb_id}"
    now = time.monotonic()
    hit = app.cache.get(key)
    if hit and now - hit[0] < CACHE_SECONDS:
        ratings = hit[1]
    else:
        if kind == ids.MOVIE:
            status, payload = await app.seerr(
                "GET", f"/api/v1/movie/{int(tmdb_id)}/ratingscombined", timeout=8
            )
            ratings = payload if status == 200 and isinstance(payload, dict) else {}
        else:
            status, payload = await app.seerr(
                "GET", f"/api/v1/tv/{int(tmdb_id)}/ratings", timeout=8
            )
            ratings = {"rt": payload} if status == 200 and isinstance(payload, dict) else {}
        app.cache[key] = (now, ratings)
    enriched = dict(details)
    enriched["_ratings"] = ratings
    return enriched


async def dto_for(app, item_id, server_id):
    parsed = ids.parse(item_id)
    if not parsed:
        return None
    kind, season, tmdb_id = parsed
    details = await details_for(app, kind, tmdb_id)
    if not details:
        return None
    details = await with_ratings(app, kind, tmdb_id, details)
    if kind == ids.MOVIE:
        return movie_dto(tmdb_id, details, server_id)
    if kind == ids.SERIES:
        return series_dto(tmdb_id, details, server_id)
    if kind == ids.SEASON:
        return season_dto(tmdb_id, season, details, server_id)
    return episode_dto(tmdb_id, season, details, server_id)


async def handle_ids_query(app, request):
    query = _query(request)
    raw = request.query.get("ids") or request.query.get("Ids") or ""
    wanted = [part for part in raw.split(",") if part]
    real = [part for part in wanted if not ids.is_fake(part)]
    fake = [part for part in wanted if ids.is_fake(part)]
    items = []
    total = 0
    server_id = app.server_id() or await server_id_lookup(app, request)
    if real:
        pairs = [(k, v) for k, v in request.query.items() if k.lower() != "ids"]
        pairs.append(("ids", ",".join(real)))
        path = request.path + "?" + urlencode(pairs)
        status, _, body = await app.jellyfin(request, "GET", path)
        if status != 200:
            return web.Response(status=status, body=body)
        payload = json.loads(body)
        items.extend(payload.get("Items") or [])
        total = int(payload.get("TotalRecordCount") or len(items))
        if items and items[0].get("ServerId"):
            server_id = items[0]["ServerId"]
    for item_id in fake:
        dto = await dto_for(app, item_id, server_id)
        if dto:
            items.append(dto)
            total += 1
    return web.json_response({"Items": items, "TotalRecordCount": total, "StartIndex": 0})


async def handle_item(app, request, item_id):
    user_needed = "/users/" in request.path.lower()
    if user_needed and await app.current_user(request) is None and _token(request):
        return web.Response(status=401)
    server_id = app.server_id() or await server_id_lookup(app, request)
    dto = await dto_for(app, item_id, server_id)
    if not dto:
        return web.Response(status=404, text="Not found")
    schedule_prewarm(app, item_id)
    return web.json_response(dto)


async def handle_seasons(app, request, series_id):
    parsed = ids.parse(series_id)
    if not parsed or parsed[0] != ids.SERIES:
        return web.Response(status=404)
    details = await details_for(app, ids.SERIES, parsed[2])
    if not details:
        return web.Response(status=404)
    server_id = app.server_id() or await server_id_lookup(app, request)
    items = []
    for row in details.get("seasons") or []:
        number = row.get("seasonNumber") or 0
        if number <= 0:
            continue
        items.append(season_dto(parsed[2], number, details, server_id))
    return web.json_response(query_result(items))


async def handle_episodes(app, request, series_id):
    """Return the one playable stub episode for this series request."""
    parsed = ids.parse(series_id)
    if not parsed or parsed[0] != ids.SERIES:
        return web.Response(status=404)
    query = _query(request)
    season_id = query.get("seasonid")
    season_parsed = ids.parse(season_id) if season_id else None
    start_parsed = ids.parse(query.get("startitemid") or "")
    details = await details_for(app, ids.SERIES, parsed[2])
    if not details:
        return web.Response(status=404)
    server_id = app.server_id() or await server_id_lookup(app, request)
    # One playable item only. A real episode list would let autoplay open
    # the next season and request it. No season and no start item means
    # series Play, which uses episode season 0 and requests the whole show.
    # A season id, or an episode start id, selects that season only.
    if season_parsed and season_parsed[0] == ids.SEASON and season_parsed[2] == parsed[2]:
        season = season_parsed[1]
    elif start_parsed and start_parsed[0] == ids.EPISODE and start_parsed[2] == parsed[2]:
        season = start_parsed[1]
    elif not season_id and not query.get("startitemid"):
        season = 0
    else:
        return web.json_response(query_result([]))
    item = episode_dto(parsed[2], season, details, server_id)
    return web.json_response(query_result([item]))


async def handle_image(app, request, item_id):
    parsed = ids.parse(item_id)
    if not parsed:
        return web.Response(status=404)
    kind, season, tmdb_id = parsed
    details = await details_for(app, kind, tmdb_id)
    if not details:
        return web.Response(status=404)
    query = _query(request)
    width = int(query["fillwidth"]) if query.get("fillwidth", "").isdigit() else None
    height = int(query["fillheight"]) if query.get("fillheight", "").isdigit() else None
    if query.get("maxwidth", "").isdigit():
        width = width or int(query["maxwidth"])
    if query.get("maxheight", "").isdigit():
        height = height or int(query["maxheight"])
    art = await app.art_bytes(details.get("posterPath") or details.get("backdropPath"))
    if "backdrop" in request.path.lower():
        image = render.dim_image(art)
    else:
        season_no = season if kind in (ids.SEASON, ids.EPISODE) and season else None
        if season_no:
            coming = requested(details, season_no)
        elif kind in (ids.SERIES, ids.SEASON, ids.EPISODE):
            coming = series_coming_soon(details)
        else:
            coming = requested(details)
        banner = "Coming soon!" if coming else "Request me!"
        image = render.poster_image(banner, art)
    if width or height:
        image = render._fit(image, width, height)
    quality = int(query["quality"]) if query.get("quality", "").isdigit() else 90
    return web.Response(body=render.jpeg_bytes(image, quality), content_type="image/jpeg")


def playback_payload(item_id, session_id, fmt="mp4"):
    return {"MediaSources": [media_source(item_id, fmt)], "PlaySessionId": session_id}


async def handle_playback_info(app, request, item_id):
    if not ids.parse(item_id):
        return web.Response(status=404)
    user = await app.current_user(request)
    if user is None:
        return web.Response(status=401)
    profile = {}
    if request.can_read_body:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if isinstance(body, dict):
            profile = body.get("DeviceProfile") or {}
    fmt = playback_format(profile if isinstance(profile, dict) else {})
    schedule_prewarm(app, item_id, fmt)
    payload = playback_payload(ids.normalize(item_id), "jellyinlinerequests", fmt)
    # The Android TV player builds the stream URL itself and sends no token.
    # It does copy this ETag into that URL as tag.
    payload["MediaSources"][0]["ETag"] = app.issue_play_ticket(user, item_id)
    return web.json_response(without_nulls(payload))


def play_target(item_id):
    parsed = ids.parse(item_id)
    if not parsed:
        return None
    kind, season, tmdb_id = parsed
    if kind == ids.MOVIE:
        return "movie", tmdb_id, None
    if kind == ids.SERIES or (kind == ids.EPISODE and season == 0):
        return "tv", tmdb_id, None
    if kind in (ids.EPISODE, ids.SEASON):
        return "tv", tmdb_id, season
    return None


async def submit_request(app, request, media_type, tmdb_id, season, item_id):
    """Submit if needed and return the status-video text.

    Any unexpected error becomes the same failure line the client already
    knows how to show. The exception is logged and does not escape into
    the video response.
    """
    try:
        return await submit_request_body(app, request, media_type, tmdb_id, season, item_id)
    except Exception:
        LOG.exception("request failed")
        return REQUEST_FAILED


async def submit_request_body(app, request, media_type, tmdb_id, season, item_id):
    """Decide whether Play should request, and send that request once.

    Status is checked before the user is resolved, so a title that is
    already requested can show Coming soon even when this Jellyfin user
    has no Seerr account. A new request needs the linked Seerr user and
    is sent as that user, never as the API key's admin account.
    """
    details = await app.media_details(ids.MOVIE if media_type == "movie" else ids.SERIES, tmdb_id) or {}
    existing = existing_play_message(media_type, details, season)
    if existing:
        return existing
    if app.settings["dry_run"]:
        return "Dry run. This request was not sent."
    if not requests_open(app.settings["gate"]):
        return render.SERVER_FULL
    user = await app.play_user(request, item_id)
    if user is None:
        return "Sorry, the request failed. No matching user in Seerr."
    seerr_user = await app.seerr_user(user["Id"], create=True)
    if not seerr_user:
        return REQUEST_FAILED
    seerr_id = seerr_user.get("id")
    if seerr_id is None:
        return REQUEST_FAILED
    key = f"req:{seerr_id}:{media_type}:{tmdb_id}:{season or 0}"
    async with app.lock_for(key):
        if key in app.submitted:
            return "Already requested."
        details = await app.media_details(ids.MOVIE if media_type == "movie" else ids.SERIES, tmdb_id) or {}
        existing = existing_play_message(media_type, details, season)
        if existing:
            return existing
        body = {"mediaType": media_type, "mediaId": tmdb_id}
        if media_type == "tv" and season:
            status = season_status(details, season)
            if status in AVAILABLE:
                return "This is already in the library."
            if status in PENDING:
                app.submitted.add(key)
                return "Already requested."
            body["seasons"] = [season]
        elif media_type == "tv":
            seasons = requestable_seasons(details)
            if not seasons:
                app.submitted.add(key)
                if media_status(details) in AVAILABLE:
                    return "This is already in the library."
                return "Already requested."
            body["seasons"] = seasons
        else:
            status = media_status(details)
            if status in AVAILABLE:
                return "This is already in the library."
            if status in PENDING:
                app.submitted.add(key)
                return "Already requested."
        code, payload = await app.seerr(
            "POST", "/api/v1/request", user_id=seerr_id, json_body=body
        )
        if code in (200, 201):
            app.submitted.add(key)
            app.forget_details(ids.MOVIE if media_type == "movie" else ids.SERIES, tmdb_id)
            return request_thanks(media_type)
        if code == 409:
            app.submitted.add(key)
            return "Already requested."
        if code == 202:
            return "Those seasons are already requested or available."
        LOG.warning("request failed: %s %s", code, payload)
        return REQUEST_FAILED


REQUEST_FAILED = "Sorry, the request didn't go through. Try again later."


def request_thanks(media_type):
    noun = "movie" if media_type == "movie" else "show"
    return (
        f"Thanks for requesting the {noun}! The download will start soon.\n"
        "Check back later for status updates"
    )


def play_title(details, media_type, season):
    title = title_of(details, "Request")
    if season:
        return f"{title} — Season {season}"
    if media_type == "tv":
        return f"{title} — Entire series"
    return title


def known_play_message(app):
    """Status text that does not depend on the Seerr request result.

    Dry run and a closed gate are known when the details page opens, so
    the video can be encoded before Play. Any other outcome is known only
    after Play talks to Seerr.
    """
    if app.settings["dry_run"]:
        return "Dry run. This request was not sent."
    if not requests_open(app.settings["gate"]):
        return render.SERVER_FULL
    return None


async def prewarm_video(app, item_id, fmt=None):
    message = known_play_message(app)
    target = play_target(item_id)
    if not message or not target:
        return
    media_type, tmdb_id, season = target
    details = await app.media_details(ids.MOVIE if media_type == "movie" else ids.SERIES, tmdb_id) or {}
    art = await app.art_bytes(details.get("backdropPath") or details.get("posterPath"))
    formats = (fmt,) if fmt in ("mp4", "webm") else ("mp4", "webm")
    lines = [message]
    title = play_title(details, media_type, season)
    for one in formats:
        await asyncio.to_thread(
            render.video_path, app.settings["cache"], title, lines, art, one
        )


def schedule_prewarm(app, item_id, fmt=None):
    if known_play_message(app) is None or play_target(item_id) is None:
        return
    task = asyncio.create_task(prewarm_video(app, item_id, fmt))
    app.prewarm_tasks.add(task)
    task.add_done_callback(app.prewarm_tasks.discard)


async def handle_stream(app, request, item_id):
    """Submit the request if needed, then return the status video.

    Details are refetched so the card reflects a request that just landed.
    A failure while drawing the card returns 503. The request itself may
    already have been sent.
    """
    target = play_target(item_id)
    if not target:
        return web.Response(status=404)
    media_type, tmdb_id, season = target
    details = {}
    message = REQUEST_FAILED
    try:
        kind = ids.MOVIE if media_type == "movie" else ids.SERIES
        app.forget_details(kind, tmdb_id)
        details = await app.media_details(kind, tmdb_id) or {}
        message = await submit_request(app, request, media_type, tmdb_id, season, item_id)
        LOG.info("play %s %s season %s: %s", media_type, tmdb_id, season or 0, message)
    except Exception:
        LOG.exception("status lookup failed")
    art = None
    try:
        art = await app.art_bytes(details.get("backdropPath") or details.get("posterPath"))
    except Exception:
        LOG.exception("status art failed")
    fmt = "webm" if request.path.lower().endswith(".webm") else "mp4"
    try:
        path = await asyncio.to_thread(
            render.video_path,
            app.settings["cache"],
            play_title(details, media_type, season),
            message.split("\n"),
            art,
            fmt,
        )
        return range_file(request, path, "video/webm" if fmt == "webm" else "video/mp4")
    except Exception:
        LOG.exception("status video failed")
        return web.Response(status=503, text="The status video could not be prepared.")


def range_file(request, path, content_type="video/mp4"):
    size = os.path.getsize(path)
    start, end = 0, size - 1
    status = 200
    header = request.headers.get("Range")
    if header and header.startswith("bytes="):
        spec = header.split("=", 1)[1].split(",")[0]
        left, _, right = spec.partition("-")
        if left:
            start = int(left)
        if right:
            end = int(right)
        end = min(end, size - 1)
        start = min(start, end)
        status = 206
    length = end - start + 1
    with open(path, "rb") as handle:
        handle.seek(start)
        body = handle.read(length)
    resp = web.Response(status=status, body=body, content_type=content_type)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Content-Length"] = str(length)
    if status == 206:
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return resp


async def empty_list(_app, _request):
    return web.json_response(query_result([]))


async def dispatch(request):
    """Route one client request. See the module docstring for the split."""
    app = request.app["shim"]
    path = request.path
    lower = path.lower()
    if lower == "/health":
        return web.Response(text="ok")

    query = _query(request)
    if any(key.lower() in SEARCH_KEYS for key in request.query) and not fake_in_request(request):
        if request.method == "GET":
            return await handle_search(app, request)
        status, headers, body = await app.jellyfin(request)
        return proxy_response(status, headers, body)

    if not fake_in_request(request):
        status, headers, body = await app.jellyfin(request)
        return proxy_response(status, headers, body)

    parts_now = [part.lower() for part in path.split("/") if part]
    items_list = parts_now == ["items"] or (
        len(parts_now) == 3 and parts_now[0] == "users" and parts_now[2] == "items"
    )
    if request.method == "GET" and items_list and query.get("ids"):
        return await handle_ids_query(app, request)

    parts = path_parts(path)
    lower_parts = [p.lower() for p in parts]

    # /Items/{id} and /Users/{user}/Items/{id}
    if request.method == "GET" and lower_parts[:1] == ["items"] and len(lower_parts) == 2 and ids.is_fake(parts[1]):
        return await handle_item(app, request, parts[1])
    if request.method == "GET" and lower_parts[:1] == ["users"] and len(lower_parts) == 4 and lower_parts[2] == "items" and ids.is_fake(parts[3]):
        return await handle_item(app, request, parts[3])

    # images
    if request.method == "GET" and "images" in lower_parts:
        for part in parts:
            if ids.is_fake(part):
                return await handle_image(app, request, part)

    if request.method == "GET" and lower_parts[:1] == ["shows"] and len(lower_parts) == 3 and ids.is_fake(parts[1]):
        if lower_parts[2] == "seasons":
            return await handle_seasons(app, request, parts[1])
        if lower_parts[2] == "episodes":
            return await handle_episodes(app, request, parts[1])
    # /Shows/NextUp?SeriesId=<stub> must not be proxied. Jellyfin ignores
    # the unknown series id and returns the user's real Next Up row.
    if request.method == "GET" and lower_parts == ["shows", "nextup"] and ids.mentions_fake(query.get("seriesid") or ""):
        return await empty_list(app, request)
    # Android TV asks for upcoming episodes with parentId=<stub series>.
    # A 404 here is not what that page expects.
    if request.method == "GET" and lower_parts == ["shows", "upcoming"] and ids.mentions_fake(query.get("parentid") or ""):
        return await empty_list(app, request)

    if lower_parts[:1] == ["items"] and len(lower_parts) == 3 and lower_parts[2] == "playbackinfo" and ids.is_fake(parts[1]):
        return await handle_playback_info(app, request, parts[1])

    if request.method in ("GET", "HEAD") and lower_parts[:1] == ["videos"] and len(parts) >= 2 and ids.is_fake(parts[1]):
        leaf = lower_parts[-1]
        if leaf.startswith("stream") or leaf.endswith(".m3u8") or leaf.endswith(".ts"):
            if request.method == "HEAD":
                kind = "video/webm" if leaf.endswith(".webm") else "video/mp4"
                return web.Response(content_type=kind)
            return await handle_stream(app, request, parts[1])

    # Unhandled stub routes 404. Some clients then leave the details page,
    # so the extra routes those pages call return an empty success body.
    if request.method == "GET" and any(ids.is_fake(part) for part in parts):
        # Ancestors, special features, local trailers, and additional parts
        # are bare arrays in Jellyfin. The web client calls find() on them
        # and abandons the page if the body is an object.
        if lower_parts[-1] in {
            "ancestors", "specialfeatures", "localtrailers", "additionalparts",
        }:
            return web.json_response([])
        if lower_parts[-1] == "thememedia":
            # Theme media is an object. The web client reads OwnerId and
            # ThemeSongsResult.Items.
            empty = {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
            owner = next((part for part in parts if ids.is_fake(part)), "")
            return web.json_response({
                "OwnerId": owner,
                "ThemeVideosResult": empty,
                "ThemeSongsResult": empty,
                "SoundtrackSongsResult": empty,
            })
        if lower_parts[-1] in {
            "similar", "collections", "intros", "mediasegments",
        } or lower.startswith("/mediasegments/"):
            return await empty_list(app, request)
        if lower_parts[0] in {"userplayeditems", "userfavoriteitems"}:
            return web.json_response(user_data(parts[-1]))

    return web.Response(status=404, text="Not found")


def build_app(settings, session):
    app = web.Application()
    app["shim"] = App(session, settings)
    app.router.add_route("*", "/{tail:.*}", dispatch)
    return app


def load_settings():
    """Read process environment. README.md documents each variable."""
    return {
        "jellyfin": os.environ.get("JELLYFIN_URL", "http://jellyfin:8096").rstrip("/"),
        "seerr": os.environ.get("SEERR_URL", "http://seerr:5055").rstrip("/"),
        "seerr_key": os.environ["SEERR_API_KEY"],
        "gate": os.environ.get("GATE_FILE", "/gate/seerr-gate.yml"),
        "dry_run": os.environ.get("REQUEST_DRY_RUN", "") == "1",
        "import_users": os.environ.get("SEERR_IMPORT_USERS", "1") != "0",
        "cache": os.environ.get("CACHE_DIR", "/tmp/jellyinlinerequests"),
        "server_id": os.environ.get("JELLYFIN_SERVER_ID", ""),
        "meili_search": os.environ.get("MEILI_SEARCH", "") == "1",
        "meili": os.environ.get("MEILI_URL", "http://meilisearch2:7700").rstrip("/"),
        "meili_key": os.environ.get("MEILI_API_KEY") or os.environ.get("MEILI_MASTER_KEY") or "",
        "meili_index": os.environ.get("MEILI_INDEX", "jellyfin"),
        "meili_limit": _env_int("MEILI_SEARCH_LIMIT", 800),
        "meili_type_limit": _env_int("MEILI_TYPE_LIMIT", 20),
        "meili_strategy": os.environ.get("MEILI_MATCHING_STRATEGY", "frequency"),
        "meili_min_score": _env_int("MEILI_MIN_SCORE", 50),
    }


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


async def _run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load_settings()
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        app = build_app(settings, session)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", "8080")))
        await site.start()
        LOG.info(
            "listening, jellyfin=%s dry_run=%s meili_search=%s",
            settings["jellyfin"],
            settings["dry_run"],
            settings["meili_search"],
        )
        while True:
            await asyncio.sleep(3600)


def main():
    asyncio.run(_run())

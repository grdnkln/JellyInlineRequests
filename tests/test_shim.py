"""HTTP tests for search stubs, client response shapes, and Play.

Jellyfin, Seerr, and Meilisearch are faked. The tests drive the aiohttp
app the same way a client would, including the query shapes that caused
stub, playback, and details-page bugs.
"""

import asyncio
import json
from urllib.parse import unquote

import pytest
from aiohttp.test_utils import TestClient, TestServer

from jellyinlinerequests import ids, render
from jellyinlinerequests.app import build_app
from jellyinlinerequests.gate import requests_open


MOVIE = ids.make(ids.MOVIE, 999001)
SERIES = ids.make(ids.SERIES, 1399)
SEASON = ids.make(ids.SEASON, 1399, 2)
EPISODE = ids.make(ids.EPISODE, 1399, 2)
OTHER_EPISODE = ids.make(ids.EPISODE, 1399, 3)
SERIES_EPISODE = ids.make(ids.EPISODE, 1399, 0)
PARTIAL = ids.make(ids.SERIES, 30474)
PARTIAL_SEASON_2 = ids.make(ids.SEASON, 30474, 2)
PARTIAL_SEASON_3 = ids.make(ids.SEASON, 30474, 3)


class FakeResponse:
    def __init__(self, status, payload=None, body=None, content_type="application/json"):
        self.status = status
        self._payload = payload
        self._body = body if body is not None else (json.dumps(payload).encode() if payload is not None else b"")
        self.content_type = content_type
        self.headers = {"Content-Type": content_type}

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self):
        self.calls = []
        self.users = {"user-1": {"id": 7, "permissions": 32}}
        self.requests = []
        self.import_calls = 0
        self.search_status = 200
        self.library = {"Items": [{"Id": "abc", "Name": "Local", "ProviderIds": {}, "ServerId": "srv"}], "TotalRecordCount": 1}
        self.meili_status = 200
        self.meili_hits = [
            {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "itemType": "Movie", "_rankingScore": 0.9},
            {"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "itemType": "Episode", "_rankingScore": 0.8},
            {"id": "cccccccccccccccccccccccccccccccc", "itemType": "Person", "_rankingScore": 0.7},
        ]
        self.by_id = {
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
                "Id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "Name": "Local Episode", "Type": "Episode",
                "ProviderIds": {}, "ServerId": "srv",
            },
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": {
                "Id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "Name": "Local", "Type": "Movie",
                "ProviderIds": {}, "ServerId": "srv",
            },
            "cccccccccccccccccccccccccccccccc": {
                "Id": "cccccccccccccccccccccccccccccccc", "Name": "Local Person", "Type": "Person",
                "ProviderIds": {}, "ServerId": "srv", "ImageTags": {"Primary": "tag"},
            },
        }

    def request(self, method, url, headers=None, data=None, json=None, timeout=None, allow_redirects=False):
        url = str(url)
        self.calls.append((method, url, headers or {}, json))
        return self._route(method, url, headers or {}, json)

    def get(self, url, timeout=None):
        self.calls.append(("GET", url, {}, None))
        return FakeResponse(404, body=b"", content_type="text/plain")

    def _route(self, method, url, headers, body):
        if url.endswith("/Users/Me"):
            token = ""
            auth = headers.get("Authorization") or ""
            if "good" in auth:
                return FakeResponse(200, {"Id": "user-1", "Name": "Ada"})
            return FakeResponse(401, {"error": "no"})
        if "/indexes/" in url and url.rstrip("/").endswith("/search"):
            if self.meili_status != 200:
                return FakeResponse(self.meili_status, {"message": "down"})
            hits = list(self.meili_hits)
            filt = (body or {}).get("filter") or ""
            if 'itemType = "' in filt:
                wanted = filt.split('itemType = "', 1)[1].split('"', 1)[0]
                hits = [hit for hit in hits if hit.get("itemType") == wanted]
            limit = int((body or {}).get("limit") or len(hits))
            return FakeResponse(200, {"hits": hits[:limit], "estimatedTotalHits": len(hits)})
        if "/Items?" in url or url.endswith("/Items") or "/Items?" in url or "searchTerm=" in url or "SearchTerm=" in url:
            if "ids=" in url.lower():
                if not self.by_id:
                    return FakeResponse(200, {"Items": [], "TotalRecordCount": 0})
                raw = unquote(url.split("ids=", 1)[-1].split("&", 1)[0])
                wanted = [part for part in raw.split(",") if part]
                # Return library rows out of Meilisearch order so the shim has to restore it.
                items = [self.by_id[item_id] for item_id in reversed(wanted) if item_id in self.by_id]
                return FakeResponse(200, {"Items": items, "TotalRecordCount": len(items)})
            return FakeResponse(200, self.library)
        if url.endswith("/System/Info/Public"):
            return FakeResponse(200, {"Id": "srv"})
        if "/api/v1/search?" in url:
            if self.search_status != 200:
                return FakeResponse(self.search_status, {"message": "down"})
            # Seerr rejects '+' used as a space, and a raw apostrophe.
            query = url.split("?", 1)[-1]
            if "+" in query or "'" in query:
                return FakeResponse(400, {"message": "Parameter 'query' must be url encoded."})
            results = [
                {"id": 603, "mediaType": "movie", "title": "Owned", "mediaInfo": {"status": 5}, "posterPath": None},
                {"id": 999001, "mediaType": "movie", "title": "Missing Movie", "posterPath": None},
                {"id": 1399, "mediaType": "tv", "name": "Missing Show", "posterPath": None},
                {"id": 5, "mediaType": "person", "name": "Someone"},
            ]
            if "crowded" in url:
                results = [
                    {"id": 2000 + n, "mediaType": "tv", "name": f"Show {n}", "posterPath": None}
                    for n in range(6)
                ] + [{"id": 999001, "mediaType": "movie", "title": "Missing Movie", "posterPath": None}]
            return FakeResponse(200, {"results": results})
        if "/api/v1/blocklist/" in url:
            return FakeResponse(404, {"message": "no"})
        if "/api/v1/user/jellyfin/" in url:
            jid = url.rsplit("/", 1)[-1]
            user = self.users.get(jid)
            if not user:
                return FakeResponse(404, {"message": "User not found."})
            return FakeResponse(200, user)
        if url.endswith("/api/v1/user/import-from-jellyfin"):
            self.import_calls += 1
            for jid in (body or {}).get("jellyfinUserIds") or []:
                self.users[jid] = {"id": 9, "permissions": 32}
            return FakeResponse(201, [])
        if "/api/v1/movie/" in url and url.rstrip("/").endswith("/ratingscombined"):
            return FakeResponse(200, {
                "rt": {
                    "criticsScore": 13,
                    "criticsRating": "Rotten",
                    "url": "https://www.rottentomatoes.com/m/missing_movie",
                },
                "imdb": {"criticsScore": 4.6, "url": "https://www.imdb.com/title/tt1302067"},
            })
        if "/api/v1/tv/" in url and url.rstrip("/").endswith("/ratings"):
            return FakeResponse(200, {
                "criticsScore": 89,
                "criticsRating": "Fresh",
                "url": "https://www.rottentomatoes.com/tv/missing_show",
            })
        if "/api/v1/movie/" in url:
            tmdb = int(url.rsplit("/", 1)[-1])
            status = 5 if tmdb == 603 else None
            info = {"status": status} if status else None
            overview = "A missing movie."
            requests = []
            if tmdb == 999002:
                status = 2
                requests = [{"status": 1, "createdAt": "2026-12-24T03:49:34.000Z"}]
            if tmdb in (999003, 999004):
                status = 3
                requests = [{"status": 2, "createdAt": "2026-12-24T03:49:34.000Z"}]
            if status:
                info = {"status": status, "requests": requests}
            if tmdb == 999003:
                info["downloadStatus"] = [{
                    "status": "paused",
                    "size": 1000,
                    "sizeLeft": 590,
                }]
            if tmdb == 999004:
                info["downloadStatus"] = [{
                    "status": "downloading",
                    "size": 1000,
                    "sizeLeft": 420,
                }]
            return FakeResponse(200, {
                "id": tmdb,
                "title": "Missing Movie",
                "overview": overview,
                "mediaInfo": info,
                "posterPath": None,
                "tagline": "Life's a pic-a-nic.",
                "releaseDate": "2010-12-17",
                "voteAverage": 5.6,
                "runtime": 80,
                "imdbId": "tt1302067",
                "homepage": "http://www.yogibear.com/",
                "genres": [{"id": 35, "name": "Comedy"}, {"id": 16, "name": "Animation"}],
                "keywords": [{"id": 1, "name": "picnic"}, {"id": 2, "name": "bear"}],
                "productionCompanies": [{"name": "Sunswept Entertainment"}],
                "externalIds": {"imdbId": "tt1302067"},
                "releases": {
                    "results": [{
                        "iso_3166_1": "US",
                        "release_dates": [{
                            "certification": "PG",
                            "type": 3,
                            "release_date": "2010-12-17T00:00:00.000Z",
                        }],
                    }],
                },
            })
        if "/api/v1/tv/" in url and "/season/" not in url:
            tmdb = int(url.rsplit("/", 1)[-1])
            if tmdb == 30474:
                # Seerr often names seasons "3" and leaves mediaInfo.seasons empty
                # after a single-season request.
                return FakeResponse(200, {
                    "id": 30474,
                    "name": "Partial Show",
                    "overview": "A partly requested show.",
                    "posterPath": None,
                    "seasons": [
                        {"seasonNumber": 2, "name": "2"},
                        {"seasonNumber": 3, "name": "3"},
                    ],
                    "mediaInfo": {
                        "status": 3,
                        "seasons": [],
                        "requests": [{
                            "status": 2,
                            "createdAt": "2026-12-24T03:49:34.000Z",
                            "seasons": [{"seasonNumber": 3}],
                        }],
                    },
                })
            return FakeResponse(200, {
                "id": 1399,
                "name": "Missing Show",
                "overview": "A missing show.",
                "posterPath": None,
                "tagline": "Winter is coming.",
                "firstAirDate": "2011-04-17",
                "voteAverage": 8.5,
                "homepage": "https://www.hbo.com/game-of-thrones",
                "genres": [{"id": 18, "name": "Drama"}],
                "keywords": [{"id": 3, "name": "dragon"}],
                "networks": [{"name": "HBO"}],
                "externalIds": {"imdbId": "tt0944947", "tvdbId": 121361},
                "contentRatings": {
                    "results": [
                        {"iso_3166_1": "US", "rating": "TV-MA"},
                        {"iso_3166_1": "CA", "rating": "18+"},
                    ],
                },
                "seasons": [
                    {"seasonNumber": 0, "name": "Specials"},
                    {"seasonNumber": 1, "name": "1"},
                    {"seasonNumber": 2, "name": "2"},
                ],
                "mediaInfo": {"status": 1, "seasons": [{"seasonNumber": 1, "status": 5}]},
            })
        if method == "POST" and url.endswith("/api/v1/request"):
            self.requests.append((headers.get("X-API-User"), body))
            return FakeResponse(201, {"id": 1, "status": 2})
        if "/Sessions/" in url or url.endswith("/PlaybackInfo"):
            return FakeResponse(200, {"forwarded": True})
        return FakeResponse(404, {"message": url})


@pytest.fixture
def gate_file(tmp_path):
    path = tmp_path / "seerr-gate.yml"
    path.write_text("# seerr-disk-gate state=open\n")
    return path


def run(coro):
    return asyncio.run(coro)


async def open_client(gate_file, tmp_path):
    session = FakeSession()
    settings = {
        "jellyfin": "http://jellyfin",
        "seerr": "http://seerr",
        "seerr_key": "key",
        "gate": str(gate_file),
        "dry_run": False,
        "import_users": True,
        "cache": str(tmp_path / "cache"),
        "server_id": "srv",
    }
    app = build_app(settings, session)
    client = TestClient(TestServer(app))
    await client.start_server()
    client.session_fake = session
    client.settings = settings
    return client


async def open_meili_client(gate_file, tmp_path):
    client = await open_client(gate_file, tmp_path)
    client.settings.update({
        "meili_search": True,
        "meili": "http://meili",
        "meili_key": "meili-key",
        "meili_index": "jellyfin",
        "meili_limit": 800,
        "meili_type_limit": 20,
        "meili_strategy": "frequency",
        "meili_min_score": 50,
    })
    return client


AUTH = {"Authorization": 'MediaBrowser Token="good"'}


def test_ids_round_trip():
    assert ids.parse(MOVIE) == (ids.MOVIE, 0, 999001)
    assert ids.parse(EPISODE) == (ids.EPISODE, 2, 1399)
    assert ids.parse(SERIES_EPISODE) == (ids.EPISODE, 0, 1399)
    assert ids.parse("abc") is None
    assert ids.is_fake(ids.make(ids.MOVIE, 1))


def test_gate(tmp_path):
    path = tmp_path / "gate.yml"
    assert requests_open(path) is False
    path.write_text("# seerr-disk-gate state=closed\n")
    assert requests_open(path) is False
    path.write_text("# seerr-disk-gate state=open\n")
    assert requests_open(path) is True


def test_search_adds_missing_titles_only(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Items?searchTerm=missing&IncludeItemTypes=Movie&IncludeItemTypes=Series&IncludeItemTypes=BoxSet&Recursive=true",
                headers=AUTH,
            )
            assert resp.status == 200
            payload = await resp.json()
            names = [item["Name"] for item in payload["Items"]]
            assert names[0] == "Local"
            assert "Missing Movie" in names
            assert "Missing Show" in names
            assert "Owned" not in names
            assert payload["TotalRecordCount"] == 3
        finally:
            await client.close()
    run(body())


def test_search_percent_encodes_apostrophes(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Items?searchTerm=Please%20Don%27t&IncludeItemTypes=Movie&IncludeItemTypes=Series&Recursive=true",
                headers=AUTH,
            )
            assert resp.status == 200
            payload = await resp.json()
            names = [item["Name"] for item in payload["Items"]]
            assert "Missing Movie" in names
            search_urls = [url for method, url, *_ in client.session_fake.calls if "/api/v1/search?" in url]
            assert search_urls
            assert all("%27" in url for url in search_urls)
            assert all("'" not in url.split("?", 1)[-1] for url in search_urls)
        finally:
            await client.close()
    run(body())


def test_show_heavy_search_still_includes_a_movie(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Items?searchTerm=crowded&IncludeItemTypes=Movie&IncludeItemTypes=Series&Recursive=true",
                headers=AUTH,
            )
            names = [item["Name"] for item in (await resp.json())["Items"]]
            assert "Missing Movie" in names
            assert "Show 0" in names
        finally:
            await client.close()
    run(body())


def test_video_search_does_not_repeat_suggestions(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Items?searchTerm=missing&ExcludeItemTypes=Movie&ExcludeItemTypes=Episode"
                "&ExcludeItemTypes=TvChannel&MediaTypes=Video&Recursive=true",
                headers=AUTH,
            )
            payload = await resp.json()
            assert [item["Name"] for item in payload["Items"]] == ["Local"]
        finally:
            await client.close()
    run(body())


def test_stub_posters_are_portrait(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie = await (await client.get(f"/Items/{MOVIE}", headers=AUTH)).json()
            series = await (await client.get(f"/Items/{SERIES}", headers=AUTH)).json()
            assert movie["PrimaryImageAspectRatio"] == 2 / 3
            assert series["PrimaryImageAspectRatio"] == 2 / 3
        finally:
            await client.close()
    run(body())


def test_search_percent_encodes_spaces(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Items?searchTerm=missing%20movie&IncludeItemTypes=Movie&Recursive=true",
                headers=AUTH,
            )
            assert resp.status == 200
            payload = await resp.json()
            names = [item["Name"] for item in payload["Items"]]
            assert "Missing Movie" in names
            search_urls = [url for method, url, *_ in client.session_fake.calls if "/api/v1/search?" in url]
            assert search_urls
            assert all("query=missing%20movie" in url for url in search_urls)
            assert all("+" not in url.split("?", 1)[-1] for url in search_urls)
        finally:
            await client.close()
    run(body())


def test_meili_search_joins_library_ids_and_seerr_stubs(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Items?searchTerm=missing&IncludeItemTypes=Movie&IncludeItemTypes=Series&Recursive=true&Limit=24",
                headers=AUTH,
            )
            assert resp.status == 200
            payload = await resp.json()
            names = [item["Name"] for item in payload["Items"]]
            assert names[0] == "Local"
            assert "Missing Movie" in names
            assert "Missing Show" in names
            jelly = [url for method, url, *_ in client.session_fake.calls if "jellyfin" in url]
            assert jelly
            assert all("searchTerm=" not in url and "SearchTerm=" not in url for url in jelly)
            assert any("ids=" in url for url in jelly)
            meili_calls = [call for call in client.session_fake.calls if call[1].endswith("/indexes/jellyfin/search")]
            assert meili_calls
            assert meili_calls[0][3]["q"] == "missing"
            assert all(call[3]["limit"] == 20 for call in meili_calls)
            assert any('itemType = "Movie"' in call[3]["filter"] for call in meili_calls)
            assert any('itemType = "Series"' in call[3]["filter"] for call in meili_calls)
            assert any("/api/v1/search?" in url for method, url, *_ in client.session_fake.calls)
        finally:
            await client.close()
    run(body())


def test_meili_person_and_episode_searches_stay_in_the_library(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            persons = await client.get("/Persons?searchTerm=missing&Limit=12&userId=user-1", headers=AUTH)
            person_payload = await persons.json()
            assert [item["Name"] for item in person_payload["Items"]] == ["Local Person"]
            episodes = await client.get(
                "/Users/user-1/Items?searchTerm=missing&IncludeItemTypes=Episode&Recursive=true",
                headers=AUTH,
            )
            episode_payload = await episodes.json()
            assert [item["Name"] for item in episode_payload["Items"]] == ["Local Episode"]
            assert "Missing Movie" not in [item["Name"] for item in episode_payload["Items"]]
            filters = [
                call[3]["filter"]
                for call in client.session_fake.calls
                if call[1].endswith("/indexes/jellyfin/search")
            ]
            assert 'itemType = "Person"' in filters
            assert 'itemType = "Episode"' in filters
            assert not any("/api/v1/search?" in url for method, url, *_ in client.session_fake.calls)
            jelly = [url for method, url, *_ in client.session_fake.calls if "jellyfin" in url and "/Items" in url]
            assert jelly
            assert all("searchTerm=" not in url for url in jelly)
        finally:
            await client.close()
    run(body())


def test_meili_mixed_search_caps_each_item_type(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            hits = []
            for n in range(40):
                movie_id = f"{n:032x}"
                episode_id = f"{n + 100:032x}"
                hits.append({"id": movie_id, "itemType": "Movie", "_rankingScore": 0.9})
                hits.append({"id": episode_id, "itemType": "Episode", "_rankingScore": 0.8})
                client.session_fake.by_id[movie_id] = {
                    "Id": movie_id, "Name": f"Movie {n}", "Type": "Movie",
                    "ProviderIds": {}, "ServerId": "srv",
                }
                client.session_fake.by_id[episode_id] = {
                    "Id": episode_id, "Name": f"Episode {n}", "Type": "Episode",
                    "ProviderIds": {}, "ServerId": "srv",
                }
            client.session_fake.meili_hits = hits
            resp = await client.get(
                "/Items?searchTerm=family&IncludeItemTypes=Movie&IncludeItemTypes=Episode&Limit=800",
                headers=AUTH,
            )
            payload = await resp.json()
            library = [item for item in payload["Items"] if not item["Id"].startswith("a11e5ee7")]
            types = [item["Type"] for item in library]
            assert types.count("Movie") == 20
            assert types.count("Episode") == 20
            hydrated = [
                url for method, url, *_ in client.session_fake.calls
                if "jellyfin" in url and "ids=" in url
            ]
            assert hydrated
            assert all(url.lower().count("%2c") + url.lower().count(",") < 60 for url in hydrated)
        finally:
            await client.close()
    run(body())


def test_meili_people_search_asks_for_twenty(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            resp = await client.get(
                "/Persons?searchTerm=Man&Limit=100&userId=user-1",
                headers=AUTH,
            )
            assert resp.status == 200
            meili_calls = [
                call for call in client.session_fake.calls
                if call[1].endswith("/indexes/jellyfin/search")
            ]
            assert meili_calls
            assert meili_calls[0][3]["limit"] == 20
            assert 'itemType = "Person"' in meili_calls[0][3]["filter"]
            assert not any(url.endswith("/Users/Me") for method, url, *_ in client.session_fake.calls)
        finally:
            await client.close()
    run(body())


def test_seerr_show_stubs_follow_library_shows_when_movies_fill_the_first_hits(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            hits = []
            for n in range(10):
                movie_id = f"{n + 1:032x}"
                hits.append({"id": movie_id, "itemType": "Movie", "_rankingScore": 1 - n / 100})
                client.session_fake.by_id[movie_id] = {
                    "Id": movie_id, "Name": f"Library Movie {n}", "Type": "Movie",
                    "ProviderIds": {}, "ServerId": "srv",
                }
            series_id = f"{99:032x}"
            hits.append({"id": series_id, "itemType": "Series", "_rankingScore": 0.5})
            client.session_fake.by_id[series_id] = {
                "Id": series_id, "Name": "Library Show", "Type": "Series",
                "ProviderIds": {}, "ServerId": "srv",
            }
            client.session_fake.meili_hits = hits
            resp = await client.get(
                "/Items?searchTerm=missing&IncludeItemTypes=Movie&IncludeItemTypes=Series&Recursive=true&Limit=20",
                headers=AUTH,
            )
            items = (await resp.json())["Items"]
            shows = [item["Name"] for item in items if item["Type"] == "Series"]
            movies = [item["Name"] for item in items if item["Type"] == "Movie"]
            assert shows[0] == "Library Show"
            assert "Missing Show" in shows[1:]
            assert movies[:10] == [f"Library Movie {n}" for n in range(10)]
            assert "Missing Movie" in movies[10:]
        finally:
            await client.close()
    run(body())


def test_seerr_stubs_are_inserted_after_ten_library_hits(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            hits = []
            for n in range(12):
                movie_id = f"{n + 1:032x}"
                hits.append({"id": movie_id, "itemType": "Movie", "_rankingScore": 1 - n / 100})
                client.session_fake.by_id[movie_id] = {
                    "Id": movie_id, "Name": f"Library {n}", "Type": "Movie",
                    "ProviderIds": {}, "ServerId": "srv",
                }
            client.session_fake.meili_hits = hits
            resp = await client.get(
                "/Items?searchTerm=missing&IncludeItemTypes=Movie&Recursive=true&Limit=20",
                headers=AUTH,
            )
            names = [item["Name"] for item in (await resp.json())["Items"]]
            assert names[:10] == [f"Library {n}" for n in range(10)]
            assert "Missing Movie" in names[10:12]
            assert names[-2:] == ["Library 10", "Library 11"]
        finally:
            await client.close()
    run(body())


def test_meili_search_keeps_hit_order(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            client.session_fake.meili_hits = [
                {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "itemType": "Movie", "_rankingScore": 0.9},
                {"id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "itemType": "Episode", "_rankingScore": 0.8},
            ]
            resp = await client.get(
                "/Items?searchTerm=local&IncludeItemTypes=Movie&IncludeItemTypes=Episode&Limit=5",
                headers=AUTH,
            )
            payload = await resp.json()
            assert [item["Name"] for item in payload["Items"][:2]] == ["Local", "Local Episode"]
        finally:
            await client.close()
    run(body())


def test_meili_failure_falls_back_to_jellyfin_search(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            client.session_fake.meili_status = 500
            resp = await client.get(
                "/Items?searchTerm=missing&IncludeItemTypes=Movie&Recursive=true",
                headers=AUTH,
            )
            payload = await resp.json()
            names = [item["Name"] for item in payload["Items"]]
            assert names[0] == "Local"
            assert "Missing Movie" in names
            assert any("searchTerm=missing" in url for method, url, *_ in client.session_fake.calls)
        finally:
            await client.close()
    run(body())


def test_search_hints_use_meili_ids(gate_file, tmp_path):
    async def body():
        client = await open_meili_client(gate_file, tmp_path)
        try:
            resp = await client.get("/Search/Hints?searchTerm=missing&userId=user-1&Limit=5", headers=AUTH)
            payload = await resp.json()
            assert payload["SearchHints"][0]["Name"] == "Local"
            assert payload["SearchHints"][2]["PrimaryImageTag"] == "tag"
            assert "Items" not in payload
        finally:
            await client.close()
    run(body())


def test_episode_search_is_untouched(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get("/Items?searchTerm=missing&IncludeItemTypes=Episode", headers=AUTH)
            payload = await resp.json()
            assert [item["Name"] for item in payload["Items"]] == ["Local"]
        finally:
            await client.close()
    run(body())


def test_seerr_down_returns_library_results(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            client.session_fake.search_status = 500
            resp = await client.get("/Items?searchTerm=missing&IncludeItemTypes=Movie", headers=AUTH)
            payload = await resp.json()
            assert [item["Name"] for item in payload["Items"]] == ["Local"]
        finally:
            await client.close()
    run(body())


def test_series_lists_seasons_without_specials(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(f"/Shows/{SERIES}/Seasons", headers=AUTH)
            payload = await resp.json()
            assert [item["IndexNumber"] for item in payload["Items"]] == [1, 2]
            assert [item["Name"] for item in payload["Items"]] == ["Season 1", "Season 2"]
            assert payload["Items"][0]["Overview"].startswith("Season 1 is already in the library.")
            assert payload["Items"][1]["Overview"].startswith("Press Play to Request Season 2.")
        finally:
            await client.close()
    run(body())


def test_episode_list_has_one_playable_item(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            bare = await client.get(f"/Shows/{SERIES}/Episodes", headers=AUTH)
            series_items = (await bare.json())["Items"]
            assert len(series_items) == 1
            assert series_items[0]["Id"] == SERIES_EPISODE
            assert series_items[0]["Name"] == "Request Series"
            resp = await client.get(f"/Shows/{SERIES}/Episodes?seasonId={SEASON}", headers=AUTH)
            items = (await resp.json())["Items"]
            assert len(items) == 1
            assert items[0]["Id"] == EPISODE
            assert items[0]["Name"] == "Request Season 2"
            started = await client.get(
                f"/Shows/{SERIES}/Episodes?startItemId={EPISODE}",
                headers=AUTH,
            )
            started_items = (await started.json())["Items"]
            assert [item["Id"] for item in started_items] == [EPISODE]
        finally:
            await client.close()
    run(body())


def test_playback_info_does_not_request(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.post(f"/Items/{MOVIE}/PlaybackInfo", headers=AUTH)
            assert resp.status == 200
            payload = await resp.json()
            source = payload["MediaSources"][0]
            assert source["Container"] == "mp4"
            assert source["MediaStreams"][0]["Profile"] == "Baseline"
            assert source["RunTimeTicks"] == 30 * 10_000_000
            assert source["MediaStreams"][0]["Width"] == 1920
            assert source["MediaStreams"][0]["Height"] == 1080
            # Jellyfin for Android rejects PlaybackInfo when these are absent.
            for key in (
                "ReadAtNativeFramerate", "IgnoreDts", "IgnoreIndex", "GenPtsInput",
                "IsInfiniteStream", "RequiresOpening", "RequiresClosing",
                "RequiresLooping", "SupportsProbing", "HasSegments",
            ):
                assert source[key] is False
            assert source["TranscodingSubProtocol"] == "http"
            assert source["ETag"]
            for stream in source["MediaStreams"]:
                for key in (
                    "IsInterlaced", "IsForced", "IsHearingImpaired", "IsOriginal",
                    "IsExternal", "IsTextSubtitleStream", "SupportsExternalStream",
                ):
                    assert stream[key] is False
                assert stream["IsDefault"] is True
            assert client.session_fake.requests == []
        finally:
            await client.close()
    run(body())


def test_playback_info_uses_vp9_when_the_client_cannot_play_h264(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.post(
                f"/Items/{MOVIE}/PlaybackInfo",
                headers=AUTH,
                json={
                    "DeviceProfile": {
                        "DirectPlayProfiles": [
                            {
                                "Type": "Video",
                                "Container": "webm",
                                "VideoCodec": "vp8,vp9",
                                "AudioCodec": "opus,vorbis",
                            }
                        ]
                    }
                },
            )
            assert resp.status == 200
            source = (await resp.json())["MediaSources"][0]
            assert source["Container"] == "webm"
            assert source["MediaStreams"][0]["Codec"] == "vp9"
            assert source["Path"].endswith(".webm")
            video = await client.get(f"/Videos/{MOVIE}/stream.webm", headers=AUTH)
            assert video.status == 200
            assert video.headers["Content-Type"] == "video/webm"
            assert len(await video.read()) > 100
            assert client.session_fake.requests[-1][1] == {"mediaType": "movie", "mediaId": 999001}
        finally:
            await client.close()
    run(body())


def test_android_tv_stream_uses_playback_ticket(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            # Android TV authenticates PlaybackInfo, then fetches the stream
            # with neither Authorization nor api_key. The player copies the
            # PlaybackInfo ETag into the stream URL as tag.
            dashed = f"{MOVIE[:8]}-{MOVIE[8:12]}-{MOVIE[12:16]}-{MOVIE[16:20]}-{MOVIE[20:]}"
            playback = await client.post(f"/Items/{dashed}/PlaybackInfo", headers=AUTH, json={})
            assert playback.status == 200
            ticket = (await playback.json())["MediaSources"][0]["ETag"]
            bare = await client.get(
                f"/Videos/{dashed}/stream?container=mp4&static=true&mediaSourceId={MOVIE}",
            )
            assert bare.status == 200
            assert client.session_fake.requests == []
            android = await client.get(
                f"/Videos/{dashed}/stream?container=mp4&static=true&mediaSourceId={MOVIE}&tag={ticket}",
            )
            assert android.status == 200
            assert android.headers["Content-Type"] == "video/mp4"
            assert len(await android.read()) > 100
            assert client.session_fake.requests[-1][1] == {"mediaType": "movie", "mediaId": 999001}
            other = await client.get(
                f"/Videos/{EPISODE}/stream?static=true&tag={ticket}",
            )
            assert other.status == 200
            assert len(client.session_fake.requests) == 1
        finally:
            await client.close()
    run(body())


def test_play_requests_once(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            # The Android player direct-plays Protocol File as /stream?static=true.
            dashed = f"{MOVIE[:8]}-{MOVIE[8:12]}-{MOVIE[12:16]}-{MOVIE[16:20]}-{MOVIE[20:]}"
            android = await client.get(
                f"/Videos/{dashed}/stream?static=true&mediaSourceId={MOVIE}",
                headers=AUTH,
            )
            assert android.status == 200
            assert android.headers["Content-Type"] == "video/mp4"
            assert len(await android.read()) > 100
            first = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert first.status == 200
            assert first.headers["Content-Type"] == "video/mp4"
            data = await first.read()
            assert len(data) > 100
            second = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers={**AUTH, "Range": "bytes=0-10"})
            assert second.status == 206
            assert len(client.session_fake.requests) == 1
            assert client.session_fake.requests[0][1] == {"mediaType": "movie", "mediaId": 999001}
        finally:
            await client.close()
    run(body())


def test_play_season_requests_that_season(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(f"/Videos/{EPISODE}/stream", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests[-1][1] == {"mediaType": "tv", "mediaId": 1399, "seasons": [2]}
        finally:
            await client.close()
    run(body())


def test_closed_gate_sends_nothing(gate_file, tmp_path, monkeypatch):
    seen = []
    original = render.video_path

    def capture(cache, title, lines, art, fmt="mp4"):
        seen.append((title, list(lines)))
        return original(cache, title, lines, art, fmt)

    monkeypatch.setattr(render, "video_path", capture)

    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            gate_file.write_text("# seerr-disk-gate state=closed\n")
            resp = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests == []
            assert client.session_fake.import_calls == 0
            assert seen[0][1] == [render.SERVER_FULL]
        finally:
            await client.close()
    run(body())


def test_closed_gate_frame_is_centered_without_a_title():
    image = render.closed_frame_image()
    assert image.size == render.VIDEO
    assert image.getpixel((40, 40)) == render.CLOSED_BG
    hero = image.getpixel((render.VIDEO[0] // 2, 420))
    assert hero != render.CLOSED_BG


def test_requested_play_shows_seerr_status_without_a_linked_user(gate_file, tmp_path, monkeypatch):
    seen = []
    original = render.video_path

    def capture(cache, title, lines, art, fmt="mp4"):
        seen.append(list(lines))
        return original(cache, title, lines, art, fmt)

    monkeypatch.setattr(render, "video_path", capture)

    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            client.app["shim"].settings["import_users"] = False
            client.session_fake.users.clear()
            movie_id = ids.make(ids.MOVIE, 999002)
            resp = await client.get(f"/Videos/{movie_id}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests == []
            assert client.session_fake.import_calls == 0
            assert seen
            assert seen[-1][0] == "Coming soon! This movie was requested on December 23, 2026."
            assert seen[-1][1] == "The request is waiting for approval."

            season = await client.get(
                f"/Videos/{ids.make(ids.EPISODE, 30474, 3)}/stream.mp4",
                headers=AUTH,
            )
            assert season.status == 200
            assert client.session_fake.requests == []
            assert seen[-1][0] == "Coming soon! Season 3 was requested on December 23, 2026."
            assert seen[-1][1] == "Waiting for the download to start."
        finally:
            await client.close()
    run(body())


def test_unlinked_user_still_gets_the_status_video(gate_file, tmp_path, monkeypatch):
    seen = []
    original = render.video_path

    def capture(cache, title, lines, art, fmt="mp4"):
        seen.append(list(lines))
        return original(cache, title, lines, art, fmt)

    monkeypatch.setattr(render, "video_path", capture)

    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            client.app["shim"].settings["import_users"] = False
            client.session_fake.users.clear()
            resp = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "video/mp4"
            assert len(await resp.read()) > 100
            assert client.session_fake.import_calls == 0
            assert client.session_fake.requests == []
            assert seen[-1] == ["Sorry, the request didn't go through. Try again later."]
        finally:
            await client.close()
    run(body())


def test_successful_request_thanks_the_viewer(gate_file, tmp_path, monkeypatch):
    seen = []
    original = render.video_path

    def capture(cache, title, lines, art, fmt="mp4"):
        seen.append(list(lines))
        return original(cache, title, lines, art, fmt)

    monkeypatch.setattr(render, "video_path", capture)

    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert movie.status == 200
            assert seen[-1] == [
                "Thanks for requesting the movie! The download will start soon.",
                "Check back later for status updates",
            ]
            show = await client.get(f"/Videos/{EPISODE}/stream.mp4", headers=AUTH)
            assert show.status == 200
            assert seen[-1] == [
                "Thanks for requesting the show! The download will start soon.",
                "Check back later for status updates",
            ]
        finally:
            await client.close()
    run(body())


def test_missing_user_is_imported_once(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            client.session_fake.users.clear()
            await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert client.session_fake.import_calls == 1
            assert len(client.session_fake.requests) == 1
            assert client.session_fake.requests[0][0] == "9"
        finally:
            await client.close()
    run(body())


def test_dry_run_sends_nothing(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            client.app["shim"].settings["dry_run"] = True
            resp = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests == []
        finally:
            await client.close()
    run(body())


def test_ancestors_returns_a_list(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(f"/Items/{MOVIE}/Ancestors", headers=AUTH)
            assert resp.status == 200
            assert await resp.json() == []
            detail = await client.get(f"/Items/{MOVIE}", headers=AUTH)
            payload = await detail.json()
            assert payload["People"] == []
            assert payload["MediaSources"][0]["Container"] == "mp4"
            series = await client.get(f"/Items/{SERIES}", headers=AUTH)
            assert "MediaSources" not in await series.json()
            theme = await client.get(f"/Items/{MOVIE}/ThemeMedia", headers=AUTH)
            theme_payload = await theme.json()
            assert theme_payload["OwnerId"] == MOVIE
            assert theme_payload["ThemeSongsResult"]["Items"] == []
        finally:
            await client.close()
    run(body())


def test_details_include_seerr_metadata(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie = await (await client.get(f"/Items/{MOVIE}", headers=AUTH)).json()
            assert movie["Taglines"] == ["Life's a pic-a-nic."]
            assert movie["OfficialRating"] == "PG"
            assert movie["CommunityRating"] == 5.6
            assert movie["CriticRating"] == 13
            assert movie["PremiereDate"].startswith("2010-12-17")
            assert movie["Tags"] == ["picnic", "bear"]
            assert movie["Genres"] == ["Comedy", "Animation"]
            assert [row["Name"] for row in movie["GenreItems"]] == ["Comedy", "Animation"]
            assert all(len(row["Id"]) == 32 for row in movie["GenreItems"])
            assert movie["Studios"][0]["Name"] == "Sunswept Entertainment"
            assert len(movie["Studios"][0]["Id"]) == 32
            assert movie["ProviderIds"]["Imdb"] == "tt1302067"
            assert movie["RunTimeTicks"] == 80 * 60 * 10_000_000
            assert movie["MediaSources"][0]["RunTimeTicks"] == 30 * 10_000_000
            assert movie["MediaSources"][0]["MediaStreams"][0]["Width"] == 1920
            assert movie["MediaSources"][0]["MediaStreams"][0]["Height"] == 1080
            names = [row["Name"] for row in movie["ExternalUrls"]]
            assert names == ["IMDb", "TheMovieDb", "Rotten Tomatoes", "Homepage"]
            series = await (await client.get(f"/Items/{SERIES}", headers=AUTH)).json()
            assert series["Taglines"] == ["Winter is coming."]
            assert series["OfficialRating"] == "18+"
            assert series["CriticRating"] == 89
            assert series["PremiereDate"].startswith("2011-04-17")
            assert series["Tags"] == ["dragon"]
            assert series["ProviderIds"]["Tvdb"] == "121361"
            assert [row["Name"] for row in series["ExternalUrls"]] == [
                "IMDb", "TheMovieDb", "TheTVDB", "Rotten Tomatoes", "Homepage",
            ]
            before = len(client.session_fake.calls)
            search = await client.get(
                "/Items?searchTerm=missing&IncludeItemTypes=Movie&Recursive=true",
                headers=AUTH,
            )
            assert search.status == 200
            assert not any("/ratings" in call[1] for call in client.session_fake.calls[before:])
            rating_calls = [call[1] for call in client.session_fake.calls if "/ratings" in call[1]]
            assert any(url.endswith("/movie/999001/ratingscombined") for url in rating_calls)
            assert any(url.endswith("/tv/1399/ratings") for url in rating_calls)
        finally:
            await client.close()
    run(body())


def test_missing_title_overview_asks_to_press_play(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie = await (await client.get(f"/Items/{MOVIE}", headers=AUTH)).json()
            series = await (await client.get(f"/Items/{SERIES}", headers=AUTH)).json()
            assert movie["Overview"].startswith(
                "This movie is not in the library yet. Press Play to request it."
            )
            assert "A missing movie." in movie["Overview"]
            assert series["Overview"].startswith(
                "This show is not in the library yet. Press Play to request the entire series."
            )
            assert "A missing show." in series["Overview"]
            poster = await client.get(f"/Items/{MOVIE}/Images/Primary", headers=AUTH)
            assert poster.status == 200
            assert poster.headers["Content-Type"] == "image/jpeg"
        finally:
            await client.close()
    run(body())


def test_requested_movie_says_coming_soon(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie_id = ids.make(ids.MOVIE, 999002)
            movie = await (await client.get(f"/Items/{movie_id}", headers=AUTH)).json()
            assert movie["Overview"].startswith(
                "This movie is coming soon! It was requested on December 23, 2026. The request is waiting for approval."
            )
        finally:
            await client.close()
    run(body())


def test_processing_movie_shows_download_progress(gate_file, tmp_path, monkeypatch):
    seen = []
    original = render.video_path

    def capture(cache, title, lines, art, fmt="mp4"):
        seen.append(list(lines))
        return original(cache, title, lines, art, fmt)

    monkeypatch.setattr(render, "video_path", capture)

    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie_id = ids.make(ids.MOVIE, 999003)
            movie = await (await client.get(f"/Items/{movie_id}", headers=AUTH)).json()
            assert movie["Overview"].startswith(
                "This movie is coming soon! It was requested on December 23, 2026."
            )
            assert "Download paused at 41%." in movie["Overview"]
            assert "being processed" not in movie["Overview"]
            resp = await client.get(f"/Videos/{movie_id}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests == []
            assert seen[-1][0] == "Coming soon! This movie was requested on December 23, 2026."
            assert seen[-1][1] == "Download paused at 41%."
            movie_id = ids.make(ids.MOVIE, 999004)
            movie = await (await client.get(f"/Items/{movie_id}", headers=AUTH)).json()
            assert "Download is 58% complete." in movie["Overview"]
            assert "Download downloading" not in movie["Overview"]
            resp = await client.get(f"/Videos/{movie_id}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert seen[-1][1] == "Download is 58% complete."
        finally:
            await client.close()
    run(body())


def test_next_up_for_a_stub_series_is_empty(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(f"/Shows/NextUp?SeriesId={SERIES}", headers=AUTH)
            assert resp.status == 200
            assert (await resp.json())["Items"] == []
            upcoming = await client.get(f"/Shows/Upcoming?parentId={SERIES}", headers=AUTH)
            assert upcoming.status == 200
            assert (await upcoming.json())["Items"] == []
        finally:
            await client.close()
    run(body())


def test_series_play_requests_remaining_seasons(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(f"/Videos/{SERIES_EPISODE}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests[-1][1] == {
                "mediaType": "tv", "mediaId": 1399, "seasons": [2],
            }
        finally:
            await client.close()
    run(body())


def test_partial_show_keeps_season_state_separate(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            series = await (await client.get(f"/Items/{PARTIAL}", headers=AUTH)).json()
            assert series["Overview"].startswith(
                "This show is not in the library yet. Press Play to request the entire series."
            )
            seasons = await (await client.get(f"/Shows/{PARTIAL}/Seasons", headers=AUTH)).json()
            by_number = {item["IndexNumber"]: item for item in seasons["Items"]}
            assert by_number[2]["Name"] == "Season 2"
            assert by_number[2]["Overview"].startswith("Press Play to Request Season 2.")
            assert by_number[3]["Name"] == "Season 3"
            assert by_number[3]["Overview"].startswith(
                "Season 3 is coming soon! It was requested on December 23, 2026."
            )
            resp = await client.get(f"/Videos/{ids.make(ids.EPISODE, 30474, 2)}/stream", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests[-1][1] == {
                "mediaType": "tv", "mediaId": 30474, "seasons": [2],
            }
            series_play = await client.get(f"/Videos/{PARTIAL}/stream.mp4", headers=AUTH)
            assert series_play.status == 200
            assert client.session_fake.requests[-1][1] == {
                "mediaType": "tv", "mediaId": 30474, "seasons": [2],
            }
        finally:
            await client.close()
    run(body())


def _assert_no_nulls(value, path="$"):
    if value is None:
        raise AssertionError(f"null at {path}")
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_nulls(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_nulls(item, f"{path}[{index}]")


def _assert_named_ids(rows, path):
    for index, row in enumerate(rows):
        assert row.get("Name"), f"{path}[{index}] missing Name"
        assert isinstance(row.get("Id"), str) and len(row["Id"]) == 32, f"{path}[{index}] missing Id"


SOURCE_FLAGS = (
    "IsRemote", "ReadAtNativeFramerate", "IgnoreDts", "IgnoreIndex", "GenPtsInput",
    "SupportsTranscoding", "SupportsDirectStream", "SupportsDirectPlay",
    "IsInfiniteStream", "RequiresOpening", "RequiresClosing", "RequiresLooping",
    "SupportsProbing", "HasSegments",
)
STREAM_FLAGS = (
    "IsInterlaced", "IsDefault", "IsForced", "IsHearingImpaired", "IsOriginal",
    "IsExternal", "IsTextSubtitleStream", "SupportsExternalStream",
)


def _assert_playable(item):
    assert item["MediaType"] == "Video"
    assert item["PlayAccess"] == "Full"
    source = item["MediaSources"][0]
    assert source["Protocol"] == "File"
    assert source["Type"] == "Default"
    assert source["TranscodingSubProtocol"] == "http"
    for flag in SOURCE_FLAGS:
        assert isinstance(source[flag], bool), flag
    for stream in source["MediaStreams"]:
        assert stream["Type"] in {"Video", "Audio"}
        assert isinstance(stream["Index"], int)
        for flag in STREAM_FLAGS:
            assert isinstance(stream[flag], bool), flag


def test_stub_responses_match_client_contracts(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            movie = await (await client.get(f"/Items/{MOVIE}", headers=AUTH)).json()
            series = await (await client.get(f"/Items/{SERIES}", headers=AUTH)).json()
            seasons = await (await client.get(f"/Shows/{SERIES}/Seasons", headers=AUTH)).json()
            episodes = await (await client.get(
                f"/Shows/{SERIES}/Episodes?seasonId={SEASON}", headers=AUTH,
            )).json()
            playback = await (await client.post(
                f"/Items/{MOVIE}/PlaybackInfo", headers=AUTH, json={},
            )).json()
            for payload in (movie, series, seasons, episodes, playback):
                _assert_no_nulls(payload)
            for item in (movie, series, seasons["Items"][0], episodes["Items"][0]):
                assert item["Id"] and item["Name"] and item["Type"]
                assert item["UserData"]["ItemId"] == item["Id"]
                assert item["UserData"]["Key"]
                _assert_named_ids(item["GenreItems"], "GenreItems")
                _assert_named_ids(item["Studios"], "Studios")
            assert movie["MediaType"] == "Video"
            assert series["MediaType"] == "Unknown"
            assert seasons["Items"][0]["MediaType"] == "Unknown"
            for envelope in (seasons, episodes):
                assert envelope["StartIndex"] == 0
                assert envelope["TotalRecordCount"] == len(envelope["Items"])
            _assert_playable(movie)
            _assert_playable(episodes["Items"][0])
            assert playback["MediaSources"]
            assert playback["PlaySessionId"]
            _assert_playable({
                "MediaType": "Video",
                "PlayAccess": "Full",
                "MediaSources": playback["MediaSources"],
            })
            similar = await (await client.get(f"/Items/{SERIES}/Similar", headers=AUTH)).json()
            assert similar == {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
        finally:
            await client.close()
    run(body())

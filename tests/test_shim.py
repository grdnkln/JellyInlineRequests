import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from jellyinline import ids
from jellyinline.app import build_app
from jellyinline.gate import requests_open


MOVIE = ids.make(ids.MOVIE, 999001)
SERIES = ids.make(ids.SERIES, 1399)
SEASON = ids.make(ids.SEASON, 1399, 2)
EPISODE = ids.make(ids.EPISODE, 1399, 2)
OTHER_EPISODE = ids.make(ids.EPISODE, 1399, 3)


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

    def request(self, method, url, headers=None, data=None, json=None, timeout=None, allow_redirects=False):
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
        if "/Items?" in url or url.endswith("/Items") or "/Items?" in url or "searchTerm=" in url or "SearchTerm=" in url:
            if "ids=" in url:
                return FakeResponse(200, {"Items": [], "TotalRecordCount": 0})
            return FakeResponse(200, self.library)
        if url.endswith("/System/Info/Public"):
            return FakeResponse(200, {"Id": "srv"})
        if "/api/v1/search?" in url:
            if self.search_status != 200:
                return FakeResponse(self.search_status, {"message": "down"})
            # Seerr rejects '+' used as a space in the query string.
            if "+" in url.split("?", 1)[-1]:
                return FakeResponse(400, {"message": "Parameter 'query' must be url encoded."})
            return FakeResponse(200, {"results": [
                {"id": 603, "mediaType": "movie", "title": "Owned", "mediaInfo": {"status": 5}, "posterPath": None},
                {"id": 999001, "mediaType": "movie", "title": "Missing Movie", "posterPath": None},
                {"id": 1399, "mediaType": "tv", "name": "Missing Show", "posterPath": None},
                {"id": 5, "mediaType": "person", "name": "Someone"},
            ]})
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
        if "/api/v1/movie/" in url:
            tmdb = int(url.rsplit("/", 1)[-1])
            status = 5 if tmdb == 603 else None
            info = {"status": status} if status else None
            overview = "A missing movie."
            requests = []
            if tmdb == 999002:
                status = 2
                requests = [{"status": 1}]
            if status:
                info = {"status": status, "requests": requests}
            return FakeResponse(200, {
                "id": tmdb,
                "title": "Missing Movie",
                "overview": overview,
                "mediaInfo": info,
                "posterPath": None,
            })
        if "/api/v1/tv/" in url and "/season/" not in url:
            return FakeResponse(200, {
                "id": 1399,
                "name": "Missing Show",
                "overview": "A missing show.",
                "posterPath": None,
                "seasons": [
                    {"seasonNumber": 0, "name": "Specials"},
                    {"seasonNumber": 1, "name": "Season 1"},
                    {"seasonNumber": 2, "name": "Season 2"},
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
        "cache": str(tmp_path / "cache"),
        "server_id": "srv",
    }
    app = build_app(settings, session)
    client = TestClient(TestServer(app))
    await client.start_server()
    client.session_fake = session
    client.settings = settings
    return client


AUTH = {"Authorization": 'MediaBrowser Token="good"'}


def test_ids_round_trip():
    assert ids.parse(MOVIE) == (ids.MOVIE, 0, 999001)
    assert ids.parse(EPISODE) == (ids.EPISODE, 2, 1399)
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
        finally:
            await client.close()
    run(body())


def test_episode_list_has_one_playable_item(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            bare = await client.get(f"/Shows/{SERIES}/Episodes", headers=AUTH)
            assert (await bare.json())["Items"] == []
            resp = await client.get(f"/Shows/{SERIES}/Episodes?seasonId={SEASON}", headers=AUTH)
            items = (await resp.json())["Items"]
            assert len(items) == 1
            assert items[0]["Id"] == EPISODE
            assert items[0]["Name"] == "Request Season 2"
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
            assert payload["MediaSources"][0]["Container"] == "mp4"
            assert client.session_fake.requests == []
        finally:
            await client.close()
    run(body())


def test_play_requests_once(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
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


def test_closed_gate_sends_nothing(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            gate_file.write_text("# seerr-disk-gate state=closed\n")
            resp = await client.get(f"/Videos/{MOVIE}/stream.mp4", headers=AUTH)
            assert resp.status == 200
            assert client.session_fake.requests == []
            assert client.session_fake.import_calls == 0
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
                "This show is not in the library yet. Press Play to request it."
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
                "This movie is not available yet but it has been requested and is coming soon!"
            )
            assert "waiting for approval" in movie["Overview"]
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
        finally:
            await client.close()
    run(body())


def test_series_play_is_rejected(gate_file, tmp_path):
    async def body():
        client = await open_client(gate_file, tmp_path)
        try:
            resp = await client.get(f"/Videos/{SERIES}/stream.mp4", headers=AUTH)
            assert resp.status == 404
            assert client.session_fake.requests == []
        finally:
            await client.close()
    run(body())

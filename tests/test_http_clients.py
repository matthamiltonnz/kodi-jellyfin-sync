"""End-to-end tests of the HTTP clients against a local mock server."""
from __future__ import annotations

import json
import threading
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from src import jellyfin_client
from src.config import Config
from src.jellyfin_client import JellyfinClient, JellyfinError, JellyfinNotFoundError
from src.kodi_client import KodiClient, KodiError, KodiUnavailable
from src.main import SyncService
from src.state_store import StateStore


class MockState:
    def __init__(self) -> None:
        self.kodi_movies: list[dict] = []
        self.kodi_episodes: list[dict] = []
        self.kodi_tvshows: list[dict] = []
        self.jellyfin_movies: list[dict] = []
        self.jellyfin_episodes: list[dict] = []
        self.jellyfin_series: list[dict] = []
        self.kodi_writes: list[dict] = []
        self.jellyfin_writes: list[tuple] = []
        self.legacy_routes_enabled = True
        self.modern_routes_enabled = True


class MockHandler(BaseHTTPRequestHandler):
    server_version = "MockMedia/1.0"

    @property
    def state(self) -> MockState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, *_args) -> None:  # keep the test output clean
        return

    # ------------------------------------------------------------- helpers
    def _send(self, status: int, payload=None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        return json.loads(self.rfile.read(length).decode())

    # ------------------------------------------------------------- routing
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        body = self._read_json()

        if parsed.path == "/jsonrpc":
            return self._handle_kodi(body or {})

        if (
            parsed.path.endswith("/UserData")
            or "/PlayedItems/" in parsed.path
            or "/UserPlayedItems/" in parsed.path
        ):
            if not self.state.legacy_routes_enabled and "/Users/" in parsed.path:
                return self._send(404, {"error": "not found"})
            if not self.state.modern_routes_enabled and "/Users/" not in parsed.path:
                return self._send(404, {"error": "not found"})
            self.state.jellyfin_writes.append(
                ("POST", parsed.path, parse_qs(parsed.query), body)
            )
            return self._send(204)

        return self._send(404, {"error": "unknown route"})

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if "/PlayedItems/" in parsed.path or "/UserPlayedItems/" in parsed.path:
            if not self.state.legacy_routes_enabled and "/Users/" in parsed.path:
                return self._send(404, {"error": "not found"})
            if not self.state.modern_routes_enabled and "/Users/" not in parsed.path:
                return self._send(404, {"error": "not found"})
            self.state.jellyfin_writes.append(("DELETE", parsed.path, {}, None))
            return self._send(204)
        return self._send(404, {"error": "unknown route"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path == "/Users":
            return self._send(200, [{"Name": "matt", "Id": "user-1"}])
        if parsed.path == "/Sessions":
            return self._send(200, [])
        if parsed.path.startswith("/Users/") and parsed.path.endswith("/Items"):
            item_type = (query.get("IncludeItemTypes") or [""])[0]
            if item_type == "Movie":
                items = self.state.jellyfin_movies
            elif item_type == "Episode":
                items = self.state.jellyfin_episodes
            else:
                items = self.state.jellyfin_series
            start = int((query.get("StartIndex") or ["0"])[0])
            limit = int((query.get("Limit") or ["500"])[0])
            page = items[start : start + limit]
            return self._send(200, {"Items": page, "TotalRecordCount": len(items)})
        return self._send(404, {"error": "unknown route"})

    def _handle_kodi(self, payload: dict) -> None:
        method = payload.get("method")
        params = payload.get("params") or {}
        result: dict | None = {}

        if method == "VideoLibrary.GetMovies":
            result = {"movies": self.state.kodi_movies}
        elif method == "VideoLibrary.GetTVShows":
            result = {"tvshows": self.state.kodi_tvshows}
        elif method == "VideoLibrary.GetEpisodes":
            result = {"episodes": self.state.kodi_episodes}
        elif method == "Player.GetActivePlayers":
            result = []
        elif method in (
            "VideoLibrary.SetMovieDetails",
            "VideoLibrary.SetEpisodeDetails",
            "VideoLibrary.Clean",
            "VideoLibrary.Scan",
        ):
            self.state.kodi_writes.append({"method": method, "params": params})
            result = "OK"
        else:
            return self._send(200, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}})

        return self._send(200, {"jsonrpc": "2.0", "id": payload.get("id", 1), "result": result})


class MockServerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.state = MockState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        server.state = self.state  # type: ignore[attr-defined]
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def make_config(self, **overrides) -> Config:
        defaults = dict(
            kodi_url=self.base,
            jellyfin_url=self.base,
            jellyfin_api_key="secret",
            jellyfin_user="matt",
            timezone="Pacific/Auckland",
            state_db_path=":memory:",
            poll_interval_sec=1,
        )
        defaults.update(overrides)
        return Config(**defaults)


class KodiClientHttpTests(MockServerTestCase):
    def test_library_reads_and_active_playback(self) -> None:
        self.state.kodi_movies = [{"movieid": 42, "title": "The Matrix", "playcount": 0}]
        client = KodiClient(self.base, timeout=5)

        self.assertEqual(client.get_movies()[0]["movieid"], 42)
        self.assertEqual(client.get_episodes(), [])
        self.assertEqual(client.get_active_playback(), [])

    def test_set_movie_details_sends_expected_params(self) -> None:
        client = KodiClient(self.base, timeout=5)
        client.set_movie_details(
            42,
            playcount=1,
            lastplayed="2026-12-29 17:00:00",
            resume={"position": 0, "total": 7200},
        )
        self.assertEqual(
            self.state.kodi_writes,
            [
                {
                    "method": "VideoLibrary.SetMovieDetails",
                    "params": {
                        "movieid": 42,
                        "playcount": 1,
                        "lastplayed": "2026-12-29 17:00:00",
                        "resume": {"position": 0, "total": 7200},
                    },
                }
            ],
        )

    def test_unknown_method_raises_kodi_error(self) -> None:
        client = KodiClient(self.base, timeout=5)
        with self.assertRaises(KodiError):
            client._rpc("VideoLibrary.DoesNotExist")

    def test_library_maintenance_commands(self) -> None:
        client = KodiClient(self.base, timeout=5)

        self.assertEqual(client.clean_video_library(), "OK")
        self.assertEqual(client.scan_video_library(), "OK")

        self.assertEqual(
            [write["method"] for write in self.state.kodi_writes],
            ["VideoLibrary.Clean", "VideoLibrary.Scan"],
        )
        self.assertEqual(self.state.kodi_writes[0]["params"], {"showdialogs": False})
        self.assertEqual(self.state.kodi_writes[1]["params"], {"showdialogs": False})

    def test_unreachable_kodi_raises_unavailable(self) -> None:
        client = KodiClient("http://127.0.0.1:1", timeout=2)
        with self.assertRaises(KodiUnavailable):
            client.get_movies()


class JellyfinClientHttpTests(MockServerTestCase):
    def test_user_lookup(self) -> None:
        client = JellyfinClient(self.base, "secret", timeout=5)
        self.assertEqual(client.get_user_id("MATT"), "user-1")
        with self.assertRaises(JellyfinError):
            client.get_user_id("nobody")

    def test_items_are_paged(self) -> None:
        self.state.jellyfin_movies = [
            {"Id": f"movie-{index}", "Name": f"Movie {index}", "ProviderIds": {"Tmdb": str(index)}}
            for index in range(7)
        ]
        client = JellyfinClient(self.base, "secret", timeout=5)
        with unittest.mock.patch.object(jellyfin_client, "PAGE_SIZE", 3):
            items = client.get_movies("user-1")
        self.assertEqual(len(items), 7)
        self.assertEqual(items[-1]["Id"], "movie-6")

    def test_mark_played_and_user_data_route(self) -> None:
        client = JellyfinClient(self.base, "secret", timeout=5)
        client.mark_played("user-1", "jf-1", "2026-12-29T04:00:00Z")
        client.update_user_data("user-1", "jf-1", played=True, position_ticks=0)
        client.mark_unplayed("user-1", "jf-1")

        methods = [(write[0], write[1]) for write in self.state.jellyfin_writes]
        self.assertEqual(
            methods,
            [
                ("POST", "/Users/user-1/PlayedItems/jf-1"),
                ("POST", "/Users/user-1/Items/jf-1/UserData"),
                ("DELETE", "/Users/user-1/PlayedItems/jf-1"),
            ],
        )
        self.assertEqual(
            self.state.jellyfin_writes[0][2], {"datePlayed": ["2026-12-29T04:00:00Z"]}
        )
        self.assertEqual(
            self.state.jellyfin_writes[1][3],
            {"Played": True, "PlaybackPositionTicks": 0},
        )

    def test_falls_back_to_modern_routes_when_legacy_is_missing(self) -> None:
        self.state.legacy_routes_enabled = False
        client = JellyfinClient(self.base, "secret", timeout=5)
        client.mark_played("user-1", "jf-1")
        client.update_user_data("user-1", "jf-1", played=False, position_ticks=10_000_000)

        paths = [write[1] for write in self.state.jellyfin_writes]
        self.assertEqual(paths, ["/UserPlayedItems/jf-1", "/UserItems/jf-1/UserData"])

    def test_404_on_every_route_surfaces_error(self) -> None:
        self.state.legacy_routes_enabled = False
        self.state.modern_routes_enabled = False
        client = JellyfinClient(self.base, "secret", timeout=5)
        with self.assertRaises(JellyfinNotFoundError):
            client.mark_unplayed("user-1", "jf-1")


class SyncCycleHttpTests(MockServerTestCase):
    def build_service(self, **overrides) -> SyncService:
        config = self.make_config(**overrides)
        service = SyncService(config, store=StateStore(":memory:"))
        self.addCleanup(service.close)
        return service

    def test_watched_on_kodi_is_marked_played_in_jellyfin(self) -> None:
        self.state.kodi_movies = [
            {
                "movieid": 42,
                "title": "The Matrix",
                "playcount": 1,
                "lastplayed": "2026-12-29 17:00:00",
                "resume": {"position": 0.0, "total": 0.0},
                "uniqueid": {"tmdb": "603"},
                "runtime": 136,
                "file": "nfs://nas/movies/The Matrix.mkv",
            }
        ]
        self.state.jellyfin_movies = [
            {
                "Id": "jf-603",
                "Name": "The Matrix",
                "ProviderIds": {"Tmdb": "603"},
                "RunTimeTicks": 81_600_000_000,
                "UserData": {"Played": False, "PlaybackPositionTicks": 0},
            }
        ]

        stats = self.build_service().run_cycle()

        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.pushed_to_jellyfin, 1)
        self.assertEqual(self.state.kodi_writes, [])
        writes = [(w[0], w[1]) for w in self.state.jellyfin_writes]
        self.assertEqual(
            writes,
            [
                ("POST", "/Users/user-1/PlayedItems/jf-603"),
                ("POST", "/Users/user-1/Items/jf-603/UserData"),
            ],
        )
        self.assertEqual(
            self.state.jellyfin_writes[0][2], {"datePlayed": ["2026-12-29T04:00:00Z"]}
        )

    def test_jellyfin_progress_is_written_to_kodi(self) -> None:
        self.state.kodi_movies = [
            {
                "movieid": 42,
                "title": "The Matrix",
                "playcount": 0,
                "lastplayed": "",
                "resume": {"position": 0.0, "total": 0.0},
                "uniqueid": {"tmdb": "603"},
                "runtime": 136,
                "file": "nfs://nas/movies/The Matrix.mkv",
            }
        ]
        self.state.jellyfin_movies = [
            {
                "Id": "jf-603",
                "Name": "The Matrix",
                "ProviderIds": {"Tmdb": "603"},
                "RunTimeTicks": 81_600_000_000,
                "UserData": {
                    "Played": False,
                    "PlaybackPositionTicks": 18_450_000_000,
                },
            }
        ]

        stats = self.build_service().run_cycle()

        self.assertEqual(stats.pushed_to_kodi, 1)
        self.assertEqual(self.state.jellyfin_writes, [])
        self.assertEqual(
            self.state.kodi_writes,
            [
                {
                    "method": "VideoLibrary.SetMovieDetails",
                    "params": {
                        "movieid": 42,
                        "playcount": 0,
                        "resume": {"position": 1845, "total": 8160},
                    },
                }
            ],
        )

    def test_episode_matched_by_show_provider_ids(self) -> None:
        self.state.kodi_tvshows = [
            {"tvshowid": 7, "title": "Game of Thrones", "uniqueid": {"tmdb": "1399"}}
        ]
        self.state.kodi_episodes = [
            {
                "episodeid": 501,
                "title": "Winter Is Coming",
                "playcount": 1,
                "lastplayed": "2026-12-28 20:00:00",
                "resume": {"position": 0.0, "total": 0.0},
                "uniqueid": {},
                "tvshowid": 7,
                "showtitle": "Game of Thrones",
                "season": 1,
                "episode": 1,
                "runtime": 62,
                "file": "nfs://nas/tv/Game of Thrones/S01E01.mkv",
            }
        ]
        self.state.jellyfin_series = [
            {"Id": "series-1", "Name": "Game of Thrones", "ProviderIds": {"Tmdb": "1399"}}
        ]
        self.state.jellyfin_episodes = [
            {
                "Id": "ep-1",
                "Name": "Winter Is Coming",
                "SeriesId": "series-1",
                "SeriesName": "Game of Thrones",
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "ProviderIds": {},
                "RunTimeTicks": 37_200_000_000,
                "UserData": {"Played": False, "PlaybackPositionTicks": 0},
            }
        ]

        stats = self.build_service().run_cycle()

        self.assertEqual(stats.matched, 1)
        self.assertEqual(stats.pushed_to_jellyfin, 1)
        paths = [w[1] for w in self.state.jellyfin_writes]
        self.assertEqual(
            paths,
            [
                "/Users/user-1/PlayedItems/ep-1",
                "/Users/user-1/Items/ep-1/UserData",
            ],
        )

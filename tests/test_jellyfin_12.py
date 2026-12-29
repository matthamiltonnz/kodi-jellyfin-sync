"""Tests against a Jellyfin 12.x-style API surface.

Jellyfin 12 moved most ``/Users/{userId}/...`` routes:

* listing: ``GET /Items?userId=...`` (was ``/Users/{userId}/Items``)
* played state: ``POST|DELETE /UserPlayedItems/{itemId}?userId=...``
* progress: ``POST /UserItems/{itemId}/UserData?userId=...``

The client must fall back automatically and then stop probing the missing
legacy routes.
"""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from src.jellyfin_client import JellyfinClient, JellyfinError


class ModernState:
    def __init__(self) -> None:
        self.movies: list[dict] = []
        self.episodes: list[dict] = []
        self.series: list[dict] = []
        self.writes: list[tuple] = []
        self.not_found: list[str] = []
        self.sessions_status = 401


class ModernHandler(BaseHTTPRequestHandler):
    @property
    def state(self) -> ModernState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, *_args) -> None:
        return

    def _send(self, status: int, payload=None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _not_found(self) -> None:
        self.state.not_found.append(self.path)
        self._send(404, {"error": "not found"})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        return json.loads(self.rfile.read(length).decode())

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/Users":
            return self._send(200, [{"Name": "Matt", "Id": "user-1"}])
        if parsed.path == "/Sessions":
            return self._send(self.state.sessions_status, {"error": "unauthorized"})
        if parsed.path == "/Items":
            if not query.get("userId"):
                return self._send(400, {"error": "userId is required"})
            kind = (query.get("IncludeItemTypes") or [""])[0]
            items = {
                "Movie": self.state.movies,
                "Episode": self.state.episodes,
                "Series": self.state.series,
            }.get(kind, [])
            start = int((query.get("StartIndex") or ["0"])[0])
            limit = int((query.get("Limit") or ["500"])[0])
            page = items[start : start + limit]
            return self._send(
                200, {"Items": page, "TotalRecordCount": len(items)}
            )
        return self._not_found()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        body = self._body()
        if parsed.path.endswith("/UserData") and parsed.path.startswith("/UserItems/"):
            if not query.get("userId"):
                return self._send(400, {"error": "userId is required"})
            self.state.writes.append(("POST", parsed.path, query, body))
            return self._send(204)
        if parsed.path.startswith("/UserPlayedItems/"):
            if not query.get("userId"):
                return self._send(400, {"error": "userId is required"})
            self.state.writes.append(("POST", parsed.path, query, body))
            return self._send(204)
        return self._not_found()

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path.startswith("/UserPlayedItems/"):
            if not query.get("userId"):
                return self._send(400, {"error": "userId is required"})
            self.state.writes.append(("DELETE", parsed.path, query, None))
            return self._send(204)
        return self._not_found()


class Jellyfin12Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = ModernState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModernHandler)
        server.state = self.state  # type: ignore[attr-defined]
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.client = JellyfinClient(
            f"http://127.0.0.1:{server.server_address[1]}", "secret", timeout=5
        )

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_listing_falls_back_to_items_with_user_id(self) -> None:
        self.state.movies = [
            {"Id": f"m{index}", "Name": f"Movie {index}"} for index in range(3)
        ]
        movies = self.client.get_movies("user-1")
        self.assertEqual([movie["Id"] for movie in movies], ["m0", "m1", "m2"])
        self.assertEqual(self.state.not_found, ["/Users/user-1/Items?Recursive=true"
                                                 "&IncludeItemTypes=Movie&Fields=ProviderIds%2CPath"
                                                 "&StartIndex=0&Limit=500"])

    def test_modern_routes_are_used_after_first_probe(self) -> None:
        self.client.mark_played("user-1", "item-1", "2026-12-29T04:00:00Z")
        self.client.mark_played("user-1", "item-2")
        self.client.update_user_data("user-1", "item-1", played=True, position_ticks=0)
        self.client.mark_unplayed("user-1", "item-1")

        # exactly one probe per route family (list vs write), not per call
        probed = [path.split("&")[0] for path in self.state.not_found]
        self.assertEqual(len(probed), 1)
        self.assertTrue(probed[0].startswith("/Users/user-1/PlayedItems/"))

        paths = [(write[0], write[1]) for write in self.state.writes]
        self.assertEqual(
            paths,
            [
                ("POST", "/UserPlayedItems/item-1"),
                ("POST", "/UserPlayedItems/item-2"),
                ("POST", "/UserItems/item-1/UserData"),
                ("DELETE", "/UserPlayedItems/item-1"),
            ],
        )
        self.assertEqual(
            self.state.writes[0][2],
            {"userId": ["user-1"], "datePlayed": ["2026-12-29T04:00:00Z"]},
        )
        self.assertEqual(
            self.state.writes[2][3], {"Played": True, "PlaybackPositionTicks": 0}
        )

    def test_sessions_401_is_not_fatal(self) -> None:
        self.assertEqual(self.client.get_active_item_ids(), set())
        self.assertEqual(self.client.get_active_item_ids(), set())  # only warns once

    def test_unknown_user_is_reported(self) -> None:
        with self.assertRaises(JellyfinError):
            self.client.get_user_id("nobody")


if __name__ == "__main__":
    unittest.main()

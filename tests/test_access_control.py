from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from backend import ingestion
from backend.admin_access import (
    ADMIN_DENIED_MESSAGE,
    CROSS_SITE_DENIED_MESSAGE,
    admin_denial,
    is_public_api_path,
    parse_admin_networks,
    requires_admin,
)
from backend.fastapi_app import create_app
from backend.repository import AmbiguousTmdbId, get_media_by_tmdb_id, import_content, link_tmdb
from backend.schema import init_db
from backend.server import MediaRequestHandler

ROOT = Path(__file__).resolve().parents[1]


def call(app, method: str, path: str, *, client: str = "127.0.0.1", headers: dict | None = None, body: dict | None = None):
    """不依赖 httpx 的最小 ASGI 调用器：以指定客户端 IP 直接调应用。"""
    payload = json.dumps(body).encode() if body is not None else b""
    raw_path, _, query = path.partition("?")
    raw_headers = [(b"host", b"nas:8088"), (b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    raw_headers += [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": raw_path, "raw_path": raw_path.encode(), "query_string": query.encode(), "root_path": "",
        "headers": raw_headers, "client": (client, 50000), "server": ("nas", 8088),
    }
    result = {"status": None, "body": b""}

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            result["status"] = message["status"]
        elif message["type"] == "http.response.body":
            result["body"] += message.get("body", b"")

    asyncio.run(app(scope, receive, send))
    try:
        parsed = json.loads(result["body"] or b"null")
    except ValueError:
        parsed = None
    return result["status"], parsed


class AdminGateRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.networks = parse_admin_networks("127.0.0.1/32, 10.10.10.0/24")
        self.no_headers = {}.get

    def test_key_protected_and_health_paths_skip_the_whitelist(self) -> None:
        for path in ("/api/health", "/api/v1/ingestion/messages", "/api/v1/ingestion/messages/ing_1", "/api/media/tmdb/550/resources"):
            self.assertTrue(is_public_api_path(path), path)
            self.assertIsNone(admin_denial(path, "203.0.113.9", self.no_headers, self.networks))

    def test_every_other_api_path_requires_the_admin_network(self) -> None:
        for path in ("/api/resources", "/api/media/1", "/api/import", "/api/tmdb/sync", "/api/media/tmdb/search", "/openapi.json"):
            self.assertTrue(requires_admin(path), path)
            self.assertEqual(admin_denial(path, "192.168.1.20", self.no_headers, self.networks), ADMIN_DENIED_MESSAGE)
            self.assertIsNone(admin_denial(path, "10.10.10.5", self.no_headers, self.networks))

    def test_static_pages_are_not_gated(self) -> None:
        for path in ("/", "/movies", "/assets/index.js", "/apiary"):
            self.assertFalse(requires_admin(path), path)

    def test_cross_site_browser_requests_are_rejected_even_from_admin_ip(self) -> None:
        # 管理网段里的浏览器打开了恶意网页：IP 在白名单内，但请求来自别的网站。
        cross_site = {"sec-fetch-site": "cross-site", "origin": "https://evil.example", "host": "nas:8088"}.get
        self.assertEqual(admin_denial("/api/media/1/tmdb/unlink", "10.10.10.5", cross_site, self.networks), CROSS_SITE_DENIED_MESSAGE)
        # 老浏览器不带 Sec-Fetch-Site：退回比较 Origin 与 Host。
        legacy = {"origin": "http://evil.example", "host": "nas:8088"}.get
        self.assertEqual(admin_denial("/api/resources", "10.10.10.5", legacy, self.networks), CROSS_SITE_DENIED_MESSAGE)

    def test_same_origin_and_non_browser_clients_pass(self) -> None:
        same_origin = {"sec-fetch-site": "same-origin", "origin": "http://nas:8088", "host": "nas:8088"}.get
        self.assertIsNone(admin_denial("/api/resources", "10.10.10.5", same_origin, self.networks))
        origin_only = {"origin": "http://nas:8088", "host": "nas:8088"}.get
        self.assertIsNone(admin_denial("/api/resources", "10.10.10.5", origin_only, self.networks))
        self.assertIsNone(admin_denial("/api/resources", "10.10.10.5", self.no_headers, self.networks))


class FastApiAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "media.db"
        environment = patch.dict(os.environ, {"MEDIA_ADMIN_NETWORKS": "127.0.0.1/32,10.10.10.0/24", "MEDIA_API_KEY": "k" * 32})
        environment.start()
        self.addCleanup(environment.stop)
        self.app = create_app(self.db)
        with patch("backend.ingestion.TmdbClient") as client_type:
            client_type.return_value.configured = False
            movie = import_content("🎬 测试电影 (2024)\nhttps://115cdn.com/s/abc123?password=k9x2", "a.txt", db_path=self.db)
            show = import_content("📺 另一部剧 S01E01\nhttps://115cdn.com/s/def456?password=q7w1", "b.txt", db_path=self.db)
        self.movie_id = movie["media_ids"][0]
        self.show_id = show["media_ids"][0]
        link_tmdb(self.movie_id, {"media_type": "movie", "tmdb_id": 550, "title": "测试电影"}, 0.99, "manual", self.db)

    def test_background_worker_starts_with_the_server_not_with_the_app_object(self) -> None:
        self.assertNotIn(str(self.db), ingestion._WORKERS)

        async def run_startup() -> None:
            messages = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

            async def receive():
                return messages.pop(0)

            async def send(_message):
                return None

            await self.app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)

        with patch("backend.fastapi_app.ingestion.start_validation_worker") as start:
            asyncio.run(run_startup())
        start.assert_called_once_with(self.db.resolve())

    def test_lan_device_outside_admin_network_cannot_read_or_write(self) -> None:
        outsider = "192.168.50.7"
        for method, path, body in (
            ("GET", "/api/resources", None),
            ("GET", f"/api/media/{self.movie_id}", None),
            ("PATCH", f"/api/media/{self.movie_id}", {"title": "被改掉"}),
            ("POST", f"/api/media/{self.movie_id}/tmdb/unlink", None),
            ("POST", "/api/import", {"content": "🎬 塞入 (2020)\nhttps://115cdn.com/s/evil99?password=0000"}),
            ("GET", "/api/share-gate", None),
        ):
            status, payload = call(self.app, method, path, client=outsider, body=body)
            self.assertEqual(status, 403, (method, path))
            self.assertEqual(payload["error"], ADMIN_DENIED_MESSAGE)
        self.assertEqual(get_media_by_tmdb_id(550, self.db)["title"], "测试电影")

    def test_admin_network_keeps_working_but_cross_site_is_blocked(self) -> None:
        status, payload = call(self.app, "GET", "/api/resources", client="10.10.10.5")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["items"]), 2)
        status, payload = call(
            self.app, "POST", f"/api/media/{self.movie_id}/tmdb/unlink", client="10.10.10.5",
            headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], CROSS_SITE_DENIED_MESSAGE)
        self.assertEqual(get_media_by_tmdb_id(550, self.db)["tmdb_status"], "matched")

    def test_key_protected_endpoints_ignore_the_whitelist(self) -> None:
        outsider = "203.0.113.9"
        self.assertEqual(call(self.app, "GET", "/api/health", client=outsider)[0], 200)
        self.assertEqual(call(self.app, "GET", "/api/media/tmdb/550/resources", client=outsider)[0], 401)
        status, payload = call(self.app, "GET", "/api/media/tmdb/550/resources", client=outsider, headers={"X-API-Key": "k" * 32})
        self.assertEqual(status, 200)
        self.assertEqual(payload["media"]["tmdb_media_type"], "movie")
        # 消息推送只认接入 Key：没配 Key 是 503，配了但没带是 401，都不是白名单的 403。
        status, _ = call(self.app, "POST", "/api/v1/ingestion/messages", client=outsider, body={"event_id": "x", "message": {"text": "t"}})
        self.assertIn(status, {401, 503})

    def test_public_query_requires_type_when_movie_and_tv_share_an_id(self) -> None:
        link_tmdb(self.show_id, {"media_type": "tv", "tmdb_id": 550, "title": "另一部剧"}, 0.99, "manual", self.db)
        headers = {"X-API-Key": "k" * 32}
        with self.assertRaises(AmbiguousTmdbId):
            get_media_by_tmdb_id(550, self.db)
        status, payload = call(self.app, "GET", "/api/media/tmdb/550/resources", client="203.0.113.9", headers=headers)
        self.assertEqual(status, 409)
        self.assertIn("type=movie", payload["detail"])
        for media_type, title in (("movie", "测试电影"), ("tv", "另一部剧")):
            status, payload = call(self.app, "GET", f"/api/media/tmdb/550/resources?type={media_type}", client="203.0.113.9", headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual((payload["media"]["tmdb_media_type"], payload["media"]["tmdb_title"]), (media_type, title))
        status, _ = call(self.app, "GET", "/api/media/tmdb/550/resources?type=person", client="203.0.113.9", headers=headers)
        self.assertEqual(status, 400)
        self.assertIsNone(get_media_by_tmdb_id(551, self.db))


class LegacyServerAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = init_db(Path(self.directory.name) / "media.db")

    def serve(self, networks: str):
        handler = type("Handler", (MediaRequestHandler,), {
            "db_path": self.db, "admin_networks": parse_admin_networks(networks), "log_message": lambda *args: None,
        })
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def status(self, url: str, headers: dict | None = None) -> int:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_legacy_server_applies_the_same_gate(self) -> None:
        blocked = self.serve("10.10.10.0/24")
        self.assertEqual(self.status(f"{blocked}/api/stats"), 403)
        self.assertEqual(self.status(f"{blocked}/api/health"), 200)
        allowed = self.serve("127.0.0.1/32")
        self.assertEqual(self.status(f"{allowed}/api/stats"), 200)
        self.assertEqual(self.status(f"{allowed}/api/stats", {"Sec-Fetch-Site": "cross-site"}), 403)


class CommandLineSideEffectTests(unittest.TestCase):
    def test_importing_the_cli_does_not_create_a_database_or_start_the_worker(self) -> None:
        # 任何子命令（包括 --dry-run）都会 import app；它不能顺带建库、起重试线程。
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "untouched.db"
            script = (
                "import app, threading, os;"
                "print(sorted(t.name for t in threading.enumerate()));"
                "print(os.path.exists(os.environ['MEDIA_DB_PATH']))"
            )
            output = subprocess.run(
                [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60,
                env={**os.environ, "MEDIA_DB_PATH": str(db_path)},
            )
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(output.stdout.split("\n")[:2], ["['MainThread']", "False"])


if __name__ == "__main__":
    unittest.main()

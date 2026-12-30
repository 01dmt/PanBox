"""The legacy start path must not be a second, unprotected API.

``backend/server.py`` used to re-implement every route with
``BaseHTTPRequestHandler``, so ``--legacy`` served admin writes with no
credential at all. It is now a shim over ``create_app``; these tests fail if
that regresses.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import subprocess
import sys
import time
from http.client import HTTPConnection
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.server as legacy_server
from backend.fastapi_app import _omit_access_query
from backend.repository import import_content
from backend.schema import init_db

try:
    from asgi_client import admin_headers, request
except ImportError:  # pragma: no cover
    from tests.asgi_client import admin_headers, request


TOKEN = "legacy-shim-admin-token-0123456789"


class LegacyServerTests(unittest.TestCase):
    def test_default_server_audits_successful_reads_without_query_or_credentials(self):
        # assertLogs installs a handler and a level, masking broken production defaults.
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "media.db"
            import_content("测试 https://115.com/s/example?password=sharecode", "test", db_path=database)
            env = {**os.environ, "MEDIA_ADMIN_NETWORKS": "127.0.0.1/32", "MEDIA_ADMIN_TOKEN": TOKEN,
                   "MEDIA_DB_PATH": str(database), "NO_COLOR": "1"}
            output = Path(tmp) / "server.log"
            with output.open("wb") as stream:
                proc = subprocess.Popen(
                    [sys.executable, "-u", "-c", "from backend.server import serve; serve(port=0)"],
                    cwd=Path(__file__).resolve().parents[1], env=env, stdout=stream, stderr=subprocess.STDOUT,
                )
                try:
                    deadline = time.monotonic() + 10
                    while proc.poll() is None and time.monotonic() < deadline:
                        match = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", output.read_text())
                        if match:
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("Local server did not start")
                    port = int(match.group(1))
                    for path, expected in (
                        ("/api/resources?q=keyword-private&access_code=code-private", 200),
                        ("/api/resources/1?tag=keyword-private", 200),
                        ("/api/media/1", 200),
                        ("/api/resources/1/access?x=%2Fencoded-private", 200),
                        ("/api/resources/99/access?q=unknown-private", 404),
                    ):
                        with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                            client.request("GET", path, headers={"X-Admin-Token": TOKEN})
                            response = client.getresponse()
                            payload = response.read()
                            self.assertEqual(response.status, expected)
                            if expected == 200 and "/access" in path:
                                self.assertIn(b"sharecode", payload)
                    # If the optional WebSocket transport isn't installed, Uvicorn
                    # instead logs a normal HTTP request. Both paths must be safe.
                    with contextlib.closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                        client.request("GET", "/api/ws?q=upgrade-private", headers={
                            "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
                            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                        })
                        response = client.getresponse()
                        self.assertIn(response.status, (400, 403, 404))
                        response.read()
                finally:
                    proc.terminate()
                    try:
                        proc.wait(6)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            logs = output.read_text()
            self.assertIn("GET /api/resources HTTP/1.1", logs)
            self.assertIn("GET /api/resources/99/access HTTP/1.1", logs)
            self.assertEqual(logs.count("管理接口返回完整分享链接 resource_id=1"), 1)
            self.assertEqual(logs.count("管理详情读取"), 2)
            self.assertIn("client=127.0.0.1", logs)
            for sensitive in ("-private", "sharecode", TOKEN, "115.com/s/", "q=", "access_code="):
                self.assertNotIn(sensitive, logs)

    def test_websocket_and_ordinary_server_messages_remain_distinct(self):
        for suffix, extra in (("403", ()), ("[accepted]", ()), ("%d", (401,))):
            record = logging.LogRecord("uvicorn.error", logging.INFO, "", 0,
                                       '%s - "WebSocket %s" ' + suffix, ("client", "/live?q=hidden", *extra), None)
            self.assertTrue(_omit_access_query(record))
            self.assertNotIn("hidden", record.getMessage())
            self.assertIn("/live", record.getMessage())
        record = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "%s: %s", ("server", "ready?"), None)
        self.assertTrue(_omit_access_query(record))
        self.assertEqual(record.getMessage(), "server: ready?")

    def test_module_no_longer_contains_an_http_handler(self):
        self.assertFalse(hasattr(legacy_server, "MediaRequestHandler"))
        source = Path(legacy_server.__file__).read_text(encoding="utf-8")
        self.assertNotIn("BaseHTTPRequestHandler", source)
        self.assertNotIn("ThreadingHTTPServer", source)

    def test_serve_starts_the_same_protected_fastapi_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "media.db"
            init_db(database)
            env = mock.patch.dict(
                os.environ,
                {
                    "MEDIA_ADMIN_TOKEN": TOKEN,
                    "MEDIA_API_KEY": "legacy-public-key-0123456789",
                    "MEDIA_ENABLE_API_DOCS": "",
                    "MEDIA_DB_PATH": str(database),
                },
                clear=False,
            )
            with env, mock.patch("backend.ingestion.start_validation_worker") as worker, mock.patch(
                "uvicorn.run"
            ) as run, contextlib.redirect_stdout(io.StringIO()):
                legacy_server.serve(port=0, db_path=database, static_dir=Path(tmp) / "dist")
            worker.assert_called_once()
            app = run.call_args[0][0]
            self.assertEqual(app.state.admin_auth.token, TOKEN)

            unauthorized = request(app, "GET", "/api/stats")
            self.assertEqual(unauthorized.status_code, 401, unauthorized.text)
            authorized = request(app, "GET", "/api/stats", headers=admin_headers(TOKEN))
            self.assertEqual(authorized.status_code, 200, authorized.text)

            blocked_write = request(app, "PATCH", "/api/media/1", json_body={"year": 2020})
            self.assertEqual(blocked_write.status_code, 401, blocked_write.text)


if __name__ == "__main__":
    unittest.main()

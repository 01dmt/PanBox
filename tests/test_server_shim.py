"""The legacy start path must not be a second, unprotected API.

``backend/server.py`` used to re-implement every route with
``BaseHTTPRequestHandler``, so ``--legacy`` served admin writes with no
credential at all. It is now a shim over ``create_app``; these tests fail if
that regresses.
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.server as legacy_server
from backend.schema import init_db

try:
    from asgi_client import admin_headers, request
except ImportError:  # pragma: no cover
    from tests.asgi_client import admin_headers, request


TOKEN = "legacy-shim-admin-token-0123456789"


class LegacyServerTests(unittest.TestCase):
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

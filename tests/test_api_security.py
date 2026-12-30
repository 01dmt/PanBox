"""API security matrix: who may call which PanBox route, and what comes back.

Every admin write route is exercised three times (no credential, wrong
credential, correct credential) and the database fingerprint must be unchanged
for the two rejected calls. Public, webhook and admin credentials are also
proven to be non-interchangeable.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.admin_access import parse_admin_networks
from backend.api_auth import AdminAuth, origin_allowed, parse_allowed_origins
from backend.fastapi_app import create_app
from backend.schema import init_db

try:  # ``python -m unittest discover -s tests`` puts tests/ on sys.path
    from asgi_client import admin_headers, request
except ImportError:  # pragma: no cover - ``python -m unittest tests.test_api_security``
    from tests.asgi_client import admin_headers, request


TOKEN = "test-admin-token-0123456789abcdef"
PUBLIC_KEY = "test-public-key-0123456789abcdef"
WEBHOOK_KEY = "test-webhook-key-0123456789abcdef"

ADMIN_WRITE_CASES = (
    ("POST", "/api/import", {"content": "115.com/s/abcdefg 测试资源"}),
    ("POST", "/api/tmdb/sync", {"limit": 5}),
    ("POST", "/api/share-audit/pause", {}),
    ("POST", "/api/ingestion/reprocess", {"limit": 5}),
    ("POST", "/api/ingestion/retry-failed", {"limit": 5}),
    ("POST", "/api/ingestion/records/evt-1/retry", {}),
    ("POST", "/api/media/1/candidates", {"auto_link": False}),
    ("POST", "/api/media/1/candidates/1/reject", {}),
    ("POST", "/api/media/1/tmdb/link", {"tmdb_id": 42, "media_type": "movie"}),
    ("POST", "/api/media/1/tmdb/unlink", {}),
    ("PATCH", "/api/media/1", {"year": 2020}),
    ("POST", "/api/resources/1/check", {}),
    ("PATCH", "/api/resources/1", {"notes": "备注"}),
    ("POST", "/api/v1/settings/ingestion", {"api_key": "another-ingestion-key-123"}),
)

ADMIN_READ_ROUTES = (
    "/api/config",
    "/api/stats",
    "/api/dashboard/overview",
    "/api/share-audit",
    "/api/imports",
    "/api/ingestion/records",
    "/api/ingestion/records/evt-1",
    "/api/media/filters",
    "/api/media",
    "/api/media/1",
    "/api/resources/filters",
    "/api/resources",
    "/api/series",
    "/api/tmdb/search?q=test",
)


def table_fingerprint(path: Path) -> dict:
    """Row counts per table: enough to prove a rejected call wrote nothing."""
    with sqlite3.connect(path) as connection:
        tables = [
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        return {
            table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in tables
        }


def seed_media(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            """INSERT INTO media_items
               (id, title, normalized_title, year, media_type, tmdb_id, tmdb_media_type,
                tmdb_status, resource_metadata_json, created_at, updated_at)
               VALUES (1, '测试作品', '测试作品', 2024, 'movie', 42, 'movie',
                       'matched', '{}', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
        )
        connection.execute(
            """INSERT INTO source_records
               (id, media_id, source_type, provider, source_key, raw_label, raw_text, url,
                metadata_json, resource_class, tags_json, notes, availability_status, created_at)
               VALUES (1, 1, '115', '115', 'source-key-1', '测试资源',
                       '原始消息 访问密码 abc123 https://115.com/s/abc?password=secrt',
                       'https://115.com/s/abc?password=secrt', '{"quality_tags": ["1080P"]}',
                       'media', '[]', '', 'available', '2026-01-01T00:00:00+00:00')"""
        )
        connection.commit()


class ApiSecurityTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.database = self.root / "media.db"
        init_db(self.database)
        seed_media(self.database)
        self.env = mock.patch.dict(
            os.environ,
            {
                "MEDIA_ADMIN_TOKEN": TOKEN,
                "MEDIA_API_KEY": PUBLIC_KEY,
                "MEDIA_ENABLE_API_DOCS": "",
                "MEDIA_MAX_BODY_BYTES": "",
                "MEDIA_TMDB_SEARCH_PER_MINUTE": "30",
                "MEDIA_DB_PATH": str(self.database),
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.ingestion_config = self.root / "ingestion-config.json"
        self.ingestion_config.write_text(
            json.dumps({"api_key": WEBHOOK_KEY}), encoding="utf-8"
        )
        self.auth = AdminAuth(
            token=TOKEN,
            token_source="env",
            networks=parse_admin_networks("127.0.0.1/32,::1/128"),
            allowed_origins=(),
        )
        self.app = self._build_app()

    def _build_app(self, *, auth: AdminAuth | None = None, static_dir=None):
        return create_app(
            self.database,
            static_dir=static_dir or (self.root / "dist"),
            admin_auth=auth or self.auth,
            start_worker=False,
            ingestion_config_path=self.ingestion_config,
        )

    def call(self, method, path, *, headers=None, body=None, client=None, query=None):
        kwargs = {"headers": headers, "json_body": body, "query": query}
        if client is not None:
            kwargs["client"] = client
        return request(self.app, method, path, **kwargs)


class AdminCredentialTests(ApiSecurityTestCase):
    def test_admin_write_without_token_is_rejected_and_writes_nothing(self):
        before = table_fingerprint(self.database)
        for method, path, body in ADMIN_WRITE_CASES:
            with self.subTest(method=method, path=path):
                response = self.call(method, path, body=body)
                self.assertIn(response.status_code, (401, 403), response.text)
                self.assertIn("error", response.json())
                self.assertEqual(table_fingerprint(self.database), before)

    def test_admin_write_with_wrong_token_is_rejected_and_writes_nothing(self):
        before = table_fingerprint(self.database)
        for method, path, body in ADMIN_WRITE_CASES:
            with self.subTest(method=method, path=path):
                response = self.call(
                    method, path, body=body, headers={"X-Admin-Token": TOKEN + "x"}
                )
                self.assertEqual(response.status_code, 401, response.text)
                self.assertEqual(table_fingerprint(self.database), before)

    def test_admin_reads_require_the_token(self):
        for path in ADMIN_READ_ROUTES:
            with self.subTest(path=path):
                response = self.call("GET", path)
                self.assertEqual(response.status_code, 401, response.text)
                authorized = self.call("GET", path, headers=admin_headers(TOKEN))
                # 200/404/502/503 are all legitimate here (unknown record, TMDB
                # not configured); 401/403 would mean the token gate is broken
                # and 500 means the handler crashed.
                self.assertIn(
                    authorized.status_code,
                    (200, 404, 502, 503),
                    f"{path}: {authorized.text[:200]}",
                )
                self.assertNotIn("Traceback", authorized.text)

    def test_network_outside_admin_networks_is_forbidden(self):
        response = self.call(
            "PATCH",
            "/api/media/1",
            body={"year": 2020},
            headers=admin_headers(TOKEN),
            client=("10.9.9.9", 40000),
        )
        self.assertEqual(response.status_code, 403, response.text)
        with sqlite3.connect(self.database) as connection:
            year = connection.execute("SELECT year FROM media_items WHERE id=1").fetchone()[0]
        self.assertEqual(year, 2024)

    def test_authorized_writes_only_touch_the_authorized_row(self):
        response = self.call(
            "PATCH", "/api/media/1", body={"year": 2021}, headers=admin_headers(TOKEN)
        )
        self.assertEqual(response.status_code, 200, response.text)
        with sqlite3.connect(self.database) as connection:
            year = connection.execute("SELECT year FROM media_items WHERE id=1").fetchone()[0]
        self.assertEqual(year, 2021)

        response = self.call(
            "PATCH", "/api/resources/1", body={"notes": "已核对"}, headers=admin_headers(TOKEN)
        )
        self.assertEqual(response.status_code, 200, response.text)
        with sqlite3.connect(self.database) as connection:
            notes = connection.execute("SELECT notes FROM source_records WHERE id=1").fetchone()[0]
        self.assertEqual(notes, "已核对")

    def test_import_route_runs_only_with_the_token(self):
        fake_import = mock.Mock(return_value={"media_ids": [1], "inserted": 1})
        with mock.patch("backend.fastapi_app.import_content", fake_import), mock.patch(
            "backend.fastapi_app.ingestion.auto_match_media", return_value={}
        ):
            rejected = self.call("POST", "/api/import", body={"content": "115.com/s/x"})
            self.assertEqual(rejected.status_code, 401)
            fake_import.assert_not_called()
            accepted = self.call(
                "POST", "/api/import", body={"content": "115.com/s/x"}, headers=admin_headers(TOKEN)
            )
        self.assertEqual(accepted.status_code, 201, accepted.text)
        fake_import.assert_called_once()


class AuthorizedAdminWriteTests(ApiSecurityTestCase):
    """With the token, each write route runs exactly one bound service call."""

    def _call(self, method, path, body=None):
        return self.call(method, path, body=body, headers=admin_headers(TOKEN))

    def test_pause_audit_runs_with_the_admin_token(self):
        with mock.patch("backend.fastapi_app.pause_audit") as pause, mock.patch(
            "backend.fastapi_app.audit_status", return_value={"paused": True}
        ) as status:
            response = self._call("POST", "/api/share-audit/pause", {})
        self.assertEqual(response.status_code, 200, response.text)
        pause.assert_called_once_with(self.database.resolve())
        status.assert_called_once()

    def test_reprocess_and_retry_failed_use_the_requested_limit(self):
        with mock.patch(
            "backend.fastapi_app.ingestion.reprocess_ignored", return_value={"reprocessed": 1}
        ) as reprocess:
            response = self._call("POST", "/api/ingestion/reprocess", {"limit": 7})
        self.assertEqual(response.status_code, 200, response.text)
        reprocess.assert_called_once()
        self.assertEqual(reprocess.call_args[0][0], 7)

        with mock.patch(
            "backend.fastapi_app.ingestion.retry_failed_ingestions", return_value={"retried": 1}
        ) as retry:
            response = self._call("POST", "/api/ingestion/retry-failed", {"limit": 9})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(retry.call_args[0][0], 9)

    def test_single_record_retry_is_scoped_to_the_event(self):
        with mock.patch(
            "backend.fastapi_app.ingestion.retry_ingestion_event", return_value={"retried": 1}
        ) as retry:
            response = self._call("POST", "/api/ingestion/records/evt-1/retry", {})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(retry.call_args[0][0], "evt-1")

    def test_candidate_endpoints(self):
        with mock.patch(
            "backend.fastapi_app.search_media",
            return_value={"media_id": 1, "status": "review", "candidates": []},
        ) as search:
            response = self._call("POST", "/api/media/1/candidates", {"auto_link": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(search.call_args.kwargs["auto_link"], False)
        self.assertEqual(response.json()["item"]["id"], 1)

        with mock.patch("backend.fastapi_app.delete_candidate") as delete:
            response = self._call("POST", "/api/media/1/candidates/5/reject", {})
        self.assertEqual(response.status_code, 200, response.text)
        delete.assert_called_once()
        self.assertEqual(delete.call_args[0][:2], (1, 5))

    def test_link_and_unlink(self):
        details = {"tmdb_id": 42, "media_type": "movie", "title": "测试作品"}
        with mock.patch("backend.fastapi_app.TmdbClient") as client, mock.patch(
            "backend.fastapi_app.link_tmdb", return_value=1
        ) as link:
            client.return_value.details.return_value = details
            response = self._call(
                "POST", "/api/media/1/tmdb/link", {"tmdb_id": 42, "media_type": "movie"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        link.assert_called_once()
        self.assertEqual(link.call_args[0][0], 1)
        self.assertEqual(link.call_args[0][1], details)

        with mock.patch("backend.fastapi_app.unlink_tmdb") as unlink:
            response = self._call("POST", "/api/media/1/tmdb/unlink", {})
        self.assertEqual(response.status_code, 200, response.text)
        unlink.assert_called_once()

    def test_resource_check_runs_only_for_authorized_callers(self):
        with mock.patch(
            "backend.fastapi_app.check_resource", return_value={"id": 1, "availability_status": "available"}
        ) as check:
            response = self._call("POST", "/api/resources/1/check", {})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(check.call_args[0][0], 1)

    def test_tmdb_sync_uses_the_requested_limit(self):
        with mock.patch("backend.fastapi_app.bulk_match", return_value={"processed": 3}) as bulk:
            response = self._call("POST", "/api/tmdb/sync", {"limit": 5})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(bulk.call_args[0][0], 5)

    def test_settings_save_uses_the_requested_key(self):
        with mock.patch("backend.fastapi_app.save_ingestion_key") as save:
            response = self._call(
                "POST", "/api/v1/settings/ingestion", {"api_key": "a-brand-new-ingestion-key"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        save.assert_called_once()
        self.assertEqual(save.call_args[0][0], "a-brand-new-ingestion-key")


class OriginTests(ApiSecurityTestCase):
    def test_cross_site_origin_is_rejected(self):
        with sqlite3.connect(self.database) as connection:
            before = connection.execute("SELECT year FROM media_items WHERE id=1").fetchone()[0]
        response = self.call(
            "PATCH",
            "/api/media/1",
            body={"year": 1999},
            headers=admin_headers(TOKEN, {"Origin": "https://evil.example"}),
        )
        self.assertEqual(response.status_code, 403, response.text)
        with sqlite3.connect(self.database) as connection:
            after = connection.execute("SELECT year FROM media_items WHERE id=1").fetchone()[0]
        self.assertEqual(before, after)

    def test_null_and_cross_site_fetch_metadata_are_rejected(self):
        for extra in ({"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
            with self.subTest(extra=extra):
                response = self.call("GET", "/api/stats", headers=admin_headers(TOKEN, extra))
                self.assertEqual(response.status_code, 403, response.text)

    def test_same_origin_request_is_accepted(self):
        response = self.call(
            "GET",
            "/api/stats",
            headers=admin_headers(TOKEN, {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}),
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_whitelisted_development_origin_is_accepted(self):
        auth = AdminAuth(
            token=TOKEN,
            networks=parse_admin_networks("127.0.0.1/32"),
            allowed_origins=parse_allowed_origins("http://127.0.0.1:5173"),
        )
        app = self._build_app(auth=auth)
        response = request(
            app,
            "GET",
            "/api/stats",
            headers=admin_headers(TOKEN, {"Origin": "http://127.0.0.1:5173"}),
        )
        self.assertEqual(response.status_code, 200, response.text)
        blocked = request(
            app,
            "GET",
            "/api/stats",
            headers=admin_headers(TOKEN, {"Origin": "http://127.0.0.1:5174"}),
        )
        self.assertEqual(blocked.status_code, 403, blocked.text)

    def test_cors_headers_are_not_wildcard(self):
        response = self.call(
            "GET",
            "/api/stats",
            headers=admin_headers(TOKEN, {"Origin": "https://evil.example"}),
        )
        self.assertEqual(response.header("access-control-allow-origin"), "")


class CredentialScopeTests(ApiSecurityTestCase):
    def test_webhook_accepts_only_the_bearer_key(self):
        fake_receive = mock.Mock(return_value={"accepted": True, "id": "ing_1", "status": "queued"})
        payload = {"event_id": "telegram:1:2:v1", "message": {"text": "测试正文"}}
        with mock.patch("backend.fastapi_app.ingestion.receive", fake_receive):
            no_auth = self.call("POST", "/api/v1/ingestion/messages", body=payload)
            self.assertEqual(no_auth.status_code, 401)
            api_key = self.call(
                "POST", "/api/v1/ingestion/messages", body=payload, headers={"X-API-Key": PUBLIC_KEY}
            )
            self.assertEqual(api_key.status_code, 401)
            admin_as_bearer = self.call(
                "POST",
                "/api/v1/ingestion/messages",
                body=payload,
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            self.assertEqual(admin_as_bearer.status_code, 401)
            wrong_key = self.call(
                "POST",
                "/api/v1/ingestion/messages",
                body=payload,
                headers={"Authorization": f"Bearer {WEBHOOK_KEY}x"},
            )
            self.assertEqual(wrong_key.status_code, 401)
            fake_receive.assert_not_called()
            accepted = self.call(
                "POST",
                "/api/v1/ingestion/messages",
                body=payload,
                headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
            )
        self.assertEqual(accepted.status_code, 202, accepted.text)
        fake_receive.assert_called_once()
        self.assertEqual(fake_receive.call_args[0][0]["event_id"], "telegram:1:2:v1")

    def test_webhook_key_does_not_open_admin_routes(self):
        response = self.call(
            "GET", "/api/stats", headers={"Authorization": f"Bearer {WEBHOOK_KEY}"}
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_public_api_requires_its_own_key(self):
        for headers in (
            None,
            {"X-API-Key": PUBLIC_KEY + "x"},
            {"X-Admin-Token": TOKEN},
            {"Authorization": f"Bearer {WEBHOOK_KEY}"},
        ):
            with self.subTest(headers=headers):
                response = self.call("GET", "/api/media/tmdb/42/resources", headers=headers)
                self.assertEqual(response.status_code, 401, response.text)

    def test_public_api_returns_masked_links_by_default(self):
        response = self.call(
            "GET", "/api/media/tmdb/42/resources", headers={"X-API-Key": PUBLIC_KEY}
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["media"]["title"], "测试作品")
        resource = payload["resources"][0]
        self.assertNotIn("url", resource)
        self.assertNotIn("raw_text", resource)
        self.assertNotIn("metadata_json", resource)
        self.assertNotIn("import_source_path", resource)
        self.assertIn("****", resource["url_masked"])
        self.assertNotIn("secrt", response.text)
        self.assertEqual(resource["access_code_masked"], "****")

    def test_public_api_include_links_remains_masked(self):
        response = self.call(
            "GET",
            "/api/media/tmdb/42/resources",
            query={"include_links": "true"},
            headers={"X-API-Key": PUBLIC_KEY},
        )
        self.assertEqual(response.status_code, 200, response.text)
        resource = response.json()["resources"][0]
        self.assertNotIn("url", resource)
        self.assertNotIn("access_code", resource)
        self.assertIn("****", resource["url_masked"])
        self.assertNotIn("raw_text", resource)

    def test_public_envelope_redacts_legacy_titles_fragments_and_ed2k(self):
        digest = "A1" * 16
        with sqlite3.connect(self.database) as db:
            db.execute("""UPDATE media_items SET title='历史片名 提取码：MarkA',
                          original_title='Old pwd: MarkB' WHERE id=1""")
            db.execute("""UPDATE source_records SET url='https://115.com/s/MarkC?x=MarkD#code=MarkE',
                          tags_json='["访问码 MarkF"]', raw_label='https://115.com/s/MarkG',
                          last_check_error='?password%3DMarkH' WHERE id=1""")
            db.execute("""INSERT INTO source_records
                          (media_id,source_type,provider,source_key,raw_label,raw_text,url,ed2k_hash,created_at)
                          VALUES (1,'ed2k','115','file','movie.mkv','raw',?,?,'x')""",
                       (f"ed2k://|file|movie.mkv|100|{digest}|/", digest))
        for include in ("true", "false"):
            response = self.call("GET", "/api/media/tmdb/42/resources",
                                 query={"include_links": include}, headers={"X-API-Key": PUBLIC_KEY})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("Mark", response.text)
            self.assertNotIn(digest, response.text)
            self.assertNotIn("ed2k_hash", response.text)
            self.assertIn("历史片名", response.json()["media"]["title"])
        admin = self.call("GET", "/api/resources/1/access", headers=admin_headers(TOKEN))
        self.assertIn("#code=MarkE", admin.json()["url"])

    def test_template_keys_never_enable_public_or_webhook_routes(self):
        self.ingestion_config.unlink()
        for key in ("change-this-to-a-long-random-key", "change-this-to-another-long-random-key"):
            with mock.patch.dict(os.environ, MEDIA_API_KEY=key, INGESTION_API_KEY=key):
                response = self.call("GET", "/api/media/tmdb/42/resources", headers={"X-API-Key": key})
                self.assertEqual(response.status_code, 503)
                response = self.call("GET", "/api/v1/ingestion/messages/missing",
                                     headers={"Authorization": f"Bearer {key}"})
                self.assertEqual(response.status_code, 503)
                response = self.call("POST", "/api/v1/settings/ingestion",
                                     headers=admin_headers(TOKEN), body={"api_key": key})
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.ingestion_config.exists())

    def test_corrupt_managed_key_never_reactivates_environment_key(self):
        path = "/api/v1/ingestion/messages/missing"
        headers = {"Authorization": f"Bearer {WEBHOOK_KEY}"}
        with mock.patch.dict(os.environ, INGESTION_API_KEY=WEBHOOK_KEY):
            for value in ("{", "{}", '{"api_key":"tiny"}', '{"api_key":"change-this-to-a-long-random-key"}'):
                self.ingestion_config.write_text(value)
                with self.assertLogs("backend.ingestion_config", level="ERROR") as logs:
                    self.assertEqual(self.call("GET", path, headers=headers).status_code, 503)
                    status = self.call("GET", "/api/v1/settings/ingestion", headers=admin_headers(TOKEN))
                self.assertFalse(status.json()["configured"])
                self.assertNotIn(WEBHOOK_KEY, str(logs.output))
            self.ingestion_config.unlink()
            self.assertEqual(self.call("GET", path, headers=headers).status_code, 404)

    def test_public_resources_require_type_only_for_ambiguous_tmdb_ids(self):
        with sqlite3.connect(self.database) as db:
            db.execute("""INSERT INTO media_items(title,normalized_title,media_type,tmdb_media_type,
                          tmdb_id,tmdb_status,created_at,updated_at) VALUES('同号剧集','同号剧集','tv','tv',
                          42,'matched','2026','2026')""")
        url = "/api/media/tmdb/42/resources"
        headers = {"X-API-Key": PUBLIC_KEY}
        self.assertEqual(self.call("GET", url, headers=headers).status_code, 409)
        self.assertEqual(self.call("GET", url, headers=headers, query={"media_type": "all"}).status_code, 422)
        for kind, count in (("movie", 1), ("tv", 0)):
            result = self.call("GET", url, headers=headers, query={"media_type": kind})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["media"]["tmdb_media_type"], kind)
            self.assertEqual(len(result.json()["resources"]), count)
            self.assertNotIn("secrt", result.text)

    def test_public_api_unknown_tmdb_id_is_404(self):
        response = self.call(
            "GET", "/api/media/tmdb/999/resources", headers={"X-API-Key": PUBLIC_KEY}
        )
        self.assertEqual(response.status_code, 404, response.text)


class SensitiveResponseTests(ApiSecurityTestCase):
    def test_explicit_refresh_overrides_cached_seasons_and_preserves_cache_on_failure(self):
        from backend.tmdb import TmdbError
        with sqlite3.connect(self.database) as db:
            db.execute("""UPDATE media_items SET media_type='tv', tmdb_media_type='tv',
                          seasons_json='[{"season":1,"episode_count":4}]' WHERE id=1""")
        with mock.patch("backend.tmdb.TmdbClient") as client:
            request_details = client.return_value.details
            request_details.side_effect = [{"seasons": [{"season_number": 1, "episode_count": 10}]}, TmdbError("timeout")]
            for status in (200, 502):
                response = self.call("POST", "/api/media/1/seasons/refresh", headers=admin_headers(TOKEN))
                self.assertEqual(response.status_code, status, response.text)
                with sqlite3.connect(self.database) as db:
                    cache = db.execute("SELECT seasons_json FROM media_items WHERE id=1").fetchone()[0]
                self.assertEqual(json.loads(cache)[0]["episode_count"], 10)
            self.assertEqual(request_details.call_args_list, [mock.call("tv", 42)] * 2)

    def test_resource_media_type_applies_to_list_and_group_endpoints(self):
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE source_records SET resource_class='person'")
        group = {"resource_group": "person", "aggregate": "person"}
        for path, extra in (("/api/resources", {}), ("/api/resources", group),
                            ("/api/resources/group", {**group, "group_id": "person-测试作品"})):
            with self.subTest(path=path, params=extra):
                def read(kind):
                    return self.call("GET", path, headers=admin_headers(TOKEN), query={**extra, "media_type": kind})

                self.assertEqual(read("series").status_code, 400)
                movie = read("movie")
                self.assertEqual(movie.status_code, 200, movie.text)
                tv = read("tv")
                if "group_id" in extra:
                    self.assertEqual(movie.json()["resources"][0]["media_type"], "movie")
                    self.assertEqual(tv.status_code, 404)
                else:
                    self.assertEqual(movie.json()["total"], 1)
                    self.assertEqual(tv.json()["total"], 0)

    def test_group_endpoint_supports_member_paging_and_legacy_full_read(self):
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE source_records SET resource_class='person'")
            db.execute("""INSERT INTO source_records(media_id,source_type,source_key,raw_label,raw_text,url,
                       resource_class,created_at) VALUES(1,'115','other','测试','原文','https://115.com/s/b','person','2026')""")
        for page, count in ((None, 2), (1, 1), (3, 1)):
            query = {"group_id": "person-测试作品", "aggregate": "person"}
            if page:
                query.update(page=page, page_size=1)
            response = self.call("GET", "/api/resources/group", headers=admin_headers(TOKEN), query=query)
            self.assertEqual(response.status_code, 200)
            item = response.json()
            self.assertEqual(len(item["resources"]), count)
            self.assertEqual(item["resource_count"], 2)
            self.assertEqual(item.get("page"), min(page, 2) if page else None)


    def test_media_detail_get_is_local_read_only(self):
        """Opening TV details must not refresh seasons or mutate SQLite."""
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE media_items SET media_type='tv', tmdb_media_type='tv', seasons_json=NULL WHERE id=1"
            )
            connection.commit()
            updated_at = connection.execute(
                "SELECT updated_at FROM media_items WHERE id=1"
            ).fetchone()[0]
        with mock.patch("backend.tmdb.ensure_tmdb_seasons", side_effect=AssertionError("GET must not refresh")):
            response = self.call("GET", "/api/media/1", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        with sqlite3.connect(self.database) as connection:
            self.assertIsNone(connection.execute("SELECT seasons_json FROM media_items WHERE id=1").fetchone()[0])
            self.assertEqual(connection.execute("SELECT updated_at FROM media_items WHERE id=1").fetchone()[0], updated_at)

    def test_config_hides_the_database_path(self):
        response = self.call("GET", "/api/config", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertNotIn("db_path", payload)
        self.assertEqual(payload["db_location"], "local-sqlite")
        self.assertNotIn(str(self.database), response.text)

    def test_admin_media_detail_drops_per_source_raw_bodies(self):
        response = self.call("GET", "/api/media/1", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        source = response.json()["sources"][0]
        self.assertNotIn("raw_text", source)
        self.assertEqual(source["url"], "https://115.com/s/abc?password=secrt")

    def test_admin_media_detail_redacts_original_message_bodies(self):
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """INSERT INTO ingestion_events
                   (id, event_id, service, raw_text, raw_json, status, media_ids_json, received_at)
                   VALUES ('evt-media-redact', 'evt-media-redact', 'telegram',
                           '原文 https://115.com/s/x?password=media-secret',
                           ?, 'imported', '[1]', '2026-01-01T00:00:00Z')""",
                (json.dumps({"message": {"text": "password=media-secret"}}),),
            )
            connection.execute(
                """INSERT INTO ingestion_links
                   (id, ingestion_id, source_key, provider, source_type, url, status, media_id)
                   VALUES (10, 'evt-media-redact', 'source-key-1', '115', '115',
                           'https://115.com/s/x?password=media-secret', 'inserted', 1)"""
            )
            connection.commit()
        response = self.call("GET", "/api/media/1", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("media-secret", response.text)
        self.assertIn("****", response.text)

    def test_admin_resource_detail_redacts_access_codes_in_text(self):
        response = self.call("GET", "/api/resources/1", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("abc123", response.text)

    def test_unknown_api_path_is_json_404(self):
        response = self.call("GET", "/api/does-not-exist")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertIn("error", response.json())
        self.assertNotIn("<html", response.text.lower())

    def test_error_responses_have_a_stable_shape(self):
        response = self.call("GET", "/api/media/9999", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 404)
        payload = response.json()
        self.assertEqual(set(payload), {"error"})


class DocsPolicyTests(ApiSecurityTestCase):
    def test_api_docs_are_disabled_by_default(self):
        for path in ("/api/docs", "/api/openapi.json", "/api/redoc"):
            with self.subTest(path=path):
                response = self.call("GET", path)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("swagger", response.text.lower())
                self.assertNotIn("openapi", response.text.lower())

    def test_api_schema_needs_the_admin_token_even_when_enabled(self):
        """The schema lists every admin route, so it is an admin route itself."""
        os.environ["MEDIA_ENABLE_API_DOCS"] = "1"
        self.addCleanup(os.environ.pop, "MEDIA_ENABLE_API_DOCS", None)
        app = self._build_app()
        missing = request(app, "GET", "/api/openapi.json")
        self.assertEqual(missing.status_code, 401, missing.text)
        wrong = request(app, "GET", "/api/openapi.json", headers=admin_headers("wrong-token-value-123"))
        self.assertEqual(wrong.status_code, 401, wrong.text)
        ok = request(app, "GET", "/api/openapi.json", headers=admin_headers(TOKEN))
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("/api/media", ok.text)
        outside = request(app, "GET", "/api/openapi.json", headers=admin_headers(TOKEN), client=("10.1.2.3", 4000))
        self.assertEqual(outside.status_code, 403, outside.text)
        # The Swagger HTML page cannot send a header, so it is never served.
        self.assertEqual(request(app, "GET", "/api/docs").status_code, 404)


class RequestValidationTests(ApiSecurityTestCase):
    def test_rejects_invalid_types_and_enums(self):
        cases = (
            ("PATCH", "/api/media/1", {"year": "not-a-year"}),
            ("PATCH", "/api/media/1", {"media_type": "anime"}),
            ("PATCH", "/api/media/1", {}),
            ("PATCH", "/api/resources/1", {"unknown_field": 1}),
            ("PATCH", "/api/resources/1", {"tags": ["x"] * 21}),
            ("POST", "/api/media/1/tmdb/link", {"tmdb_id": 0, "media_type": "movie"}),
            ("POST", "/api/media/1/tmdb/link", {"tmdb_id": 42, "media_type": "anime"}),
            ("POST", "/api/media/1/candidates", {"auto_link": "not-a-boolean"}),
            ("POST", "/api/ingestion/reprocess", {"limit": 100000}),
            ("POST", "/api/tmdb/sync", {"limit": 5000}),
            ("POST", "/api/import", {"content": "   "}),
            ("POST", "/api/import", {"content": "x", "kind": "ftp"}),
            ("GET", "/api/media?page=0", None),
            ("GET", "/api/media?page_size=1000", None),
            ("GET", "/api/resources?q=" + "a" * 300, None),
        )
        for method, path, body in cases:
            with self.subTest(method=method, path=path, body=body):
                response = self.call(method, path, body=body, headers=admin_headers(TOKEN))
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["error"], "请求参数无效。")

    def test_rejects_oversized_request_bodies(self):
        os.environ["MEDIA_MAX_BODY_BYTES"] = "1024"
        self.addCleanup(os.environ.pop, "MEDIA_MAX_BODY_BYTES", None)
        app = self._build_app()
        response = request(
            app,
            "POST",
            "/api/import",
            json_body={"content": "a" * 5000},
            headers=admin_headers(TOKEN),
        )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertIn("error", response.json())

    def test_webhook_payload_limits(self):
        headers = {"Authorization": f"Bearer {WEBHOOK_KEY}"}
        too_long_event = self.call(
            "POST",
            "/api/v1/ingestion/messages",
            body={"event_id": "x" * 201, "message": {"text": "hi"}},
            headers=headers,
        )
        self.assertEqual(too_long_event.status_code, 422, too_long_event.text)
        oversized = self.call(
            "POST",
            "/api/v1/ingestion/messages",
            body={"event_id": "e1", "message": {"text": "x" * (600 * 1024)}},
            headers=headers,
        )
        self.assertEqual(oversized.status_code, 422, oversized.text)

    def test_tmdb_search_is_rate_limited(self):
        os.environ["MEDIA_TMDB_SEARCH_PER_MINUTE"] = "2"
        self.addCleanup(os.environ.pop, "MEDIA_TMDB_SEARCH_PER_MINUTE", None)
        app = self._build_app()
        with mock.patch("backend.fastapi_app.TmdbClient") as client:
            client.return_value.manual_search.return_value = {"results": []}
            statuses = [
                request(app, "GET", "/api/tmdb/search?q=dune", headers=admin_headers(TOKEN)).status_code
                for _ in range(3)
            ]
        self.assertEqual(statuses, [200, 200, 429])


class OriginHelperTests(unittest.TestCase):
    def test_missing_origin_is_allowed(self):
        self.assertTrue(origin_allowed(None, "127.0.0.1:8088", ()))

    def test_same_host_origin_is_allowed(self):
        self.assertTrue(origin_allowed("http://127.0.0.1:8088", "127.0.0.1:8088", ()))
        self.assertTrue(origin_allowed("https://panbox.local", "panbox.local", ()))

    def test_foreign_and_null_origins_are_rejected(self):
        self.assertFalse(origin_allowed("https://evil.example", "127.0.0.1:8088", ()))
        self.assertFalse(origin_allowed("null", "127.0.0.1:8088", ()))
        self.assertFalse(origin_allowed("file:///tmp/x", "127.0.0.1:8088", ()))

    def test_whitelist_allows_explicit_origin(self):
        allowed = parse_allowed_origins("http://127.0.0.1:5173")
        self.assertTrue(origin_allowed("http://127.0.0.1:5173", "127.0.0.1:8088", allowed))
        self.assertFalse(origin_allowed("http://127.0.0.1:5174", "127.0.0.1:8088", allowed))

    def test_wildcard_origin_is_rejected_at_config_time(self):
        with self.assertRaises(ValueError):
            parse_allowed_origins("*")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for the post-audit hardening pass (P1-01…P1-04, P2-02…P2-04).

Each class reproduces one audit finding:

* ``BodyLimitTests``            – a body without ``Content-Length`` must not bypass the limit;
* ``WebhookStatusDtoTests``     – the bearer-key read path must return status only;
* ``ResourceMaskingTests``      – list/detail/reveal contract for share links;
* ``WebhookBudgetTests``        – total JSON size, depth, node and array budgets;
* ``SecurityHeaderTests``       – nosniff / frame-ancestors / CSP;
* ``AvatarEndpointTests``       – unknown channels never reach the network;
* ``ErrorTextTests``            – internal error text never reaches the client.
"""

from __future__ import annotations

import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from backend.api_models import PayloadTooLarge

try:  # ``unittest discover -s tests`` puts tests/ on sys.path
    from asgi_client import admin_headers, request
    from test_api_security import PUBLIC_KEY, TOKEN, WEBHOOK_KEY, ApiSecurityTestCase
except ImportError:  # pragma: no cover
    from tests.asgi_client import admin_headers, request
    from tests.test_api_security import PUBLIC_KEY, TOKEN, WEBHOOK_KEY, ApiSecurityTestCase


def seed_ingestion_event(database) -> str:
    """One received event plus one 115 link whose URL carries a password."""
    event_id = "ing_audit000000000000000000000000"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """INSERT INTO ingestion_events
               (id, event_id, service, channel_id, channel_name, channel_username, message_id,
                message_url, published_at, raw_text, raw_json, status, error, media_ids_json,
                received_at, processed_at)
               VALUES (?, 'telegram:1:2', 'telegram', '-100', '示例频道', 'example_channel', '2',
                       'https://t.me/example_channel/2', '2026-01-01T00:00:00Z',
                       '测试原文 https://115.com/s/audit?password=secrt', ?, 'imported', NULL, '[1]',
                       '2026-01-01T00:00:01+00:00', '2026-01-01T00:00:02+00:00')""",
            (
                event_id,
                json.dumps(
                    {
                        "event_id": "telegram:1:2",
                        "message": {"text": "测试原文 https://115.com/s/audit?password=secrt"},
                    }
                ),
            ),
        )
        connection.execute(
            """INSERT INTO ingestion_links
               (id, ingestion_id, source_key, provider, source_type, url, status, media_id)
               VALUES (1, ?, 'source-key-1', '115', '115',
                       'https://115.com/s/audit?password=secrt', 'inserted', 1)""",
            (event_id,),
        )
        connection.commit()
    return event_id


class BodyLimitTests(ApiSecurityTestCase):
    def _app_with_limit(self, limit: int):
        with mock.patch.dict(os.environ, {"MEDIA_MAX_BODY_BYTES": str(limit)}):
            return self._build_app()

    def test_body_limit_without_content_length_is_still_enforced(self):
        """Audit P1-01: a chunked body with no Content-Length used to pass."""
        app = self._app_with_limit(1024)
        body = json.dumps({"content": "a" * 5000}).encode()
        with mock.patch("backend.fastapi_app.import_content") as import_content:
            response = request(
                app, "POST", "/api/import", headers=admin_headers(TOKEN), chunks=[body]
            )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertIn("error", response.json())
        import_content.assert_not_called()

    def test_limit_is_enforced_when_the_second_chunk_crosses_it(self):
        app = self._app_with_limit(2048)
        chunks = [b'{"content":"', b"a" * 1024, b"b" * 1024, b'"}']
        with mock.patch("backend.fastapi_app.import_content") as import_content:
            response = request(
                app, "POST", "/api/import", headers=admin_headers(TOKEN), chunks=chunks
            )
        self.assertEqual(response.status_code, 413, response.text)
        import_content.assert_not_called()

    def test_body_at_the_limit_still_reaches_the_route(self):
        payload = json.dumps({"content": "x" * 100}).encode()
        app = self._app_with_limit(len(payload))
        with mock.patch(
            "backend.fastapi_app.import_content", return_value={"media_ids": [], "inserted": 0}
        ) as import_content, mock.patch("backend.fastapi_app.ingestion.auto_match_media", return_value={}):
            response = request(
                app, "POST", "/api/import", headers=admin_headers(TOKEN), chunks=[payload]
            )
        self.assertEqual(response.status_code, 201, response.text)
        import_content.assert_called_once()

    def test_webhook_chunked_oversize_never_reaches_ingestion(self):
        app = self._app_with_limit(2048)
        chunks = [b'{"event_id":"evt-1","message":{"text":"', b"a" * 4096, b'"}}']
        with mock.patch("backend.fastapi_app.ingestion.receive") as receive:
            response = request(
                app,
                "POST",
                "/api/v1/ingestion/messages",
                headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
                chunks=chunks,
            )
        self.assertEqual(response.status_code, 413, response.text)
        receive.assert_not_called()

    def test_declared_content_length_over_the_limit_is_rejected(self):
        app = self._app_with_limit(1024)
        with mock.patch("backend.fastapi_app.import_content") as import_content:
            response = request(
                app,
                "POST",
                "/api/import",
                headers=admin_headers(TOKEN),
                raw_body=json.dumps({"content": "a" * 5000}).encode(),
            )
        self.assertEqual(response.status_code, 413, response.text)
        import_content.assert_not_called()


class PayloadParseTests(ApiSecurityTestCase):
    """The JSON is decoded before authentication, so numeric parsing is bounded."""

    def test_long_numeric_literal_is_rejected_before_parsing(self):
        body = b'{"event_id":"e","n":' + b"9" * 5000 + b"}"
        with mock.patch("backend.fastapi_app.ingestion.receive") as receive:
            response = request(
                self.app,
                "POST",
                "/api/v1/ingestion/messages",
                headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
                chunks=[body],
            )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("数字过长", response.text)
        receive.assert_not_called()

    def test_short_numbers_still_parse(self):
        with mock.patch(
            "backend.fastapi_app.ingestion.receive",
            return_value={"accepted": True, "id": "x", "event_id": "evt-numeric", "status": "queued", "duplicate": False},
        ):
            response = request(
                self.app,
                "POST",
                "/api/v1/ingestion/messages",
                headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
                json_body={"event_id": "evt-numeric", "message": {"text": "沙丘2 2024"}, "extra": 12345},
            )
        self.assertEqual(response.status_code, 202, response.text)

    def test_unauthorized_request_is_cheap(self):
        """No bearer key: rejected without touching the ingestion pipeline."""
        with mock.patch("backend.fastapi_app.ingestion.receive") as receive:
            response = request(
                self.app,
                "POST",
                "/api/v1/ingestion/messages",
                json_body={"event_id": "evt-anon", "message": {"text": "x"}},
            )
        self.assertEqual(response.status_code, 401, response.text)
        receive.assert_not_called()


class WebhookStatusDtoTests(ApiSecurityTestCase):
    def test_status_response_is_a_whitelist(self):
        """Audit P1-02: the bearer key must not read raw bodies or share links."""
        event_id = seed_ingestion_event(self.database)
        response = request(
            self.app,
            "GET",
            f"/api/v1/ingestion/messages/{event_id}",
            headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(
            set(payload),
            {"id", "event_id", "service", "status", "received_at", "processed_at", "media_ids", "links"},
        )
        self.assertEqual(payload["status"], "imported")
        self.assertEqual(payload["media_ids"], [1])
        self.assertEqual(set(payload["links"][0]), {"provider", "source_type", "status", "media_id"})
        text = response.text
        for forbidden in ("raw_text", "raw_json", "password", "secrt", "示例频道", "channel_username", "t.me"):
            self.assertNotIn(forbidden, text)

    def test_sender_controlled_strings_are_scrubbed(self):
        event_id = seed_ingestion_event(self.database)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE ingestion_events SET service = ? WHERE id = ?",
                ("https://115.com/s/pwn?password=zzzz", event_id),
            )
            connection.commit()
        payload = self.call(
            "GET",
            f"/api/v1/ingestion/messages/{event_id}",
            headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
        )
        self.assertEqual(payload.status_code, 200, payload.text)
        self.assertNotIn("zzzz", payload.text)

    def test_admin_record_detail_keeps_the_full_body_for_operators(self):
        event_id = seed_ingestion_event(self.database)
        response = self.call("GET", "/api/ingestion/records", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        detail = self.call("GET", f"/api/ingestion/records/{event_id}", headers=admin_headers(TOKEN))
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertIn("raw_text", detail.json())


class ResourceMaskingTests(ApiSecurityTestCase):
    def test_list_hides_access_codes(self):
        """Audit P1-03: the list must not carry plaintext access codes."""
        response = self.call("GET", "/api/resources", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["items"][0]
        self.assertNotIn("access_code", item)
        self.assertNotIn("url", item)
        self.assertEqual(item["access_code_masked"], "****")
        self.assertTrue(item["has_access_code"])
        self.assertNotIn("secrt", response.text)
        self.assertIn("password=****", item["url_masked"])

    def test_detail_keeps_one_full_link_field_and_no_plain_access_code(self):
        response = self.call("GET", "/api/resources/1", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertIn("url", payload)
        self.assertNotIn("access_code", payload)
        self.assertEqual(payload["access_code_masked"], "****")
        self.assertTrue(payload["has_access_code"])
        self.assertNotIn("import_source_path", payload)

    def test_reveal_endpoint_is_admin_only_and_audited(self):
        missing = self.call("GET", "/api/resources/1/access")
        self.assertEqual(missing.status_code, 401, missing.text)
        with self.assertLogs("panbox.audit", level="INFO") as logs:
            response = self.call("GET", "/api/resources/1/access", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["access_code"], "secrt")
        self.assertTrue(payload["url"].startswith("https://115.com/s/abc"))
        self.assertTrue(any("完整分享链接" in line for line in logs.output))
        self.assertNotIn("secrt", "".join(logs.output))
        unknown = self.call("GET", "/api/resources/9999/access", headers=admin_headers(TOKEN))
        self.assertEqual(unknown.status_code, 404)

    def test_public_api_redacts_labels_that_embed_a_code(self):
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE source_records SET raw_label = '提取码 abcd 链接', filename = '提取码 abcd 链接' WHERE id = 1"
            )
            connection.commit()
        response = request(self.app, "GET", "/api/media/tmdb/42/resources", headers={"X-API-Key": PUBLIC_KEY})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("abcd", response.text)
        source = response.json()["media"]  # envelope sanity
        self.assertIsInstance(source, dict)

    def test_media_detail_marks_local_file_without_exposing_the_path(self):
        with sqlite3.connect(self.database) as connection:
            cursor = connection.execute(
                """INSERT INTO imports (source_name, source_path, source_kind, content_sha256, created_at)
                   VALUES ('raw.txt', '/Users/liman/imports/raw.txt', 'share', 'x', '2026-01-01')"""
            )
            connection.execute("UPDATE source_records SET import_id = ? WHERE id = 1", (cursor.lastrowid,))
            connection.commit()
        payload = self.call("GET", "/api/media/1", headers=admin_headers(TOKEN))
        source = payload.json()["sources"][0]
        self.assertTrue(source["is_local_file"])
        self.assertNotIn("/Users/", payload.text)

    def test_imports_list_hides_absolute_paths(self):
        self.call("POST", "/api/import", headers=admin_headers(TOKEN), body={"content": "115.com/s/abc"})
        response = self.call("GET", "/api/imports", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        for item in response.json()["items"]:
            self.assertNotIn("source_path", item)

    def test_reveal_reports_when_a_link_cannot_be_opened(self):
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE source_records SET url = 'ed2k://|file|a.mkv|1|HASH|/' WHERE id = 1")
            connection.commit()
        response = self.call("GET", "/api/resources/1/access", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertFalse(payload["can_open"])
        self.assertEqual(payload["access_code"], "")

    def test_media_detail_drops_local_paths_and_raw_bodies(self):
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE source_records SET import_id = NULL, search_text = '内部搜索文本' WHERE id = 1"
            )
            connection.commit()
        response = self.call("GET", "/api/media/1", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 200, response.text)
        source = response.json()["sources"][0]
        for field in ("raw_text", "search_text", "import_source_path"):
            self.assertNotIn(field, source)
        self.assertNotIn("原始消息 访问密码", response.text)

    def test_redact_covers_query_chinese_and_json_codes(self):
        from backend.resource_metadata import redact

        cases = (
            ("https://115.com/s/x?password=abcd", "abcd"),
            ("https://115.com/s/x?pwd=abcd", "abcd"),
            ("访问码：abcd", "abcd"),
            ("提取码: abcd", "abcd"),
            ('{"access_code": "abcd"}', "abcd"),
        )
        for text, secret in cases:
            with self.subTest(text=text):
                self.assertNotIn(secret, redact(text))


class LeakScanTests(ApiSecurityTestCase):
    """No admin payload may carry a plaintext access code, raw body or local path."""

    FORBIDDEN_KEYS = ("access_code", "raw_json", "search_text", "import_source_path", "source_key")
    # 详情页按审核结论保留「一个完整链接字段 + 已遮盖原文」，因此这两个路径允许出现明文提取码。
    DETAIL_PATHS = ("/api/resources/1", "/api/media/1")
    ADMIN_PATHS = (
        "/api/resources",
        "/api/resources?class=media&status=available",
        "/api/resources/1",
        "/api/media",
        "/api/media/1",
        "/api/imports",
        "/api/ingestion/records",
        "/api/series",
    )

    @staticmethod
    def walk(node, path=""):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key, path
                yield from LeakScanTests.walk(value, f"{path}.{key}" if path else key)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from LeakScanTests.walk(value, f"{path}[{index}]")

    def test_no_forbidden_field_in_any_admin_payload(self):
        for path in self.ADMIN_PATHS:
            with self.subTest(path=path):
                response = self.call("GET", path, headers=admin_headers(TOKEN))
                self.assertEqual(response.status_code, 200, response.text)
                found = sorted({key for key, _ in self.walk(response.json()) if key in self.FORBIDDEN_KEYS})
                self.assertEqual(found, [], f"{path} 仍返回 {found}")
                # The seeded share link carries the code "secrt": outside the two
                # detail payloads it must never appear, not even inside a URL.
                if path not in self.DETAIL_PATHS:
                    self.assertNotIn("secrt", response.text)

    def test_resource_detail_redacts_the_raw_message_it_keeps(self):
        payload = self.call("GET", "/api/resources/1", headers=admin_headers(TOKEN)).json()
        self.assertIn("****", payload["raw_text"])
        self.assertNotIn("secrt", payload["raw_text"])
        for message in payload["original_messages"] + payload["repeat_messages"]:
            self.assertNotIn("secrt", json.dumps(message, ensure_ascii=False))
            self.assertNotIn("raw_json", message)

    def test_media_detail_keeps_the_full_link_but_not_the_raw_body(self):
        payload = self.call("GET", "/api/media/1", headers=admin_headers(TOKEN)).json()
        self.assertIn("url", payload["sources"][0])
        self.assertNotIn("raw_text", payload["sources"][0])

    def test_webhook_accepted_response_has_no_content(self):
        """The real route must answer with the five documented keys.

        ``receive`` runs the real ingestion synchronously (no background thread)
        so the assertion is about the production response body, not a mock.
        """
        from backend import ingestion

        original_receive = ingestion.receive

        def receive_sync(body, db_path=None, **kwargs):
            return original_receive(body, db_path, background=False, auto_match=False)

        with mock.patch("backend.fastapi_app.ingestion.receive", side_effect=receive_sync):
            response = request(
                self.app,
                "POST",
                "/api/v1/ingestion/messages",
                headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
                json_body={"event_id": "evt-accepted", "message": {"text": "沙丘2 (2024) https://115.com/s/x?password=abcd"}},
            )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(set(response.json()), {"accepted", "id", "event_id", "status", "duplicate"})
        self.assertNotIn("password", response.text)
        self.assertNotIn("沙丘", response.text)

    def test_redact_does_not_damage_normal_titles(self):
        from backend.resource_metadata import redact

        for title in (
            "沙丘2 2160P 杜比视界",
            "Dune.Part.Two.2024.UHD.BluRay",
            "编码 x265 10bit",
            "生死密码2024 2160P",
            "达芬奇密码2",
            "zip code=12345",
            "encode=x",
            "mycode=xyz",
        ):
            with self.subTest(title=title):
                self.assertEqual(redact(title), title)

    def test_redact_masks_every_realistic_code_shape(self):
        from backend.resource_metadata import redact

        cases = (
            ("https://115.com/s/x?password=abcd", "abcd"),
            ("https://115.com/s/x?pwd=abcd", "abcd"),
            ("https://115.com/s/x?code=abcd&x=1", "abcd"),
            ("https://115.com/s/x?password%3Dabcd", "abcd"),
            ('{"access_code": "abcd"}', "abcd"),
            ("访问码：abcd", "abcd"),
            ("提取码: abcd", "abcd"),
            ("提取码 abcd 链接", "abcd"),
            ("密码：ab-cd", "cd"),
            ("提取码：中文码", "中文码"),
            ("password=abcd", "abcd"),
        )
        for text, secret in cases:
            with self.subTest(text=text):
                self.assertNotIn(secret, redact(text))


class WebhookBudgetTests(ApiSecurityTestCase):
    def _post(self, body, *, limit=None):
        env = {"MEDIA_MAX_WEBHOOK_BYTES": str(limit)} if limit else {}
        with mock.patch.dict(os.environ, env):
            with mock.patch("backend.fastapi_app.ingestion.receive") as receive:
                receive.return_value = {"accepted": True, "id": "x", "event_id": "e", "status": "queued", "duplicate": False}
                response = request(
                    self.app,
                    "POST",
                    "/api/v1/ingestion/messages",
                    headers={"Authorization": f"Bearer {WEBHOOK_KEY}"},
                    json_body=body,
                )
        return response, receive

    def test_nested_payload_is_rejected(self):
        deep = current = {}
        for _ in range(12):
            current["next"] = {}
            current = current["next"]
        response, receive = self._post({"event_id": "e", "extra": deep})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["fields"][0]["field"], "body")
        receive.assert_not_called()

    def test_wide_payload_is_rejected(self):
        response, receive = self._post({"event_id": "e", "extra": list(range(600))})
        self.assertEqual(response.status_code, 422, response.text)
        receive.assert_not_called()

    def test_payload_at_depth_eight_is_accepted(self):
        nested = current = {}
        for _ in range(7):
            current["next"] = {}
            current = current["next"]
        response, receive = self._post(
            {"event_id": "e", "message": {"text": "沙丘2 (2024)"}, "extra": nested}
        )
        self.assertEqual(response.status_code, 202, response.text)
        receive.assert_called_once()

    def test_total_json_size_is_bounded(self):
        response, receive = self._post({"event_id": "e", "extra": "a" * 6000}, limit=2048)
        self.assertEqual(response.status_code, 413, response.text)
        self.assertIn("error", response.json())
        receive.assert_not_called()

    def test_documented_payload_still_works(self):
        body = {
            "event_id": "telegram:-100:456",
            "source": {
                "service": "telegram",
                "channel_id": "-100",
                "channel_name": "示例",
                "channel_username": "example_channel",
                "message_id": "456",
                "message_url": "https://t.me/example_channel/456",
            },
            "message": {"text": "沙丘2 (2024) https://115.com/s/example?password=abcd"},
        }
        response, receive = self._post(body)
        self.assertEqual(response.status_code, 202, response.text)
        receive.assert_called_once()


class SecurityHeaderTests(ApiSecurityTestCase):
    def test_api_and_spa_responses_carry_security_headers(self):
        for path in ("/api/health", "/api/stats", "/"):
            with self.subTest(path=path):
                response = self.call(
                    "GET", path, headers=admin_headers(TOKEN) if path.startswith("/api/stats") else None
                )
                self.assertEqual(response.header("x-content-type-options"), "nosniff")
                self.assertEqual(response.header("x-frame-options"), "DENY")
                self.assertEqual(response.header("referrer-policy"), "no-referrer")
                csp = response.header("content-security-policy")
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("script-src 'self'", csp)
                # Whatever the SPA renders must stay allowed: TMDB posters,
                # Telegram avatar CDN, same-origin fallbacks.
                for host in ("https://image.tmdb.org", "https://*.telesco.pe", "'self'", "data:"):
                    self.assertIn(host, csp)

    def test_error_responses_carry_the_headers_too(self):
        cases = (
            ("GET", "/api/does-not-exist", {"X-Admin-Token": TOKEN}, 404),
            ("POST", "/api/import", {"X-Admin-Token": TOKEN}, 422),
        )
        for method, path, headers, status in cases:
            with self.subTest(path=path):
                response = self.call(method, path, headers=headers)
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.header("x-content-type-options"), "nosniff")
                self.assertIn("frame-ancestors 'none'", response.header("content-security-policy"))

    def test_oversized_body_rejection_carries_the_headers(self):
        with mock.patch.dict(os.environ, {"MEDIA_MAX_BODY_BYTES": "512"}):
            app = self._build_app()
            response = request(
                app, "POST", "/api/import", headers=admin_headers(TOKEN), chunks=[b"x" * 4096]
            )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.header("x-content-type-options"), "nosniff")
        self.assertIn("script-src 'self'", response.header("content-security-policy"))

    def test_internal_errors_keep_the_headers_and_hide_details(self):
        def explode(*_args, **_kwargs):
            raise RuntimeError("/Users/liman/data/media.db is locked")

        with mock.patch("backend.fastapi_app.get_stats", side_effect=explode):
            response = request(
                self.app, "GET", "/api/stats", headers=admin_headers(TOKEN), raise_exceptions=False
            )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(response.json(), {"error": "服务器处理请求时发生错误。"})
        self.assertEqual(response.header("x-content-type-options"), "nosniff")
        self.assertIn("frame-ancestors 'none'", response.header("content-security-policy"))


class HealthDetailTests(ApiSecurityTestCase):
    def test_missing_database_fails_readiness_without_recreating_file(self):
        self.database.rename(self.root / "detached.db")
        self.assertTrue(self.call("GET", "/api/health/live").json()["ok"])
        health = self.call("GET", "/api/health").json()
        self.assertFalse(health["ok"])
        self.assertFalse(health["database_detail"]["writable"])
        self.assertFalse(self.database.exists())

    def test_uninitialized_file_cannot_pass_readiness(self):
        self.database.rename(self.root / "detached.db")
        self.database.touch()
        self.assertFalse(self.call("GET", "/api/health").json()["ok"])
        self.assertEqual(self.database.stat().st_size, 0)

    def test_readiness_detects_a_blocked_writer_and_recovers_without_mutations(self):
        db = sqlite3.connect(self.database)
        self.addCleanup(db.close)
        version = db.execute("PRAGMA data_version").fetchone()
        db.execute("BEGIN IMMEDIATE")
        try:
            self.assertTrue(self.call("GET", "/api/health/live").json()["ok"])
            health = self.call("GET", "/api/health").json()
            self.assertFalse(health["ok"])
            self.assertFalse(health["database_detail"]["writable"])
        finally:
            db.rollback()
        self.assertTrue(self.call("GET", "/api/health").json()["ok"])
        self.assertEqual(db.execute("PRAGMA data_version").fetchone(), version)

    def test_health_reports_database_and_queue_details(self):
        response = self.call("GET", "/api/health")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["database"], "ok")
        self.assertEqual(payload["database_detail"]["quick_check"], "ok")
        self.assertTrue(payload["database_detail"]["writable"])
        self.assertIn("saturation", payload["queue"])
        self.assertIn("saturated", payload["queue"])
        self.assertIn(payload["external"]["tmdb"], ("configured", "not_configured"))


class AvatarEndpointTests(ApiSecurityTestCase):
    def test_unknown_channel_never_triggers_a_download(self):
        with mock.patch("backend.fastapi_app.cache_channel_avatar") as download:
            response = self.call("GET", "/api/channel-avatar/unknown_channel")
        self.assertEqual(response.status_code, 404, response.text)
        download.assert_not_called()

    def test_known_channel_downloads_once_and_is_rate_limited(self):
        seed_ingestion_event(self.database)  # creates channel_username "example_channel"
        cached = self.root / "example_channel.jpg"
        cached.write_bytes(b"\xff\xd8\xff")
        with mock.patch("backend.fastapi_app.cached_channel_avatar", return_value=None), mock.patch(
            "backend.fastapi_app.cache_channel_avatar", return_value=cached
        ) as download, mock.patch.dict(os.environ, {"MEDIA_AVATAR_FETCH_PER_MINUTE": "1"}):
            app = self._build_app()
            first = request(app, "GET", "/api/channel-avatar/example_channel")
            second = request(app, "GET", "/api/channel-avatar/example_channel")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 429, second.text)
        download.assert_called_once()


class AvatarNegativeCacheTests(ApiSecurityTestCase):
    def test_failed_download_is_not_retried_on_the_next_request(self):
        seed_ingestion_event(self.database)
        from backend import telegram_avatar

        calls = []

        def failing_fetch(username):
            calls.append(username)
            return None

        with mock.patch("backend.fastapi_app.cached_channel_avatar", return_value=None), mock.patch(
            "backend.telegram_avatar.fetch_public_channel_avatar", side_effect=failing_fetch
        ), mock.patch.object(telegram_avatar, "AVATAR_CACHE_DIR", Path(self.root) / "avatar-cache"), mock.patch.dict(
            os.environ, {"MEDIA_AVATAR_FETCH_PER_MINUTE": "10"}
        ):
            telegram_avatar._FAILED.clear()
            app = self._build_app()
            first = request(app, "GET", "/api/channel-avatar/example_channel")
            second = request(app, "GET", "/api/channel-avatar/example_channel")
            telegram_avatar._FAILED.clear()
        self.assertIn(first.status_code, (404, 429), first.text)
        self.assertIn(second.status_code, (404, 429), second.text)
        self.assertEqual(len(calls), 1, f"下载被重复触发：{calls}")


class ErrorTextTests(ApiSecurityTestCase):
    def test_internal_paths_and_sql_are_not_echoed(self):
        from backend.fastapi_app import public_error_text

        self.assertEqual(public_error_text(ValueError("年份筛选无效。")), "年份筛选无效。")
        for text in (
            f"no such table: /Users/liman/data/media.db",
            "Traceback (most recent call last): ...",
            "SELECT * FROM source_records",
            "/mnt/user/appdata/panbox/data/media.db is locked",
            "x" * 500,
        ):
            with self.subTest(text=text):
                self.assertEqual(public_error_text(ValueError(text)), "请求参数无效。")

    def test_route_value_error_is_sanitized(self):
        with mock.patch(
            "backend.fastapi_app.get_stats",
            side_effect=ValueError("/Users/liman/data/media.db: SELECT * FROM source_records"),
        ):
            response = self.call("GET", "/api/stats", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json(), {"error": "请求参数无效。"})
        self.assertNotIn("/Users/", response.text)
        self.assertNotIn("SELECT", response.text)

    def test_external_errors_are_sanitized(self):
        from backend.share115 import Share115Error
        from backend.tmdb import TmdbError

        client = mock.Mock()
        client.return_value.manual_search.side_effect = TmdbError(
            "upstream password=LEAKED /Users/secret.db", 502
        )
        with mock.patch("backend.fastapi_app.TmdbClient", client):
            response = self.call("GET", "/api/tmdb/search?q=test", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn("LEAKED", response.text)
        self.assertNotIn("/Users/", response.text)

        with mock.patch(
            "backend.fastapi_app.import_content",
            side_effect=Share115Error("upstream password=LEAKED /Users/secret.db"),
        ):
            response = self.call(
                "POST", "/api/import", body={"content": "x"}, headers=admin_headers(TOKEN)
            )
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn("LEAKED", response.text)
        self.assertNotIn("/Users/", response.text)

    def test_http_exception_details_are_sanitized(self):
        from fastapi import HTTPException

        with mock.patch(
            "backend.fastapi_app.get_stats",
            side_effect=HTTPException(400, "file:///Users/secret.db?password=LEAKED"),
        ):
            response = self.call("GET", "/api/stats", headers=admin_headers(TOKEN))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json(), {"error": "请求参数无效。"})


if __name__ == "__main__":
    unittest.main()

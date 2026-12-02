"""Unit tests for the response DTO whitelists (no HTTP involved)."""

from __future__ import annotations

import json
import unittest

from backend.api_dto import (
    admin_media_payload,
    public_config_payload,
    public_media_payload,
    public_source_payload,
)


def sample_item():
    return {
        "id": 7,
        "title": "样例作品",
        "normalized_title": "样例作品",
        "year": 2024,
        "media_type": "movie",
        "tmdb_id": 42,
        "tmdb_status": "matched",
        "resource_metadata_json": '{"secret": "x"}',
        "search_text": "内部检索值",
        "sources": [
            {
                "id": 3,
                "media_id": 7,
                "source_type": "115",
                "provider": "115",
                "source_key": "key",
                "raw_label": "样例资源",
                "raw_text": "完整原文 访问密码 abc123",
                "search_text": "内部检索值",
                "url": "https://115.com/s/abc?password=secrt",
                "metadata_json": '{"quality_tags": ["1080P"]}',
                "import_source_path": "/Users/someone/list.txt",
                "resource_class": "media",
                "tags_json": '["4K"]',
                "notes": "内部备注",
                "availability_status": "available",
                "last_check_error": "下载失败 password=abc123",
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        ],
        "candidates": [{"id": 1, "payload_json": "{}"}],
        "imdb_lookup": {"status": "located"},
        "original_messages": [
            {"id": "ing_1", "raw_text": "原文", "raw_json": '{"big": "payload"}'}
        ],
    }


class PublicPayloadTests(unittest.TestCase):
    def test_public_source_masks_links_and_internal_fields(self):
        payload = public_source_payload(sample_item()["sources"][0])
        for field in ("raw_text", "search_text", "metadata_json", "import_source_path", "notes", "url"):
            self.assertNotIn(field, payload)
        self.assertEqual(payload["access_code_masked"], "****")
        self.assertTrue(payload["has_access_code"])
        self.assertIn("****", payload["url_masked"])
        self.assertNotIn("secrt", str(payload))
        self.assertEqual(payload["tags"], ["4K"])
        self.assertNotIn("abc123", payload["last_check_error"])

    def test_public_source_never_includes_plaintext_links(self):
        payload = public_source_payload(sample_item()["sources"][0])
        self.assertNotIn("url", payload)
        self.assertNotIn("access_code", payload)
        self.assertNotIn("raw_text", payload)

    def test_public_media_payload_keeps_the_documented_envelope(self):
        payload = public_media_payload(sample_item())
        self.assertEqual(set(payload), {"media", "resources"})
        self.assertEqual(payload["media"]["title"], "样例作品")
        for field in ("candidates", "imdb_lookup", "original_messages", "search_text", "sources"):
            self.assertNotIn(field, payload["media"])
        self.assertEqual(len(payload["resources"]), 1)

    def test_public_config_has_no_database_path(self):
        class Client:
            configured = True
            auth_mode = "bearer"

        payload = public_config_payload(Client())
        self.assertNotIn("db_path", payload)
        self.assertEqual(payload["db_location"], "local-sqlite")
        self.assertTrue(payload["tmdb_configured"])


class AdminPayloadTests(unittest.TestCase):
    def test_admin_payload_drops_raw_bodies_but_keeps_links(self):
        item = admin_media_payload(sample_item())
        source = item["sources"][0]
        self.assertNotIn("raw_text", source)
        self.assertNotIn("search_text", source)
        self.assertEqual(source["url"], "https://115.com/s/abc?password=secrt")
        self.assertEqual(source["metadata_json"], '{"quality_tags": ["1080P"]}')
        self.assertNotIn("raw_json", item["original_messages"][0])
        self.assertEqual(item["original_messages"][0]["raw_text"], "原文")

    def test_admin_payload_redacts_original_message_text(self):
        source = sample_item()
        source["original_messages"][0]["raw_text"] = "原文 https://115.com/s/x?password=secrt"
        item = admin_media_payload(source)
        self.assertNotIn("secrt", item["original_messages"][0]["raw_text"])
        self.assertIn("****", item["original_messages"][0]["raw_text"])

    def test_admin_payload_does_not_mutate_input(self):
        item = sample_item()
        admin_media_payload(item)
        self.assertIn("raw_text", item["sources"][0])
        self.assertIn("raw_json", item["original_messages"][0])


if __name__ == "__main__":
    unittest.main()


class WebhookStatusPayloadTests(unittest.TestCase):
    """``webhook_status_payload`` is the only shape the bearer key can read."""

    def test_only_whitelisted_fields_survive(self):
        from backend.api_dto import webhook_status_payload

        event = {
            "id": "ing_1",
            "event_id": "telegram:1:2",
            "service": "telegram",
            "status": "imported",
            "received_at": "2026-01-01T00:00:00+00:00",
            "processed_at": None,
            "media_ids": [7],
            "raw_text": "原文 https://115.com/s/x?password=abcd",
            "raw_json": {"message": {"text": "x"}},
            "channel_username": "example_channel",
            "error": "Traceback …",
            "links": [
                {
                    "provider": "115",
                    "source_type": "115",
                    "status": "inserted",
                    "media_id": 7,
                    "url": "https://115.com/s/x?password=abcd",
                    "error": "boom",
                    "source_key": "115:https://115.com/s/x?password=abcd",
                }
            ],
        }
        payload = webhook_status_payload(event)
        self.assertEqual(
            set(payload),
            {"id", "event_id", "service", "status", "received_at", "processed_at", "media_ids", "links"},
        )
        self.assertEqual(set(payload["links"][0]), {"provider", "source_type", "status", "media_id"})
        self.assertNotIn("abcd", json.dumps(payload, ensure_ascii=False))

    def test_sender_controlled_strings_are_scrubbed_and_capped(self):
        from backend.api_dto import webhook_status_payload

        payload = webhook_status_payload(
            {
                "id": "ing_2",
                "event_id": "e",
                "service": "https://115.com/s/pwn?password=zzzz",
                "status": "imported",
                "links": [{"provider": "x" * 200, "source_type": "115", "status": "inserted", "media_id": 1}],
            }
        )
        self.assertNotIn("zzzz", json.dumps(payload, ensure_ascii=False))
        self.assertLessEqual(len(payload["links"][0]["provider"]), 40)

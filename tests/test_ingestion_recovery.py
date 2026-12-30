from __future__ import annotations

import io
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from backend import ingestion, resource_pages
from backend.importers import iter_share_sources
from backend.schema import connect, init_db
from backend.share115 import Share115Error


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "media.db"
        init_db(self.path)
        self.queue = ingestion.get_task_queue(self.path)
        self.addCleanup(ingestion.shutdown_task_queue, self.path)

    def send(self, text, *, name="test", auto_match=False, **source):
        event = ingestion.receive({"event_id": name, "source": source, "text": text},
                                  self.path, background=False, auto_match=auto_match)
        return ingestion.get_event(event["id"], self.path)

    def wait(self, event):
        self.assertTrue(self.queue.wait_idle(3))
        return ingestion.get_event(event["id"], self.path)

    def test_backoff_reaches_hourly_cap_without_spending_gate_budget(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch("backend.ingestion.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            for attempt, seconds in [(1, 30), (7, 1920), (8, 3600), (167, 3600)]:
                retry = datetime.fromisoformat(ingestion._retry_time(attempt))
                self.assertEqual((retry - now).total_seconds(), seconds)
            blocked = datetime.fromisoformat(ingestion._retry_time(0, gate_blocked=True))
            self.assertEqual((blocked - now).total_seconds(), 3600)

    def test_probe_and_reparse_persist_same_hourly_retry_and_stop_at_cap(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch("backend.ingestion.datetime", wraps=datetime) as clock, patch(
            "backend.ingestion.Share115Client.probe_share", side_effect=Share115Error("timeout")
        ) as probe:
            clock.now.return_value = now
            event = self.send("测试 https://115.com/s/retry")
            with connect(self.path) as db:
                db.execute("""INSERT INTO ingestion_links(ingestion_id, source_key, provider,source_type,url,status)
                              VALUES(?, 'missing', '115', '115', 'local', 'pending_validation')""", (event["id"],))
                db.execute("UPDATE ingestion_links SET validation_attempts=7, next_retry_at=NULL")
            ingestion._retry_event(event["id"], self.path)
            links = ingestion.get_event(event["id"], self.path)["links"]
            self.assertEqual(len(links), 2)
            for link in links:
                self.assertEqual(link["validation_attempts"], 8)
                self.assertEqual(link["next_retry_at"], "2026-01-01T01:00:00+00:00")
            ingestion._retry_event(event["id"], self.path)
            self.assertEqual(probe.call_count, 2)
            with connect(self.path) as db:
                db.execute("UPDATE ingestion_links SET validation_attempts=167")
            clock.now.return_value = now.replace(hour=1)
            ingestion._retry_event(event["id"], self.path)
            final = ingestion.get_event(event["id"], self.path)
            self.assertEqual(final["status"], "failed")
            for link in final["links"]:
                self.assertEqual((link["status"], link["validation_attempts"], link["next_retry_at"]), ("error", 168, None))

    def test_retry_confirming_invalid_share_discards_old_schedule(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch("backend.ingestion.datetime", wraps=datetime) as clock, patch(
            "backend.ingestion.Share115Client.probe_share",
            side_effect=[Share115Error("timeout"), Share115Error("已取消", errno=4100010)],
        ) as probe:
            clock.now.return_value = now
            event = self.send("测试 https://115.com/s/expired")
            self.assertIsNotNone(event["links"][0]["next_retry_at"])
            clock.now.return_value = now.replace(minute=1)
            ingestion._retry_event(event["id"], self.path)
            link = ingestion.get_event(event["id"], self.path)["links"][0]
            self.assertEqual((link["status"], link["next_retry_at"]), ("invalid", None))
            ingestion._retry_event(event["id"], self.path)
            self.assertEqual(probe.call_count, 2)

    def test_queued_restart_respects_saved_progress_and_disabled_matching(self):
        text = "\n".join(f"电影 https://115.com/s/{i}" for i in range(4))
        with patch("backend.ingestion.get_task_queue"):
            event = ingestion.receive({"event_id": "restart", "text": text}, self.path, auto_match=False)
        with connect(self.path) as db:
            for source, state in zip(iter_share_sources(text), ["validated", "pending_validation", "invalid"]):
                db.execute("""INSERT INTO ingestion_links(ingestion_id,source_key,provider,source_type,url,status,next_retry_at)
                              VALUES(?,?,'115','115',?,?,?)""", (event["id"], source.source_key, source.url, state,
                                                                "2099" if state == "pending_validation" else None))
        with patch("backend.ingestion._auto_match_media") as match, patch("backend.ingestion.Share115Client.probe_share") as probe:
            self.assertEqual(ingestion.resume_queued_ingestions(db_path=self.path)["queued"], 1)
            current = self.wait(event)
            self.assertEqual(current["status"], "pending_validation")
            self.assertEqual([x["status"] for x in current["links"]], ["inserted", "pending_validation", "invalid", "inserted"])
            probe.assert_called_once_with("https://115.com/s/3")
            self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 0)
            with connect(self.path) as db:
                db.execute("UPDATE ingestion_links SET next_retry_at=NULL WHERE status='pending_validation'")
            self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 1)
            current = self.wait(event)
            self.assertEqual(current["status"], "imported")
            self.assertEqual(probe.call_count, 2)
            match.assert_not_called()

    def test_reconcile_interrupted_finalization_without_reprobe(self):
        with patch("backend.ingestion.Share115Client.probe_share") as probe:
            event = self.send("星云 https://115.com/s/example")
            with connect(self.path) as db:
                db.execute("UPDATE ingestion_events SET status='pending_validation',media_ids_json='[]' WHERE id=?", (event["id"],))
            self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 1)
            current = self.wait(event)
            self.assertEqual(current["status"], "imported")
            self.assertEqual(current["media_ids"], event["media_ids"])
            self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 0)
            probe.assert_called_once()

    def test_restart_after_import_commit_matches_pending_work_without_reimport(self):
        with patch("backend.ingestion.Share115Client.probe_share") as probe,              patch("backend.ingestion._auto_match_media") as match:
            event = self.send("星云 https://115.com/s/example", auto_match=True)
            match.reset_mock()
            with connect(self.path) as db:
                db.execute("UPDATE ingestion_events SET status='queued',media_ids_json='[]' WHERE id=?", (event["id"],))
            self.assertEqual(ingestion.resume_queued_ingestions(db_path=self.path)["queued"], 1)
            self.assertEqual(self.wait(event)["status"], "imported")
            match.assert_called_once_with(set(event["media_ids"]), self.path)
            probe.assert_called_once()
            with connect(self.path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM imports").fetchone()[0], 1)

    def test_multiple_links_and_codes_are_local_and_repeats_cost_one_attempt(self):
        text = ("星光 (2025) https://115.com/s/a 提取码：aaaa https://123pan.com/s/b 提取码：bbbb，"
                "https://guangyapan.com/s/c;https://115.com/s/a?password=aaaa")
        with patch("backend.ingestion.Share115Client.probe_share", side_effect=Share115Error("timeout")) as one, \
             patch("backend.ingestion.Share123Client.probe_share") as two, \
             patch("backend.ingestion.ShareGuangyaClient.probe_share") as three:
            event = self.send(text)
        one.assert_called_once_with("https://115.com/s/a?password=aaaa")
        two.assert_called_once_with("https://123pan.com/s/b?pwd=bbbb")
        three.assert_called_once_with("https://guangyapan.com/s/c")
        self.assertEqual(len(event["links"]), 3)
        self.assertEqual(event["links"][0]["validation_attempts"], 1)
        self.assertEqual(event["raw_text"], text)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_records").fetchone()[0], 2)
        more = list(iter_share_sources("🎬 星光\n🔗 https://115.com/s/one?password=abcd\n🔗 https://123pan.com/s/two"))
        self.assertEqual(more[1].url, "https://123pan.com/s/two")

    def test_page_timeout_is_retryable_without_links_and_manual_retry_is_off_thread(self):
        with patch("backend.resource_pages.fetch_resource_page", side_effect=TimeoutError):
            event = self.send("https://telegra.ph/one")
        self.assertEqual(event["status"], "pending_validation")
        self.assertIn("资源页", event["error"])
        self.assertTrue(event["retryable_pages"])
        self.assertEqual(event["links"], [])
        self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 0)
        threads = []

        def fetch(*args, **kwargs):
            threads.append(threading.get_ident())
            return "恢复", "https://115.com/s/ok"

        with patch("backend.resource_pages.fetch_resource_page", side_effect=fetch), \
             patch("backend.ingestion.Share115Client.probe_share"), patch("backend.ingestion._auto_match_media") as match:
            self.assertEqual(ingestion.retry_ingestion_event(event["id"], self.path)["queued"], 1)
            self.assertEqual(self.wait(event)["status"], "imported")
            self.assertEqual(len(threads), 1)
            self.assertNotEqual(threads[0], threading.get_ident())
            match.assert_not_called()

    def test_nested_page_partial_success_retains_links_and_only_retries_due_page(self):
        results = [("第一部", "https://115.com/s/one\nhttps://telegra.ph/two"), TimeoutError(),
                   ("第二部", "https://115.com/s/two")]
        with patch("backend.resource_pages.fetch_resource_page", side_effect=results) as fetch, \
             patch("backend.ingestion.Share115Client.probe_share") as probe:
            event = self.send("片名 https://115.com/s/direct\nhttps://telegra.ph/one")
            self.assertEqual(event["status"], "pending_validation")
            self.assertEqual(len(event["links"]), 2)
            with connect(self.path) as db:
                db.execute("UPDATE ingestion_pages SET next_retry_at=NULL WHERE status='pending'")
            self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 1)
            current = self.wait(event)
            self.assertEqual(current["status"], "imported")
            self.assertEqual([x["status"] for x in current["links"]], ["inserted"] * 3)
            self.assertEqual([x.args[0].split("/")[-1] for x in fetch.call_args_list], ["one", "two", "two"])
            self.assertEqual([x.args[0].split("/")[-1] for x in probe.call_args_list], ["direct", "one", "two"])

    def test_page_failure_budget_and_legacy_ignored_manual_retry(self):
        with patch("backend.resource_pages.fetch_resource_page", side_effect=TimeoutError), \
             patch("backend.resource_pages.MAX_PAGE_ATTEMPTS", 1):
            event = self.send("https://telegra.ph/legacy")
        self.assertEqual(event["status"], "failed")
        self.assertEqual(ingestion.retry_pending_validations(db_path=self.path)["queued"], 0)
        with connect(self.path) as db:
            db.execute("DELETE FROM ingestion_pages")
            db.execute("UPDATE ingestion_events SET status='ignored'")
        with patch("backend.resource_pages.fetch_resource_page", return_value=("片名", "https://115.com/s/ok")), \
             patch("backend.ingestion.Share115Client.probe_share"):
            self.assertEqual(ingestion.retry_ingestion_event(event["id"], self.path)["queued"], 1)
            self.assertEqual(self.wait(event)["status"], "imported")

    def test_avatar_disk_failure_does_not_change_import_or_trigger_matching_twice(self):
        with patch("backend.ingestion.cache_channel_avatar", side_effect=OSError("disk")), \
             patch("backend.ingestion.Share115Client.probe_share"), patch("backend.ingestion._auto_match_media") as match, \
             self.assertLogs("backend.ingestion", level="WARNING") as logs:
            event = self.send("月光 https://115.com/s/a", auto_match=True, channel_username="Example")
        self.assertEqual(event["status"], "imported")
        self.assertEqual(event["links"][0]["status"], "inserted")
        self.assertIsNone(event["error"])
        self.assertIn(event["id"], logs.output[0])
        match.assert_called_once()

    def test_avatar_cache_does_not_rewrite_history(self):
        with patch("backend.ingestion.cache_channel_avatar", return_value=Path("image.jpg")), \
             patch("backend.ingestion.Share115Client.probe_share"):
            self.send("影片 https://115.com/s/a", name="old", channel_username="Example")
            with connect(self.path) as db:
                db.execute("""CREATE TRIGGER no_rewrite BEFORE UPDATE OF channel_avatar_url ON ingestion_events
                              WHEN old.event_id='old' BEGIN SELECT RAISE(ABORT,'changed'); END""")
            current = self.send("影片 https://115.com/s/b", name="new", channel_username="Example")
            self.assertEqual(current["channel_avatar_url"], "/api/channel-avatar/Example")


class ExpansionLimitTests(unittest.TestCase):
    def test_page_count_depth_and_cycles(self):
        def fetch(url, **kwargs):
            return "资源", f"https://telegra.ph/root\n{url}x\n{url}y"

        for limit, depth, expected in [(3, 10, 3), (10, 1, 3)]:
            progress = {}
            with patch.object(resource_pages, "MAX_PAGES", limit), patch.object(resource_pages, "MAX_DEPTH", depth), \
                 patch.object(resource_pages, "fetch_resource_page", side_effect=fetch) as grab:
                resource_pages.expand_resource_pages("https://telegra.ph/root", progress=progress)
            self.assertEqual(grab.call_count, expected)
            self.assertIn("limit", {p.status for p in progress.values()})

    def test_expansion_time_and_cumulative_bytes_are_bounded(self):
        text = "https://telegra.ph/a https://telegra.ph/b"
        with patch.object(resource_pages, "MAX_SECONDS", 0), patch.object(resource_pages, "urlopen") as opener:
            progress = {}
            resource_pages.expand_resource_pages(text, progress=progress)
            opener.assert_not_called()
            self.assertTrue(all(p.status == "pending" and p.next_retry_at for p in progress.values()))
        with patch.object(resource_pages, "MAX_TOTAL_BYTES", 15), \
             patch.object(resource_pages, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(b"x" * 10)) as opener:
            progress = {}
            resource_pages.expand_resource_pages(text, progress=progress)
            self.assertEqual([p.status for p in progress.values()], ["done", "error"])
            self.assertEqual(opener.call_count, 2)

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from backend.repository import get_media, import_content, link_tmdb, list_media
from backend.schema import connect
from backend.share115 import CANCELLED_ERRNO, INVALID_LINK_ERRNO, Share115Client, Share115Error, ShareRequestGate, enrich_media_share_sources
from backend.share_audit import audit_path, audit_share_links, audit_status, pause_audit, prune_audit_backups


class ShareRequestGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "gate.json"
        self.gate = ShareRequestGate(self.path)

    def test_interval_is_shared_by_separate_client_instances(self):
        with patch("backend.share115.time.time", return_value=100), patch("backend.share115.time.sleep") as sleep:
            with self.gate.request():
                pass
            with ShareRequestGate(self.path).request():
                pass
            sleep.assert_called_once_with(5)

    def test_interval_counts_from_request_start_not_completion(self):
        # 5 秒从请求发起时开始算：请求本身耗时 10 秒，下一档仍按发起时刻 +5 秒。
        clock = {"now": 100.0}

        with patch("backend.share115.time.time", side_effect=lambda: clock["now"]):
            with self.gate.request():
                clock["now"] = 110.0  # 请求返回耗时 10 秒
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["next_at"], 105)

    def test_slow_request_does_not_delay_the_next_slot(self):
        # 上一次请求耗时 10 秒时，下一次调用不该再额外等 5 秒（旧实现会等）。
        clock = {"now": 100.0}
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock["now"] += seconds

        with patch("backend.share115.time.time", side_effect=lambda: clock["now"]), patch(
            "backend.share115.time.sleep", side_effect=sleep
        ):
            with self.gate.request():
                clock["now"] = 110.0
            with ShareRequestGate(self.path).request():
                pass
        self.assertEqual(sleeps, [])
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["next_at"], 115)

    def test_risk_signal_latches_across_clients_without_sleep_or_retry(self):
        with self.assertRaises(Share115Error), self.gate.request():
            raise Share115Error("blocked", risk_control=True)
        with patch("backend.share115.time.sleep") as sleep:
            with self.assertRaises(Share115Error), ShareRequestGate(self.path).request():
                self.fail("must not send another request")
            sleep.assert_not_called()
        self.assertTrue(json.loads(self.path.read_text())["paused"])

    def test_corrupted_state_fails_closed(self):
        self.path.write_text("broken", encoding="utf-8")
        with self.assertRaises(Share115Error), self.gate.request():
            self.fail("corrupt protection state must not permit network traffic")

    def test_probe_only_requests_one_root_entry(self):
        client = Share115Client(gate=self.gate)
        client._fetch_page = Mock(return_value={"list": []})
        client.probe_share("https://115.com/s/example?password=abcd")
        self.assertEqual(client._fetch_page.call_count, 1)
        self.assertEqual(client._fetch_page.call_args.kwargs["limit"], 1)
        self.assertEqual(client._fetch_page.call_args.kwargs["cid"], "0")

    def test_restrictions_and_html_are_not_cancellation(self):
        for code in (401, 403, 405, 429):
            self.path.unlink(missing_ok=True)
            with patch("backend.share115.urlopen", side_effect=HTTPError("https://115.com", code, "blocked", {}, None)):
                with self.assertRaises(Share115Error) as error:
                    Share115Client(gate=self.gate).probe_share("https://115.com/s/example")
                self.assertTrue(error.exception.risk_control)
                self.assertNotEqual(error.exception.errno, CANCELLED_ERRNO)
        self.path.unlink()
        with patch("backend.share115.urlopen", return_value=io.BytesIO(b"<!doctype html>captcha")):
            with self.assertRaises(Share115Error) as error:
                Share115Client(gate=self.gate).probe_share("https://115.com/s/example")
            self.assertTrue(error.exception.risk_control)

    def test_business_cancellation_and_password_errors_do_not_latch_gate(self):
        for code in (CANCELLED_ERRNO, INVALID_LINK_ERRNO, 4100008, 4100012):
            self.path.unlink(missing_ok=True)
            with patch("backend.share115.urlopen", return_value=io.BytesIO(json.dumps({"state": False, "errno": code, "error": "unavailable"}).encode())):
                with self.assertRaises(Share115Error) as error:
                    Share115Client(gate=self.gate).probe_share("https://115.com/s/example")
            self.assertEqual(error.exception.errno, code)
            self.assertFalse(error.exception.risk_control)
            self.assertFalse(json.loads(self.path.read_text()).get("paused", False))

    def test_unknown_api_errors_stop_requests_without_guessing_cancellation(self):
        with patch("backend.share115.urlopen", return_value=io.BytesIO(b'{"state":false,"errno":911,"error":"unknown"}')):
            with self.assertRaises(Share115Error) as error:
                Share115Client(gate=self.gate).probe_share("https://115.com/s/example")
            self.assertTrue(error.exception.risk_control)
        self.assertEqual(json.loads(self.path.read_text())["last_error_errno"], 911)


class ShareGateRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "gate.json"
        self.gate = ShareRequestGate(self.path)

    def test_status_reports_pause_and_resume_clears_it(self):
        self.assertEqual(self.gate.status(), {"paused": False})
        with self.assertRaises(Share115Error):
            with self.gate.request():
                raise Share115Error("访问受限", 990001, risk_control=True)
        status = self.gate.status()
        self.assertEqual((status["paused"], status["reason"], status["last_error_errno"]), (True, "access_restriction", 990001))
        self.assertIsNotNone(status["paused_at"])

        with patch("backend.share115.time.time", return_value=1000):
            self.assertEqual(self.gate.resume(), {"paused": False})
        # 恢复后的第一次请求仍要等满一个间隔，不会立刻连发。
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["next_at"], 1005)
        with patch("backend.share115.time.time", return_value=1010), patch("backend.share115.time.sleep") as sleep:
            with self.gate.request():
                pass
            sleep.assert_not_called()

    def test_resume_repairs_an_unreadable_state_file(self):
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.gate.status()["reason"], "state_unreadable")
        self.assertEqual(self.gate.resume(), {"paused": False})
        with patch("backend.share115.time.sleep"):
            with self.gate.request():
                pass


class AuditBackupRetentionTests(unittest.TestCase):
    def test_only_the_three_newest_audit_backups_are_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "media.db"
            for stamp in (100, 200, 300, 400, 500):
                (Path(directory) / f"media-before-share-audit-{stamp}.db").write_text("backup", encoding="utf-8")
            unrelated = [Path(directory) / "media.db", Path(directory) / "media-before-share-audit-notes.db", Path(directory) / "other-before-share-audit-50.db"]
            for path in unrelated:
                path.write_text("keep", encoding="utf-8")

            self.assertEqual(prune_audit_backups(db_path), 2)

            remaining = sorted(path.name for path in Path(directory).glob("media-before-share-audit-[0-9]*.db"))
            self.assertEqual(remaining, [f"media-before-share-audit-{stamp}.db" for stamp in (300, 400, 500)])
            self.assertTrue(all(path.exists() for path in unrelated))


class ShareAuditTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "media.db"
        import_content("First (2025) https://115.com/s/a\nSecond (2025) https://115.com/s/b", "test.txt", db_path=self.db)
        self.first = list_media(query="First", db_path=self.db)["items"][0]["id"]

    def client(self, outcomes):
        return Mock(spec=Share115Client, probe_share=Mock(side_effect=outcomes))

    def run_audit(self, client, **kwargs):
        return audit_share_links(self.db, client=client, cooldown=0, **kwargs)

    def test_full_pass_checks_matched_and_pending_and_preserves_metadata(self):
        link_tmdb(self.first, {"tmdb_id": 7, "media_type": "movie", "title": "First"}, 1, "manual", self.db)
        result = self.run_audit(self.client([Share115Error("cancelled", CANCELLED_ERRNO), None]))
        self.assertEqual(result["status"], "complete")
        self.assertEqual((result["processed"], result["removed"], result["available"]), (2, 1, 1))
        item = get_media(self.first, self.db)
        self.assertEqual((item["tmdb_id"], item["tmdb_status"], item["source_count"]), (7, "matched", 0))
        self.assertEqual(len(list(self.db.parent.glob("media-before-share-audit-*.db"))), 1)
        self.assertNotIn("https://", audit_path(self.db).read_text())
        self.assertNotIn("queue", result)

    def test_imported_scope_skips_links_validated_during_ingestion(self):
        with connect(self.db) as db:
            source_key = db.execute("SELECT source_key FROM source_records ORDER BY id LIMIT 1").fetchone()[0]
            db.execute(
                """INSERT INTO ingestion_events (id, event_id, service, raw_text, status, received_at)
                   VALUES ('evt-1', 'evt-1', 'test', 'First (2025) https://115.com/s/a', 'imported', '2026-01-01T00:00:00+00:00')"""
            )
            db.execute(
                """INSERT INTO ingestion_links (ingestion_id, source_key, provider, source_type, url)
                   VALUES ('evt-1', ?, '115', '115', 'https://115.com/s/a')""",
                (source_key,),
            )
        client = self.client([None])
        result = self.run_audit(client, imported_only=True)
        self.assertEqual((result["scope"], result["total"], result["processed"]), ("imported", 1, 1))
        self.assertEqual(client.probe_share.call_count, 1)

    def test_successful_probe_writes_back_availability(self):
        result = self.run_audit(self.client([None, None]))
        self.assertEqual((result["status"], result["available"]), ("complete", 2))
        with connect(self.db) as db:
            rows = db.execute(
                "SELECT availability_status, last_checked_at, last_check_error FROM source_records"
            ).fetchall()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["availability_status"], "available")
            self.assertTrue(row["last_checked_at"])
            self.assertIsNone(row["last_check_error"])

    def test_risk_stops_immediately_without_deleting_or_overwriting_snapshot(self):
        metadata = json.dumps({"share_snapshot": {"version": 2, "status": "ok", "names": ["kept"]}})
        with connect(self.db) as db:
            db.execute("UPDATE source_records SET metadata_json=?", (metadata,))
        client = self.client([Share115Error("blocked", risk_control=True)])
        result = self.run_audit(client)
        self.assertEqual((result["status"], result["processed"], result["removed"]), ("paused_risk", 0, 0))
        self.assertEqual(client.probe_share.call_count, 1)
        with connect(self.db) as db:
            self.assertTrue(all(row[0] == metadata for row in db.execute("SELECT metadata_json FROM source_records")))

    def test_transient_error_is_retained_and_never_retried_automatically(self):
        client = self.client([Share115Error("timeout")])
        result = self.run_audit(client)
        self.assertEqual((result["status"], result["removed"]), ("paused_error", 0))
        self.assertEqual(client.probe_share.call_count, 1)

    def test_resume_continues_only_unfinished_links(self):
        self.run_audit(self.client([None, Share115Error("timeout")]))
        with self.assertRaises(ValueError):
            self.run_audit(self.client([]))
        client = self.client([None])
        result = self.run_audit(client, resume=True)
        self.assertEqual((result["status"], result["processed"]), ("complete", 2))
        client.probe_share.assert_called_once_with("https://115.com/s/b")

    def test_wrong_password_preserves_source_and_does_not_stop_other_checks(self):
        result = self.run_audit(self.client([Share115Error("password", 4100008), Share115Error("missing", 4100012)]))
        self.assertEqual((result["status"], result["protected"], result["removed"]), ("complete", 2, 0))

    def test_explicit_invalid_link_is_removed_and_scan_continues(self):
        link_tmdb(self.first, {"tmdb_id": 7, "media_type": "movie", "title": "First"}, 1, "manual", self.db)
        result = self.run_audit(self.client([Share115Error("Link invalid", INVALID_LINK_ERRNO), None]))
        self.assertEqual((result["status"], result["processed"], result["removed"], result["available"]), ("complete", 2, 1, 1))
        self.assertEqual((get_media(self.first, self.db)["tmdb_id"], get_media(self.first, self.db)["source_count"]), (7, 0))

    def test_unknown_error_code_is_recorded_without_authorizing_deletion(self):
        result = self.run_audit(self.client([Share115Error("Unknown error", 911, risk_control=True)]))
        self.assertEqual((result["status"], result["removed"], result["last_error_errno"]), ("paused_risk", 0, 911))

    def test_explicit_risk_signal_overrules_even_an_invalid_link_code(self):
        result = self.run_audit(self.client([Share115Error("captcha", INVALID_LINK_ERRNO, risk_control=True)]))
        self.assertEqual((result["status"], result["removed"]), ("paused_risk", 0))

    def test_cancelled_unconfirmed_orphan_is_removed_but_ed2k_survives(self):
        import_content("ed2k://|file|First.2025.mkv|100|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/", "ed2k", db_path=self.db)
        result = self.run_audit(self.client([Share115Error("cancelled", CANCELLED_ERRNO)] * 2))
        self.assertEqual((result["removed"], result["media_removed"]), (2, 1))
        self.assertEqual(get_media(self.first, self.db)["sources"][0]["source_type"], "ed2k")
        with connect(self.db) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_pause_request_stops_before_the_next_link(self):
        def probe(url):
            pause_audit(self.db)
        client = self.client(probe)
        result = self.run_audit(client)
        self.assertEqual((result["status"], result["processed"]), ("paused", 1))
        self.assertEqual(client.probe_share.call_count, 1)

    def test_deletion_uses_existing_concurrency_guards(self):
        def probe(url):
            with connect(self.db) as db:
                db.execute("UPDATE source_records SET metadata_json=? WHERE url=?", (json.dumps({"updated": True}), url))
            raise Share115Error("cancelled", CANCELLED_ERRNO)
        result = self.run_audit(self.client(probe))
        self.assertEqual(result["removed"], 0)

    def test_enrichment_preserves_good_snapshot_and_stops_on_risk(self):
        with connect(self.db) as db:
            db.execute("UPDATE source_records SET metadata_json=?", (json.dumps({"share_snapshot": {"status": "ok", "version": 2}}),))
        client = Mock(spec=Share115Client, fetch_snapshot=Mock(side_effect=Share115Error("blocked", risk_control=True)))
        with self.assertRaises(Share115Error):
            enrich_media_share_sources(self.first, db_path=self.db, force=True, client=client)
        item = get_media(self.first, self.db)
        self.assertEqual(json.loads(item["sources"][0]["metadata_json"])["share_snapshot"]["status"], "ok")

    def test_empty_audit_finishes_and_idle_status_is_safe(self):
        self.assertEqual(audit_status(self.db)["status"], "idle")
        with connect(self.db) as db:
            db.execute("DELETE FROM source_records")
        client = self.client([])
        self.assertEqual(self.run_audit(client)["status"], "complete")
        client.probe_share.assert_not_called()


if __name__ == "__main__":
    unittest.main()

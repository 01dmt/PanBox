from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from backend import ingestion
from backend.ingestion import (
    UNREPRODUCIBLE_LINK_REASON,
    VALIDATION_MAX_ATTEMPTS,
    get_event,
    receive,
    recover_queued_events,
    reprocess_ignored,
    retry_pending_validations,
)
from backend.schema import connect, init_db
from backend.share115 import Share115Error

ED2K = "ed2k://|file|Movie.2024.1080p.mkv|20|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/"
OLD = "2026-01-01T00:00:00+00:00"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class IngestionRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "media.db"
        init_db(self.db_path)
        matcher = patch("backend.ingestion._auto_match_media", return_value={})
        matcher.start()
        self.addCleanup(matcher.stop)

    def seed_event(self, ingestion_id: str, text: str, *, status: str = "queued", received_at: str = OLD, processed_at: str | None = None) -> None:
        with connect(self.db_path) as db:
            db.execute(
                "INSERT INTO ingestion_events(id,event_id,service,raw_text,status,received_at,processed_at) VALUES(?,?, 'telegram', ?, ?, ?, ?)",
                (ingestion_id, f"event-{ingestion_id}", text, status, received_at, processed_at),
            )

    def seed_link(self, ingestion_id: str, url: str, *, status: str = "pending_validation", attempts: int = 0, next_retry_at: str | None = None) -> None:
        with connect(self.db_path) as db:
            db.execute(
                "INSERT INTO ingestion_links(ingestion_id,source_key,provider,source_type,url,status,validation_attempts,next_retry_at)"
                " VALUES(?,?, '115', '115', ?, ?, ?, ?)",
                (ingestion_id, f"115:{url}", url, status, attempts, next_retry_at),
            )

    def wait_for(self, ingestion_id: str, predicate, message: str) -> dict:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            event = get_event(ingestion_id, self.db_path)
            if event and predicate(event):
                return event
            time.sleep(0.01)
        self.fail(message)

    # ---------- 停在 queued 的事件 ----------

    def test_orphaned_queued_event_is_processed_by_recovery(self) -> None:
        self.seed_event("ing_orphan", f"🎬 电影 (2024)\n{ED2K}")
        self.assertEqual(recover_queued_events(db_path=self.db_path), {"queued": 1})
        event = self.wait_for("ing_orphan", lambda item: item["status"] != "queued", "orphaned event stayed queued")
        self.assertEqual(event["status"], "imported")
        self.assertEqual(event["links"][0]["status"], "inserted")

    def test_recent_or_active_queued_events_are_left_alone(self) -> None:
        self.seed_event("ing_recent", f"🎬 电影 (2024)\n{ED2K}", received_at=now())
        self.seed_event("ing_active", f"🎬 另一部 (2023)\n{ED2K}")
        with ingestion._ACTIVE_LOCK:
            ingestion._ACTIVE_EVENTS.add("ing_active")
        self.addCleanup(ingestion._ACTIVE_EVENTS.discard, "ing_active")
        self.assertEqual(recover_queued_events(db_path=self.db_path), {"queued": 0})
        self.assertEqual(get_event("ing_recent", self.db_path)["status"], "queued")

    def test_redelivery_resumes_a_stale_queued_event(self) -> None:
        self.seed_event("ing_stale", f"🎬 电影 (2024)\n{ED2K}")
        result = receive(
            {"event_id": "event-ing_stale", "source": {"service": "telegram"}, "message": {"text": "重投内容不覆盖已存正文"}},
            self.db_path, background=False,
        )
        self.assertEqual((result["id"], result["status"], result["duplicate"]), ("ing_stale", "imported", True))

    def test_redelivery_of_a_fresh_queued_event_is_only_a_duplicate(self) -> None:
        body = {"event_id": "fresh", "source": {"service": "telegram"}, "message": {"text": f"🎬 电影 (2024)\n{ED2K}"}}
        with patch("backend.ingestion.process") as process:
            first = receive(body, self.db_path)
            deadline = time.monotonic() + 2
            while not process.called and time.monotonic() < deadline:
                time.sleep(0.01)
            second = receive(body, self.db_path)
            time.sleep(0.05)
            self.assertEqual(process.call_count, 1)
        self.assertEqual((second["id"], second["status"], second["duplicate"]), (first["id"], "queued", True))

    # ---------- 待校验链接的重试 ----------

    def test_link_that_cannot_be_re_extracted_backs_off_instead_of_spinning(self) -> None:
        self.seed_event("ing_page", "📺 某剧\n查看资源 https://telegra.ph/demo-01-01", status="pending_validation")
        self.seed_link("ing_page", "https://115cdn.com/s/zzz?password=abcd", attempts=3, next_retry_at="2020-01-01T00:00:00+00:00")
        fetches = []
        with patch("backend.ingestion.expand_resource_pages", side_effect=lambda text, **_: (fetches.append(1), text)[1]):
            for _ in range(3):
                self.assertEqual(retry_pending_validations(db_path=self.db_path), {"queued": 0})
        link = get_event("ing_page", self.db_path)["links"][0]
        self.assertEqual(len(fetches), 1)
        self.assertEqual((link["status"], link["validation_attempts"], link["validation_error"]), ("pending_validation", 4, UNREPRODUCIBLE_LINK_REASON))
        self.assertGreater(link["next_retry_at"], now())

    def test_link_that_never_comes_back_stops_at_the_attempt_cap(self) -> None:
        self.seed_event("ing_cap", "📺 某剧\n查看资源 https://telegra.ph/demo-01-01", status="pending_validation")
        self.seed_link("ing_cap", "https://115cdn.com/s/zzz?password=abcd", attempts=VALIDATION_MAX_ATTEMPTS - 1)
        with patch("backend.ingestion.expand_resource_pages", side_effect=lambda text, **_: text):
            retry_pending_validations(db_path=self.db_path)
        event = get_event("ing_cap", self.db_path)
        self.assertEqual(event["links"][0]["status"], "error")
        self.assertEqual(event["status"], "failed")
        self.assertIn("已停止自动重试", event["error"])

    def test_busy_events_do_not_occupy_the_retry_slots(self) -> None:
        for name in ("first", "second"):
            url = f"https://115cdn.com/s/{name}?password=abcd"
            self.seed_event(f"ing_{name}", f"🎬 电影{name} (2024) {url}", status="pending_validation", received_at=OLD if name == "first" else "2026-01-02T00:00:00+00:00")
            self.seed_link(f"ing_{name}", url)
        with ingestion._PROCESSING_LOCK:
            ingestion._PROCESSING_EVENTS.add("ing_first")
        self.addCleanup(ingestion._PROCESSING_EVENTS.discard, "ing_first")
        with patch("backend.ingestion.Share115Client.probe_share"):
            self.assertEqual(retry_pending_validations(limit=1, db_path=self.db_path), {"queued": 1})
            event = self.wait_for("ing_second", lambda item: item["status"] != "pending_validation", "later event was starved")
        self.assertEqual(event["status"], "imported")

    def test_link_interrupted_between_validation_and_import_is_resumed(self) -> None:
        url = "https://115cdn.com/s/half?password=abcd"
        self.seed_event("ing_half", f"🎬 电影 (2024) {url}", status="pending_validation")
        self.seed_link("ing_half", url, status="validated")
        with patch("backend.ingestion.Share115Client.probe_share"):
            self.assertEqual(retry_pending_validations(db_path=self.db_path), {"queued": 1})
            event = self.wait_for("ing_half", lambda item: item["status"] != "pending_validation", "validated link stayed stuck")
        self.assertEqual((event["status"], event["links"][0]["status"]), ("imported", "inserted"))

    # ---------- 事件状态 ----------

    def test_partial_success_stays_imported_when_the_remaining_link_turns_invalid(self) -> None:
        good, bad = "https://115cdn.com/s/good?password=abcd", "https://115cdn.com/s/bad?password=abcd"

        def first_probe(_client, url):
            if "bad" in url:
                raise Share115Error("timeout")

        with patch("backend.ingestion.Share115Client.probe_share", autospec=True, side_effect=first_probe):
            first = receive(
                {"event_id": "partial", "source": {"service": "telegram"}, "message": {"text": f"🎬 电影甲 (2024) {good}\n🎬 电影乙 (2023) {bad}"}},
                self.db_path,
            )
            event = self.wait_for(first["id"], lambda item: item["status"] != "queued", "event remained queued")
        self.assertEqual(event["status"], "pending_validation")
        with connect(self.db_path) as db:
            db.execute("UPDATE ingestion_links SET next_retry_at=NULL WHERE ingestion_id=? AND status='pending_validation'", (first["id"],))
        with patch("backend.ingestion.Share115Client.probe_share", side_effect=Share115Error("密码错误", 4100008)):
            retry_pending_validations(db_path=self.db_path)
            event = self.wait_for(first["id"], lambda item: item["status"] != "pending_validation", "retry did not finish")
        self.assertEqual(sorted(link["status"] for link in event["links"]), ["inserted", "invalid"])
        self.assertEqual(event["status"], "imported")
        self.assertEqual(event["error"], "密码错误")

    def test_import_failure_reason_is_kept_on_the_link(self) -> None:
        with patch("backend.repository.ensure_media", side_effect=RuntimeError("磁盘已满")):
            result = receive(
                {"event_id": "boom", "source": {"service": "telegram"}, "message": {"text": f"🎬 电影 (2024)\n{ED2K}"}},
                self.db_path, background=False,
            )
        event = get_event(result["id"], self.db_path)
        self.assertEqual((event["status"], event["error"]), ("failed", "磁盘已满"))
        self.assertEqual((event["links"][0]["status"], event["links"][0]["error"]), ("error", "磁盘已满"))

    # ---------- 重新识别 ----------

    def test_reprocess_rotates_and_skips_events_with_only_dead_links(self) -> None:
        self.seed_event("ing_seen", "没有资源的消息一", status="ignored", processed_at="2026-03-01T00:00:00+00:00")
        self.seed_event("ing_waiting", "没有资源的消息二", status="ignored", received_at="2026-02-01T00:00:00+00:00", processed_at="2026-02-02T00:00:00+00:00")
        self.seed_event("ing_dead", "🎬 电影 (2024) https://115cdn.com/s/dead?password=abcd", status="failed", processed_at=OLD)
        self.seed_link("ing_dead", "https://115cdn.com/s/dead?password=abcd", status="invalid")
        with patch("backend.ingestion.process") as process:
            self.assertEqual(reprocess_ignored(limit=1, db_path=self.db_path), {"queued": 1})
            deadline = time.monotonic() + 2
            while not process.called and time.monotonic() < deadline:
                time.sleep(0.01)
        # 最久没处理过的排在前面；只剩失效链接的失败记录不在“重新识别”范围内。
        self.assertEqual(process.call_args.args[0], "ing_waiting")

    def test_reprocess_does_not_probe_dead_or_already_imported_links(self) -> None:
        good, bad = "https://115cdn.com/s/good?password=abcd", "https://115cdn.com/s/bad?password=abcd"

        def first_probe(_client, url):
            if "bad" in url:
                raise Share115Error("分享已取消", 4100010)

        with patch("backend.ingestion.Share115Client.probe_share", autospec=True, side_effect=first_probe):
            first = receive(
                {"event_id": "mixed", "source": {"service": "telegram"}, "message": {"text": f"🎬 电影甲 (2024) {good}\n🎬 电影乙 (2023) {bad}"}},
                self.db_path, background=False,
            )
        self.assertEqual(first["status"], "imported")
        with connect(self.db_path) as db:
            db.execute("UPDATE ingestion_events SET status='ignored' WHERE id=?", (first["id"],))
        with patch("backend.ingestion.Share115Client.probe_share") as probe:
            self.assertEqual(reprocess_ignored(db_path=self.db_path), {"queued": 1})
            event = self.wait_for(first["id"], lambda item: item["status"] != "ignored", "reprocess did not finish")
            probe.assert_not_called()
        self.assertEqual(event["status"], "imported")
        self.assertEqual(sorted(link["status"] for link in event["links"]), ["inserted", "invalid"])

    def test_unreachable_resource_page_is_reported_as_such(self) -> None:
        with patch("backend.resource_pages.fetch_resource_page", side_effect=OSError("network down")):
            result = receive(
                {"event_id": "page-down", "source": {"service": "telegram"}, "message": {"text": "📺 某剧\n查看资源 https://telegra.ph/demo-01-01"}},
                self.db_path, background=False,
            )
        event = get_event(result["id"], self.db_path)
        self.assertEqual(event["status"], "ignored")
        self.assertIn("资源页暂时无法访问", event["error"])


class InitializationCostTests(unittest.TestCase):
    def test_ingestion_paths_initialize_the_database_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "media.db"
            with patch("backend.schema.init_db", wraps=init_db) as initializer, patch("backend.ingestion._auto_match_media", return_value={}):
                for index in range(3):
                    receive(
                        {"event_id": f"once-{index}", "source": {"service": "telegram"},
                         "message": {"text": f"🎬 电影{index} (2024)\ned2k://|file|Movie{index}.2024.mkv|20|{index:032X}|/"}},
                        db_path, background=False,
                    )
            self.assertEqual(initializer.call_count, 1)

    def test_avatar_refresh_only_touches_rows_missing_the_avatar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "media.db"
            init_db(db_path)
            with connect(db_path) as db:
                for index in range(3):
                    db.execute(
                        "INSERT INTO ingestion_events(id,event_id,service,channel_username,channel_avatar_url,raw_text,status,received_at)"
                        " VALUES(?,?, 'telegram', 'demo_channel', ?, 't', 'imported', ?)",
                        (f"ing_{index}", f"e{index}", None if index == 2 else "/api/channel-avatar/demo_channel", OLD),
                    )
                # 用触发器数一数这次头像回写到底改了几行。
                db.execute("CREATE TABLE avatar_writes(id TEXT)")
                db.execute(
                    "CREATE TRIGGER count_avatar_writes AFTER UPDATE OF channel_avatar_url ON ingestion_events"
                    " BEGIN INSERT INTO avatar_writes VALUES(new.id); END"
                )
            with patch("backend.ingestion.cache_channel_avatar", return_value=Path("avatar.jpg")):
                ingestion._refresh_channel_avatar("ing_2", {"channel_username": "demo_channel"}, db_path)
            with connect(db_path) as db:
                avatars = {row[0] for row in db.execute("SELECT channel_avatar_url FROM ingestion_events")}
                written = [row[0] for row in db.execute("SELECT id FROM avatar_writes")]
                plan = " ".join(row[3] for row in db.execute(
                    "EXPLAIN QUERY PLAN UPDATE ingestion_events SET channel_avatar_url='x' WHERE channel_username='demo_channel'"
                    " AND (channel_avatar_url IS NULL OR channel_avatar_url != 'x')"
                ))
            self.assertEqual(avatars, {"/api/channel-avatar/demo_channel"})
            # 频道里已有头像的历史记录不再被重写，只补这条新消息。
            self.assertEqual(written, ["ing_2"])
            self.assertIn("idx_ingestion_channel", plan)


if __name__ == "__main__":
    unittest.main()

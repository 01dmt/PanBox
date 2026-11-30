from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.repository import get_media, import_content, link_tmdb, pending_media_ids, save_candidates
from backend.schema import connect
from backend.tmdb import TmdbClient, bulk_match, bulk_match_status, search_media, start_bulk_match

MANUAL = {"media_type": "movie", "tmdb_id": 100, "title": "人工选定"}
AUTO = {"media_type": "movie", "tmdb_id": 200, "title": "自动猜测"}
CANDIDATE = {"tmdb_id": 200, "media_type": "movie", "title": "自动猜测", "score": 0.95}


class MatchWriteGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "media.db"
        self.media_id = import_content("电影 (2024) https://115.com/s/guard", "seed.txt", db_path=self.db)["media_ids"][0]

    def test_late_search_result_cannot_downgrade_a_confirmed_link(self) -> None:
        # 搜索还在路上时用户已经手动关联；晚到的“待确认/未找到/错误”不能覆盖它。
        link_tmdb(self.media_id, MANUAL, 1.0, "manual", self.db)
        for status in ("review", "not_found", "error"):
            self.assertFalse(save_candidates(self.media_id, [CANDIDATE], status, "late", self.db))
        item = get_media(self.media_id, self.db)
        self.assertEqual((item["tmdb_status"], item["tmdb_id"], item["last_tmdb_error"]), ("matched", 100, None))
        self.assertEqual(item["candidates"], [])

    def test_unmatched_work_still_accepts_candidates(self) -> None:
        self.assertTrue(save_candidates(self.media_id, [CANDIDATE], "review", None, self.db))
        item = get_media(self.media_id, self.db)
        self.assertEqual((item["tmdb_status"], len(item["candidates"])), ("review", 1))

    def test_auto_link_does_not_overwrite_a_confirmed_link_but_manual_does(self) -> None:
        link_tmdb(self.media_id, MANUAL, 1.0, "manual", self.db)
        self.assertEqual(link_tmdb(self.media_id, AUTO, 0.95, "auto", self.db, only_if_unmatched=True), self.media_id)
        item = get_media(self.media_id, self.db)
        self.assertEqual((item["tmdb_id"], item["match_method"]), (100, "manual"))
        link_tmdb(self.media_id, AUTO, 1.0, "manual", self.db)
        self.assertEqual(get_media(self.media_id, self.db)["tmdb_id"], 200)

    def test_search_that_finishes_after_a_manual_link_leaves_it_untouched(self) -> None:
        client = TmdbClient(api_key="test")
        candidate = {**CANDIDATE, "payload": {"id": 200, "title": "自动猜测", "release_date": "2024-01-01"}, "match_evidence": {}}

        def slow_search(_item):
            # 模拟搜索耗时期间发生的人工关联。
            link_tmdb(self.media_id, MANUAL, 1.0, "manual", self.db)
            return [candidate]

        with patch.object(client, "search", side_effect=slow_search), patch.object(
            client, "details", return_value=AUTO
        ), patch("backend.tmdb.should_auto_link", return_value=True), patch(
            "backend.tmdb.matching_candidates", side_effect=lambda items: items
        ):
            search_media(self.media_id, auto_link=True, check_share=False, db_path=self.db, client=client)
        item = get_media(self.media_id, self.db)
        self.assertEqual((item["tmdb_status"], item["tmdb_id"], item["match_method"]), ("matched", 100, "manual"))


class MatchBacklogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "media.db"
        self.ids = [
            import_content(f"电影{index} (2024) https://115.com/s/backlog{index}", f"seed{index}.txt", db_path=self.db)["media_ids"][0]
            for index in range(3)
        ]

    def test_repeated_runs_rotate_through_the_backlog(self) -> None:
        with connect(self.db) as db:
            db.execute("UPDATE media_items SET tmdb_status='review'")
            for media_id, stamp in zip(self.ids, ("2026-03-03", "2026-03-01", "2026-03-02")):
                db.execute("UPDATE media_items SET updated_at=? WHERE id=?", (stamp, media_id))
        # 最久没搜索过的排在前面，而不是永远是 id 最小的那一条。
        self.assertEqual(pending_media_ids(1, self.db), [self.ids[1]])
        with connect(self.db) as db:
            db.execute("UPDATE media_items SET updated_at='2026-03-04' WHERE id=?", (self.ids[1],))
        self.assertEqual(pending_media_ids(1, self.db), [self.ids[2]])

    def test_unexpected_search_failure_is_recorded_on_the_work(self) -> None:
        with patch("backend.tmdb.pending_media_ids", return_value=[self.ids[0]]), patch(
            "backend.tmdb.search_media", side_effect=RuntimeError("解析崩了")
        ):
            result = bulk_match(1, db_path=self.db, client=TmdbClient(api_key="test"))
        item = get_media(self.ids[0], self.db)
        self.assertEqual(result["errors"], 1)
        self.assertEqual((item["tmdb_status"], item["last_tmdb_error"]), ("error", "解析崩了"))

    def test_web_triggered_run_returns_immediately_and_reports_progress(self) -> None:
        release = threading.Event()

        def slow_bulk(limit, **kwargs):
            kwargs["progress"]({"processed": 1, "matched": 1})
            release.wait(2)
            return {"processed": 2, "matched": 1, "review": 1, "not_found": 0, "errors": 0, "removed": 0, "removed_sources": 0}

        client = TmdbClient(api_key="test")
        with patch("backend.tmdb.bulk_match", side_effect=slow_bulk) as runner:
            started = start_bulk_match(20, db_path=self.db, client=client)
            self.assertTrue(started["running"])
            deadline = time.monotonic() + 2
            while bulk_match_status(self.db)["processed"] != 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            # 这一轮没跑完时再点一次，不会并发再起一轮。
            self.assertTrue(start_bulk_match(20, db_path=self.db, client=client)["running"])
            self.assertEqual(runner.call_count, 1)
            release.set()
            deadline = time.monotonic() + 2
            while bulk_match_status(self.db)["running"] and time.monotonic() < deadline:
                time.sleep(0.01)
        status = bulk_match_status(self.db)
        self.assertEqual((status["running"], status["processed"], status["review"], status["error"]), (False, 2, 1, None))


if __name__ == "__main__":
    unittest.main()

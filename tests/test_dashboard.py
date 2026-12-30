import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from backend import repository

from backend.importers import ParsedSource
from backend.repository import get_dashboard_overview, import_content
from backend.schema import connect, init_db


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


class DashboardOverviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "dashboard.db"
        init_db(self.db)
        import_content("fixture", "fixture.txt", db_path=self.db, parsed_sources=[
            ParsedSource(
                source_type="115", provider="115", source_key="115:one", title="星际穿越", year=2014,
                media_type="movie", raw_label="星际穿越", raw_text="星际穿越 https://115.com/s/one",
                url="https://115.com/s/one", file_size=1024,
            ),
            ParsedSource(
                source_type="ed2k", provider="ed2k", source_key="ed2k:two", title="繁花", year=2023,
                media_type="tv", raw_label="繁花", raw_text="繁花 ed2k://|file|test|",
                url="ed2k://|file|test|", file_size=2048,
            ),
        ])
        with connect(self.db) as db:
            rows = db.execute("SELECT id, title FROM media_items ORDER BY id").fetchall()
            self.media_ids = {row["title"]: int(row["id"]) for row in rows}
            db.execute("UPDATE media_items SET tmdb_status='matched' WHERE id=?", (self.media_ids["星际穿越"],))
            db.execute("UPDATE media_items SET tmdb_status='review' WHERE id=?", (self.media_ids["繁花"],))
            # Seed at local noon so running the suite just after midnight cannot
            # put the last three minutes of events on the previous calendar day.
            now = datetime(2026, 10, 2, 12)
            clock = patch.object(repository, "datetime", wraps=datetime)
            self.clock = clock.start()
            self.addCleanup(clock.stop)
            self.clock.now.return_value = now
            db.execute("UPDATE source_records SET created_at=?", (_iso(now),))
            events = [
                ("evt-imported", "channel-a", "频道 A", "imported", now - timedelta(minutes=1), [self.media_ids["星际穿越"]]),
                ("evt-duplicate", "channel-a", "频道 A", "duplicate", now - timedelta(minutes=2), []),
                ("evt-failed", "channel-b", "频道 B", "failed", now - timedelta(minutes=3), []),
                ("evt-yesterday", "channel-b", "频道 B", "imported", now - timedelta(days=1), []),
                ("evt-old", "channel-b", "频道 B", "imported", now - timedelta(days=10), []),
            ]
            for index, (event_id, channel_id, channel_name, status, received_at, media_ids) in enumerate(events):
                db.execute(
                    """
                    INSERT INTO ingestion_events
                        (id, event_id, service, channel_id, channel_name, channel_username,
                         raw_text, status, media_ids_json, received_at)
                    VALUES (?, ?, 'telegram', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id, event_id, channel_id, channel_name, channel_name.replace("频道 ", "channel"),
                        "示例正文", status, json.dumps(media_ids), _iso(received_at),
                    ),
                )
                if index == 0:
                    db.execute(
                        "INSERT INTO ingestion_links (ingestion_id, provider, source_type, url, status) VALUES (?, '115', '115', 'https://115.com/s/one', 'inserted')",
                        (event_id,),
                    )
                if index == 2:
                    db.execute(
                        "INSERT INTO ingestion_links (ingestion_id, provider, source_type, url, status) VALUES (?, '115', '115', 'https://115.com/s/gone', 'invalid')",
                        (event_id,),
                    )

    def tearDown(self):
        self.temp.cleanup()

    def test_today_counts_and_success_rate_exclude_pending_work(self):
        overview = get_dashboard_overview(self.db, days=7)
        today = overview["today"]
        self.assertEqual(today["received"], 3)
        self.assertEqual(today["imported"], 1)
        self.assertEqual(today["duplicate"], 1)
        self.assertEqual(today["failed"], 1)
        self.assertEqual(today["processed"], 3)
        self.assertAlmostEqual(today["success_rate"], 1 / 3, places=4)

    def test_yesterday_uses_same_clock_time_and_trend_is_dense(self):
        overview = get_dashboard_overview(self.db, days=7)
        self.assertEqual(overview["yesterday"]["received"], 1)
        self.assertEqual(len(overview["trend"]), 7)
        self.assertEqual(overview["trend"][-1]["date"], overview["today"]["date"])
        self.assertEqual(overview["trend"][-2]["received"], 1)
        self.assertEqual(overview["trend"][0]["received"], 0)

    def test_media_backlog_and_source_providers(self):
        overview = get_dashboard_overview(self.db, days=7)
        self.assertEqual(overview["media"]["total"], 2)
        self.assertEqual(overview["media"]["matched"], 1)
        self.assertEqual(overview["media"]["unmatched"], 1)
        self.assertEqual(overview["media"]["review"], 1)
        self.assertEqual(overview["sources"]["total"], 2)
        self.assertEqual(overview["sources"]["added_today"], 2)
        providers = {row["id"]: row["count"] for row in overview["sources"]["providers"]}
        self.assertEqual(providers, {"115": 1, "ed2k": 1})
        self.assertEqual(overview["backlog"]["failed_events"], 1)
        self.assertEqual(overview["backlog"]["invalid_links"], 1)
        self.assertEqual(overview["backlog"]["total_links"], 2)

    def test_channels_rank_by_volume_and_recent_items_keep_media(self):
        overview = get_dashboard_overview(self.db, days=7)
        counts = {channel["id"]: channel["received"] for channel in overview["channels"]}
        self.assertEqual(counts, {"channelA": 2, "channelB": 2})
        self.assertIsNone(overview["channels"][0]["avatar_url"])
        recent = overview["recent"]
        self.assertEqual(len(recent), 5)
        self.assertEqual(recent[0]["id"], "evt-imported")
        self.assertEqual(recent[0]["media"][0]["title"], "星际穿越")
        self.assertEqual(recent[0]["links"]["inserted"], 1)
        self.assertEqual(recent[2]["links"]["invalid"], 1)

    def test_cache_rolls_at_midnight_without_a_database_write(self):
        before = datetime(2026, 10, 1, 23, 59, 59)
        with connect(self.db) as db:
            db.execute("UPDATE ingestion_events SET received_at=?", (_iso(before),))
            db.execute("UPDATE source_records SET created_at=?", (_iso(before),))
        self.clock.now.return_value = before
        first = get_dashboard_overview(self.db, 7)
        self.clock.now.return_value = before + timedelta(seconds=1)
        after = get_dashboard_overview(self.db, 7)
        self.assertEqual(first["today"]["received"], 5)
        self.assertEqual(first["sources"]["added_today"], 2)
        self.assertEqual(after["today"]["date"], "2026-10-02")
        self.assertEqual(after["today"]["received"], 0)
        self.assertEqual(after["sources"]["added_today"], 0)
        self.assertEqual(after["trend"][-2]["received"], 5)

    def test_same_time_cutoff_advances_and_cached_results_are_isolated(self):
        noon = datetime(2026, 10, 2, 12)
        yesterday = noon - timedelta(days=1) + timedelta(seconds=10)
        with connect(self.db) as db:
            db.execute("UPDATE ingestion_events SET received_at=?", (_iso(yesterday),))
        with patch.object(
            repository, "_get_dashboard_overview_uncached", wraps=repository._get_dashboard_overview_uncached,
        ) as compute:
            self.clock.now.return_value = noon
            first = get_dashboard_overview(self.db, 7)
            self.assertEqual(first["yesterday"]["received"], 0)
            first["yesterday"]["received"] = -1
            self.clock.now.return_value = noon + timedelta(seconds=2)
            self.assertEqual(get_dashboard_overview(self.db, 7)["yesterday"]["received"], 0)
            self.assertEqual(compute.call_count, 1)
            self.clock.now.return_value = noon + timedelta(seconds=30)
            refreshed = get_dashboard_overview(self.db, 7)
            self.assertEqual(refreshed["yesterday"]["received"], 5)
            self.assertEqual(refreshed["yesterday"]["same_time"], "12:00:30")
            self.assertEqual(compute.call_count, 2)

    def test_write_during_aggregation_cannot_cache_an_old_snapshot_as_new(self):
        compute = repository._get_dashboard_overview_uncached

        def update_after_read(*args, **kwargs):
            result = compute(*args, **kwargs)
            with connect(self.db) as db:
                db.execute("UPDATE ingestion_events SET status='failed'")
            return result

        with patch.object(repository, "_get_dashboard_overview_uncached", side_effect=update_after_read):
            self.assertEqual(get_dashboard_overview(self.db)["backlog"]["failed_events"], 1)
        self.assertEqual(get_dashboard_overview(self.db)["backlog"]["failed_events"], 5)

    def test_days_are_bounded(self):
        self.assertEqual(get_dashboard_overview(self.db, days=1)["days"], 7)
        self.assertEqual(get_dashboard_overview(self.db, days=365)["days"], 90)


class DashboardIndexTests(unittest.TestCase):
    """仪表盘和 /api/stats 的来源汇总必须走覆盖索引。

    source_records 每行带着完整的消息原文（存量库约 30KB/行），一旦退回全表扫描，
    单次仪表盘请求就要从库文件读 1GB 以上，NAS 上直接是 5 秒以上。
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "dashboard-index.db"
        init_db(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def _plan(self, sql: str) -> str:
        with connect(self.db) as db:
            return " | ".join(row["detail"] for row in db.execute("EXPLAIN QUERY PLAN " + sql))

    def test_source_aggregates_use_the_covering_index(self):
        plan = self._plan(
            "SELECT COUNT(*) AS total, COALESCE(SUM(file_size), 0) AS bytes,"
            " COALESCE(SUM(date(created_at, 'localtime') = '2026-11-03'), 0) AS added_today"
            " FROM source_records"
        )
        self.assertIn("COVERING INDEX idx_sources_stats", plan)

    def test_stats_and_provider_breakdown_reuse_the_same_index(self):
        self.assertIn("COVERING INDEX idx_sources_stats", self._plan(
            "SELECT COUNT(*), SUM(source_type = '115'), SUM(file_size) FROM source_records"
        ))
        self.assertIn("COVERING INDEX idx_sources_stats", self._plan(
            "SELECT CASE WHEN source_type = 'ed2k' THEN 'ed2k' ELSE provider END AS provider_id,"
            " COUNT(*) AS total FROM source_records GROUP BY provider_id ORDER BY total DESC"
        ))

    def test_recent_events_read_the_received_at_index(self):
        plan = self._plan("SELECT id FROM ingestion_events ORDER BY received_at DESC LIMIT 8")
        self.assertIn("idx_ingestion_received", plan)
        self.assertNotIn("TEMP B-TREE", plan)

    def test_indexes_survive_repeated_init(self):
        init_db(self.db)
        with connect(self.db) as db:
            names = {row["name"] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name IN ('idx_sources_stats', 'idx_ingestion_received')"
            )}
        self.assertEqual(names, {"idx_sources_stats", "idx_ingestion_received"})


if __name__ == "__main__":
    unittest.main()

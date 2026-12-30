from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from backend import ingestion, resources, retitle, schema
from backend.repository import get_media, import_content, link_tmdb, unlink_tmdb
from backend.schema import connect, init_db
from backend.tmdb import ensure_tmdb_seasons


class StorageRegressionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "media.db"
        init_db(self.path)

    def seed(self, count, per_group=1):
        with connect(self.path) as db:
            for i in range(count):
                title = f"作品{i:04}"
                mid = db.execute("""INSERT INTO media_items(title,normalized_title,created_at,updated_at)
                                    VALUES(?,?,'2026','2026')""", (title, title)).lastrowid
                db.executemany("""INSERT INTO source_records(media_id,source_type,source_key,raw_label,raw_text,url,
                               resource_class,file_size,tags_json,created_at,quality)
                               VALUES(?,'115',?,?, '测试原文',?,'person',?,?,'2026','1080P')""",
                               [(mid, f"{mid}-{j}", title, f"https://115.com/s/{mid}-{j}", 2**63 - 1,
                                 json.dumps([f"标签{j}"])) for j in range(per_group)])

    def test_concurrent_direct_receivers_initialize_a_fresh_file_only_once(self):
        path = self.path.with_name("fresh.db")
        body = {"event_id": "same", "text": "ed2k://|file|新作品.mkv|100|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/"}
        with patch.object(schema, "init_db", wraps=init_db) as initialize, ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda _: ingestion.receive(body, path, background=False, auto_match=False), range(12)))
        self.assertEqual(initialize.call_count, 1)
        self.assertEqual(len({r["id"] for r in results}), 1)
        self.assertEqual(sum(not r["duplicate"] for r in results), 1)
        with connect(path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_records").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT status FROM ingestion_events").fetchone()[0], "imported")

    def test_warm_ingestion_does_not_reinitialize_or_scan_unrelated_titles(self):
        self.seed(1000)
        sql = []

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(sql.append)
            return db

        with patch.object(schema, "init_db", side_effect=AssertionError("warm database")), \
             patch("backend.retitle.connect", side_effect=traced):
            body = {"event_id": "file", "text": "ed2k://|file|新作品.mkv|100|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/"}
            self.assertEqual(ingestion.receive(body, self.path, background=False, auto_match=False)["status"], "imported")
            self.assertTrue(ingestion.receive(body, self.path, background=False)["duplicate"])
            retitle.normalize_episode_suffix_titles(media_ids=set(), db_path=self.path)
        reads = [s for s in sql if "FROM media_items" in s]
        self.assertEqual(len(reads), 1)
        self.assertIn("id IN", reads[0])
        self.assertNotIn("MIN(s.episode)", "".join(sql))

    def test_targeted_suffix_normalization_keeps_tv_siblings_and_uses_index(self):
        self.seed(3)
        with connect(self.path) as db:
            db.execute("UPDATE media_items SET title='测试剧80', media_type='tv' WHERE id=1")
            db.execute("UPDATE media_items SET title='测试剧79' WHERE id=2")
            db.execute("UPDATE media_items SET title='测试剧78' WHERE id=3")
        sql = []

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(sql.append)
            return db

        with patch("backend.retitle.connect", side_effect=traced):
            result = retitle.normalize_episode_suffix_titles(media_ids={2}, apply=True, db_path=self.path)
        self.assertEqual(result["changed_ids"], [2])
        self.assertEqual(get_media(3, self.path)["title"], "测试剧78")
        with connect(self.path) as db:
            plan = db.execute("EXPLAIN QUERY PLAN " + next(s for s in sql if "trim(title" in s)).fetchall()
            self.assertIn("idx_tv_episode_title", str([tuple(r) for r in plan]))

    def test_upgrade_repairs_preexisting_blank_search_fields_and_ranges_once(self):
        self.seed(3)
        with connect(self.path) as db:
            db.execute("DELETE FROM schema_migrations WHERE name IN ('source_metadata_search_v1','source_season_end_v1')")
            db.execute("""UPDATE source_records SET metadata_json='{"extra":"LegacyNeedle","season_range":[1,4]}',
                          notes='手工保留', availability_status='invalid' WHERE id=1""")
            db.execute("UPDATE source_records SET metadata_json='broken' WHERE id=2")
            db.execute("""UPDATE source_records SET metadata_json='{"season_range":[1,null]}' WHERE id=3""")
            db.execute("UPDATE source_records SET search_text=''")
            before = [tuple(r) for r in db.execute("SELECT id,url,raw_text,notes,metadata_json,availability_status FROM source_records")]
        init_db(self.path)
        self.assertEqual(resources.list_resources(q="LegacyNeedle", db_path=self.path)["total"], 1)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT season_end FROM source_records WHERE id=1").fetchone()[0], 4)
            db.execute("UPDATE source_records SET season_end=NULL WHERE id=1")
        init_db(self.path)
        with connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT season_end FROM source_records WHERE id=1").fetchone()[0])
            self.assertEqual(before, [tuple(r) for r in db.execute("SELECT id,url,raw_text,notes,metadata_json,availability_status FROM source_records")])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_stale_season_response_after_rebind_cannot_write_and_unlink_clears_cache(self):
        import_content("测试 https://115.com/s/one", "file", db_path=self.path)
        old = {"media_type": "tv", "tmdb_id": 42, "seasons": [{"season_number": 1, "episode_count": 5}]}
        link_tmdb(1, old, 1, "manual", self.path)
        previous = get_media(1, self.path)
        self.assertIsNotNone(previous["seasons_json"])

        def rebind(*args):
            link_tmdb(1, {"media_type": "tv", "tmdb_id": 77}, 1, "manual", self.path)
            return old

        client = Mock(configured=True)
        client.details.side_effect = rebind
        self.assertIsNone(ensure_tmdb_seasons(previous, self.path, client, force=True))
        current = get_media(1, self.path)
        self.assertEqual(current["tmdb_id"], 77)
        self.assertIsNone(current["seasons_json"])
        link_tmdb(1, old, 1, "manual", self.path)
        unlink_tmdb(1, self.path)
        self.assertIsNone(get_media(1, self.path)["seasons_json"])

    def test_group_query_paginates_before_presentation_and_preserves_counts(self):
        self.seed(13, 3)
        for kind in ("person", "series"):
            with connect(self.path) as db:
                db.execute("UPDATE source_records SET resource_class=?", ("person" if kind == "person" else "collection",))
            args = dict(resource_group=kind, aggregate=kind, db_path=self.path, sort="title_asc",
                        q="作品", quality="1080P", page_size=10)
            with patch.object(resources, "_present", wraps=resources._present) as present:
                page = resources.list_resources(**args, page=99)
                self.assertEqual(present.call_count, 9)
                self.assertEqual((page["total"], page["source_total"], page["page"]), (13, 39, 2))
                group = page["items"][0]
                self.assertEqual(group["title"], "作品0010")
                self.assertEqual(group["tags"], ["标签0", "标签1", "标签2"])
                self.assertEqual(group["summary"]["total_size"], (2**63 - 1) * 3)
                self.assertEqual(group["providers"][0]["count"], 3)
                present.reset_mock()
                detail = resources.list_resources(**args, group_id=group["id"], detail_page=2, detail_size=2)["items"][0]
                self.assertEqual(present.call_count, 1)
                self.assertEqual(detail["resources"], group["resources"][2:])
                self.assertEqual(detail["resource_count"], 3)
                present.reset_mock()
                self.assertEqual(resources.list_resources(**args, include_resources=False)["total"], 13)
                present.assert_not_called()

    def test_size_sort_uses_bytes_before_pagination_with_ties_and_unknowns_last(self):
        self.seed(16)
        sizes = [None, 12, 9, 2**40, 0, 4, 10000, 8, 9, 7, 9, 9, 9, 1, 9, 9]
        with connect(self.path) as db:
            db.executemany("UPDATE source_records SET file_size=? WHERE id=?",
                           [(size, i) for i, size in enumerate(sizes, 1)])
            db.execute("UPDATE source_records SET provider='123' WHERE id=4")
        for sort in ("size_asc", "size_desc"):
            for filters in ({}, {"q": "作品", "provider": "115"}):
                with self.subTest(sort=sort, filters=filters):
                    pages = [resources.list_resources(sort=sort, page=i, page_size=10, db_path=self.path, **filters)
                             for i in (1, 2)]
                    ids = [item["id"] for page in pages for item in page["items"]]
                    known = [(size, i) for i, size in enumerate(sizes, 1) if size and not (filters and i == 4)]
                    self.assertEqual(ids[:-2], [i for _, i in sorted(known, reverse=sort == "size_desc")])
                    self.assertEqual(set(ids[-2:]), {1, 5})
                    self.assertEqual(pages[0]["total"], len(ids))
        with self.assertRaises(ValueError):
            resources.list_resources(sort="size_bad", db_path=self.path)

    def test_unfiltered_size_sort_scans_size_index_in_both_directions(self):
        self.seed(30)
        queries = []

        def traced(path):
            db = connect(path)
            db.set_trace_callback(queries.append)
            return db

        with patch.object(resources, "connect", traced), connect(self.path) as db:
            for direction in ("asc", "desc"):
                queries.clear()
                resources.list_resources(sort=f"size_{direction}", page=3, page_size=10, db_path=self.path)
                sql = next(s for s in queries if "NULLS LAST" in s)
                plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)]
                self.assertTrue(any("idx_sources_size" in line for line in plan), plan)
                self.assertTrue(any("SEARCH s USING INTEGER PRIMARY KEY" in line for line in plan), plan)

    def test_size_sort_uses_group_totals_and_orders_each_detail_page(self):
        self.seed(5, 3)
        sizes = [(2**32 - 1, 2**32 - 1, None), (2**32, 3, 1),
                 (None, 0, None), (2**63 - 1, 2**63 - 1, 0), (2**63 - 1, 2**63 - 1, 1)]
        with connect(self.path) as db:
            db.executemany("UPDATE source_records SET file_size=? WHERE source_key=?",
                           [(n, f"{i}-{j}") for i, group in enumerate(sizes, 1) for j, n in enumerate(group)])
        for kind in ("person", "series"):
            with connect(self.path) as db:
                db.execute("UPDATE source_records SET resource_class=?", ("person" if kind == "person" else "collection",))
            for sort, order, members in [("size_desc", [5, 4, 1, 2, 3], [2**32, 3, 1]),
                                         ("size_asc", [2, 1, 4, 5, 3], [1, 3, 2**32])]:
                args = dict(resource_group=kind, aggregate=kind, db_path=self.path, sort=sort)
                heads = resources.list_resources(**args, include_resources=False)["items"]
                self.assertEqual([h["media_id"] for h in heads], order)
                group_id = next(h["id"] for h in heads if h["media_id"] == 2)
                details = [resources.list_resources(**args, group_id=group_id, detail_page=p, detail_size=2)
                           for p in (1, 2)]
                self.assertEqual([r["summary"]["total_size"] for d in details for r in d["items"][0]["resources"]],
                                 members)

    def test_out_of_range_returns_last_page_for_search_and_ordinary_list(self):
        self.seed(12)
        for q in ("", "作品", "测试原文"):
            result = resources.list_resources(page=999, page_size=10, q=q, db_path=self.path)
            self.assertEqual((result["total"], result["page"], len(result["items"])), (12, 2, 2))

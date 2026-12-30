from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import resources
from backend.schema import connect, init_db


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

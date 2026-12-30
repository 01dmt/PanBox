"""Data-preservation checks against isolated databases, including interrupted writes."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend import repository as repo, retitle, schema, tmdb, type_audit
from backend.importers import parse_ed2k_link, parse_share_line
from backend.schema import connect, init_db


def candidate(key, marker="old"):
    payload = {"id": key, "title": "Film", "release_date": "2024-01-01"}
    return {"tmdb_id": key, "media_type": "movie", "title": "Film", "score": 0.99,
            "release_date": payload["release_date"], "payload": payload,
            "match_evidence": {"title_exact": True, "primary_title_exact": True, "marker": marker}}


class PersistenceSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "media.db"

    def add(self, title="Film", key="one"):
        result = repo.import_content(f"{title} (2024) https://115.com/s/{key}", key, db_path=self.path)
        return result["media_ids"][0]

    def confirm(self, mid, key=42):
        return repo.link_tmdb(mid, candidate(key), 1, "manual", self.path)

    def legacy_table(self):
        with connect(self.path) as db:
            db.executescript(schema.SCHEMA.replace(
                "source_type TEXT NOT NULL,\n    provider",
                "source_type TEXT NOT NULL CHECK (source_type IN ('115', 'ed2k')),\n    provider",
            ))
            db.execute("INSERT INTO media_items(id,title,normalized_title,created_at,updated_at) VALUES (7,'Film','film','x','x')")
            db.execute("""INSERT INTO source_records
                (id,media_id,source_type,source_key,raw_label,raw_text,url,notes,tags_json,created_at)
                VALUES (9,7,'115','old','Film','original','https://115.com/s/test','keep','["tag"]','x')""")
            self.assertIn("source_type IN", db.execute("SELECT sql FROM sqlite_master WHERE name='source_records'").fetchone()[0])

    def test_legacy_upgrade_repeats_without_changing_sources(self):
        self.legacy_table()
        for _ in range(2):
            init_db(self.path)
            with connect(self.path) as db:
                row = db.execute("SELECT id,media_id,raw_text,notes,tags_json FROM source_records").fetchone()
                self.assertEqual(tuple(row), (9, 7, "original", "keep", '["tag"]'))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
                self.assertNotIn("source_type IN", db.execute("SELECT sql FROM sqlite_master WHERE name='source_records'").fetchone()[0])
                indexes = {r["name"] for r in db.execute("PRAGMA index_list(source_records)")}
                self.assertIn("idx_sources_stats", indexes)
                self.assertIn("idx_sources_facets", indexes)
                self.assertIn("idx_sources_group_headers", indexes)
        self.assertEqual(repo.import_content("Other https://123pan.com/s/ok", "new", db_path=self.path)["inserted"], 1)

    def test_legacy_rebuild_rolls_back_after_table_replacement(self):
        self.legacy_table()
        with connect(self.path) as db:
            db.execute("ALTER TABLE source_records ADD COLUMN search_text TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE TABLE preceding_work (val TEXT)")
            db.execute("INSERT INTO preceding_work VALUES ('pending')")
            def deny_index(action, name, *unused):
                if action == sqlite3.SQLITE_CREATE_INDEX and name == "idx_sources_media":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(deny_index)
            with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
                schema._rebuild_source_records(db)
            db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            self.assertTrue(db.in_transaction)
            self.assertIn("source_type IN", db.execute("SELECT sql FROM sqlite_master WHERE name='source_records'").fetchone()[0])
            self.assertEqual(db.execute("SELECT raw_text FROM source_records").fetchone()[0], "original")
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='source_records_v2'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM schema_migrations WHERE name='source_records_rebuild_v2'").fetchone())
        init_db(self.path)

    def test_same_name_profile_cannot_replace_a_confirmed_film(self):
        mid = self.add("花木兰")
        self.confirm(mid)
        before = repo.get_media(mid, self.path)
        for key in ("one", "profile"):
            repo.import_content(f"👤 花木兰\nhttps://115.com/s/{key}", key, db_path=self.path)
        film = repo.get_media(mid, self.path)
        self.assertEqual((film["resource_kind"], film["year"], film["tmdb_id"]), ("media", 2024, 42))
        self.assertEqual(film["sources"], before["sources"])
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_items WHERE resource_kind='person'").fetchone()[0], 1)
        self.assertEqual(self.add("花木兰", "next"), mid)

    def test_person_migrations_leave_confirmed_source_and_link_untouched(self):
        mid = self.add()
        self.confirm(mid)
        with connect(self.path) as db:
            db.execute("""INSERT INTO ingestion_events
                (id,event_id,service,channel_username,raw_text,status,media_ids_json,received_at)
                VALUES ('event','event','telegram','lsp115',?,'imported',?,'x')""",
                       ("👤 Film\nhttps://115.com/s/one", json.dumps([mid])))
            db.execute("""INSERT INTO ingestion_links(ingestion_id,source_key,provider,source_type,url,status,media_id)
                SELECT 'event',source_key,provider,source_type,url,'inserted',media_id FROM source_records""")
            db.execute("DELETE FROM schema_migrations WHERE name LIKE 'person_%' OR name='resource_heading_kinds_v2'")
            db.execute("UPDATE source_records SET metadata_json=?", (json.dumps({"context": "👤 Film"}),))
        init_db(self.path)
        film = repo.get_media(mid, self.path)
        self.assertEqual((film["resource_kind"], film["tmdb_id"], film["match_method"]), ("media", 42, "manual"))
        self.assertEqual(film["source_count"], 1)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT media_id FROM ingestion_links").fetchone()[0], mid)

    def test_merge_keeps_both_evidence_sets_and_manual_priority_in_either_order(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.path = self.path.with_name(f"merge-{reverse}.db")
                low, high = self.add(), self.add("Other", "two")
                manual, auto = (high, low) if reverse else (low, high)
                self.confirm(manual)
                for mid in (low, high):
                    repo.save_candidates(mid, [candidate(88, str(mid)), candidate(100 + mid)],
                                         "matched" if mid == manual else "review", db_path=self.path)
                    repo.save_imdb_lookup(mid, {"marker": mid}, self.path)
                suggested = {**candidate(42), "title": "Auto title"}
                kept = repo.link_tmdb(auto, suggested, 0.95, "auto", self.path, only_if_unmatched=True)
                item = repo.get_media(kept, self.path)
                self.assertEqual((kept, item["source_count"], item["match_method"], item["match_confidence"]),
                                 (low, 2, "manual", 1))
                self.assertEqual(item["tmdb_title"], "Film")
                self.assertEqual({c["tmdb_id"] for c in item["candidates"]}, {88, 100 + low, 100 + high})
                self.assertIsNotNone(item["imdb_lookup"])
                with connect(self.path) as db:
                    history = db.execute("SELECT * FROM media_merge_evidence WHERE media_id=?", (kept,)).fetchall()
                    self.assertEqual({r["original_media_id"] for r in history}, {low, high})
                    for row in history:
                        evidence = json.loads(row["evidence_json"])
                        self.assertEqual(json.loads(evidence["imdb_lookup"]["evidence_json"])["marker"], row["original_media_id"])
                        self.assertEqual(len(evidence["candidates"]), 2)
                        conflict = next(c for c in evidence["candidates"] if c["tmdb_id"] == 88)
                        self.assertEqual(json.loads(conflict["payload_json"])["_match_evidence"]["marker"], str(row["original_media_id"]))
                    self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_failed_merge_rolls_back_both_identities_and_archive(self):
        first = self.add()
        second = self.add("Other", "two")
        self.confirm(first)
        repo.save_candidates(second, [candidate(12)], "review", db_path=self.path)
        repo.save_imdb_lookup(second, {"marker": "keep"}, self.path)
        before = [repo.get_media(mid, self.path) for mid in (first, second)]
        with patch.object(repo, "refresh_metadata_flags", side_effect=sqlite3.IntegrityError("stop")):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "stop"):
                repo.link_tmdb(second, candidate(42), 0.98, "auto", self.path)
        self.assertEqual([repo.get_media(mid, self.path) for mid in (first, second)], before)
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_merge_evidence").fetchone()[0], 0)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_manual_link_wins_during_auto_link_and_does_not_count_as_auto(self):
        mid = self.add()
        repo.save_candidates(mid, [candidate(12)], "review", db_path=self.path)
        def interleave(_):
            self.confirm(mid)
            return True
        with patch.object(type_audit, "should_auto_link", side_effect=interleave):
            result = type_audit.auto_link_existing_candidates(db_path=self.path)
        self.assertEqual((result["linked"], result["skipped"]), (0, 1))
        self.assertEqual(repo.get_media(mid, self.path)["tmdb_id"], 42)

    def test_late_search_cannot_replace_matched_evidence(self):
        mid = self.add()
        def interleave(_):
            self.confirm(mid)
            repo.save_candidates(mid, [candidate(42)], "matched", db_path=self.path)
            repo.save_imdb_lookup(mid, {"marker": "manual"}, self.path)
            return [candidate(12)]
        client = Mock()
        client.search.side_effect = interleave
        result = tmdb.search_media(mid, db_path=self.path, client=client)
        self.assertFalse(result["linked"])
        self.assertEqual(result["status"], "skipped")
        self.assertFalse(repo.save_candidates(mid, [], "error", "late failure", self.path))
        item = repo.get_media(mid, self.path)
        self.assertEqual(item["tmdb_id"], 42)
        self.assertEqual(item["candidates"][0]["tmdb_id"], 42)
        self.assertEqual(item["imdb_lookup"], {"marker": "manual"})

    def test_automatic_link_methods_are_guarded_even_without_opt_in(self):
        mid = self.add()
        self.confirm(mid)
        for method in ("auto", "message_evidence"):
            result = repo.link_tmdb(mid, candidate(12), 0.99, method, self.path)
            self.assertIsNone(result)
            self.assertEqual(repo.get_media(mid, self.path)["tmdb_id"], 42)
        self.confirm(mid, 77)
        self.assertEqual(repo.get_media(mid, self.path)["tmdb_id"], 77)

    def test_edited_title_invalidates_inflight_search_even_before_manual_link(self):
        mid = self.add()
        client = Mock()
        client.search.return_value = [candidate(12)]
        def delayed_details(*args):
            repo.update_media_fields(mid, {"title": "Edited"}, self.path)
            return candidate(12)
        client.details.side_effect = delayed_details
        result = tmdb.search_media(mid, db_path=self.path, auto_link=True, client=client)
        self.assertEqual(result["status"], "skipped")
        item = repo.get_media(mid, self.path)
        self.assertEqual((item["title"], item["tmdb_id"], item["tmdb_status"]), ("Edited", None, "pending"))

    def test_retitle_does_not_reset_concurrent_manual_match(self):
        mid = self.add()
        with connect(self.path) as db:
            db.execute("UPDATE media_items SET resource_metadata_json=?", (json.dumps({"context": "名称：新标题（2024）"}),))
        original = retitle._stored_headings
        def interleave(path):
            yield from original(path)
            self.confirm(mid)
            repo.save_imdb_lookup(mid, {"marker": "manual"}, self.path)
        with patch.object(retitle, "_stored_headings", interleave):
            result = retitle.refresh_titles(apply=True, db_path=self.path)
        self.assertEqual(result["changed_ids"], [])
        item = repo.get_media(mid, self.path)
        self.assertEqual((item["title"], item["tmdb_status"], item["imdb_lookup"]), ("Film", "matched", {"marker": "manual"}))

    def test_ed2k_size_limit_and_exact_aggregate_across_signed_boundary(self):
        def link(size, letter="A"):
            return f"ed2k://|file|Movie.2024.mkv|{size}|{letter * 32}|/"
        for size in (-1, 2**63):
            self.assertIsNone(parse_ed2k_link(link(size)))
        result = repo.import_content(link(2**63 - 1) + "\n" + link(42, "B"), "list", db_path=self.path)
        self.assertEqual(result["inserted"], 2)
        size = 2**63 + 41
        self.assertEqual(repo.get_stats(self.path)["sources"]["bytes"], size)
        self.assertEqual(repo.get_dashboard_overview(self.path)["sources"]["bytes"], size)
        self.assertEqual(repo.get_media(result["media_ids"][0], self.path)["total_bytes"], size)

    def test_one_failed_source_rolls_back_only_its_own_work(self):
        insert = repo.insert_source
        def fail_one(connection, mid, batch, source):
            result = insert(connection, mid, batch, source)
            if source.title == "Broken":
                raise sqlite3.IntegrityError("simulated source failure")
            return result
        with patch.object(repo, "insert_source", fail_one):
            result = repo.import_content("Broken https://115.com/s/bad\nGood https://115.com/s/ok", "input", db_path=self.path)
        self.assertEqual((result["errors"], result["inserted"], len(result["media_ids"])), (1, 1, 1))
        with connect(self.path) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT title FROM media_items")], ["Good"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_records").fetchone()[0], 1)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())


class SearchPrivacyTests(unittest.TestCase):
    def test_codes_removed_before_parsing_and_all_external_queries(self):
        for label in ("提取码：", "提取码:: ", "pwd ", "访问密码="):
            with self.subTest(label=label):
                title = f"示例影片 {label}Marker17"
                parsed = parse_share_line(f"{title} https://115.com/s/one")
                self.assertEqual(parsed.title, "示例影片")
                self.assertIn("Marker17", parsed.url)
                item = {"title": title, "year": 2024, "sources": [
                    {"raw_label": title, "metadata_json": json.dumps({"extra": title})},
                ]}
                client = tmdb.TmdbClient(api_key="test")
                client.request = Mock(return_value={"results": []})
                client.search(item)
                self.assertTrue(client.request.called)
                self.assertNotIn("marker17", str(client.request.call_args_list).lower())
                imdb = Mock()
                imdb.exact_matches.return_value = []
                client.imdb_fallback(item, imdb)
                self.assertTrue(imdb.exact_matches.called)
                self.assertNotIn("marker17", str(imdb.exact_matches.call_args_list).lower())

    def test_film_titles_that_resemble_credential_labels(self):
        for name in ("Secret Invasion", "The Secret Life of Walter Mitty", "达芬奇密码"):
            parsed = parse_share_line(f"{name} (2006) https://115.com/s/one")
            self.assertEqual((parsed.title, parsed.year), (name, 2006))

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend.admin_access import parse_admin_networks
from backend.api_auth import AdminAuth
from backend.fastapi_app import create_app
from backend.repository import get_media, import_content, link_tmdb, list_media, save_candidates
from backend.schema import connect
from backend.tmdb import TmdbClient, TmdbError, bulk_match_status, start_bulk_match

try:
    from live_server import live_server
except ImportError:  # pragma: no cover
    from tests.live_server import live_server

ADMIN_TOKEN = "manual-search-admin-token-0123456789"


def api_app(db: Path, directory: Path):
    return create_app(
        db,
        static_dir=directory / "dist",
        admin_auth=AdminAuth(
            token=ADMIN_TOKEN,
            token_source="env",
            networks=parse_admin_networks("127.0.0.1/32"),
        ),
        start_worker=False,
        ingestion_config_path=directory / "ingestion.json",
    )


def api_request(base: str, path: str, *, data=None, content_type="application/json"):
    headers = {"X-Admin-Token": ADMIN_TOKEN}
    if data is not None:
        headers["Content-Type"] = content_type
    return Request(base + path, data=data, headers=headers)


class ManualTmdbSearchTests(unittest.TestCase):
    def setUp(self):
        self.client = TmdbClient(api_key="test")
        self.rows = [
            {"id": 10, "media_type": "movie", "title": "Sakura", "release_date": "2023-06-10"},
            {"id": 11, "media_type": "movie", "title": "Cherry Blossom", "release_date": "2020-11-13"},
            {"id": 10, "media_type": "tv", "name": "Sakura", "first_air_date": "2020-01-01"},
            {"id": 12, "media_type": "person", "name": "Sakura"},
            {"id": 13, "media_type": "movie", "title": "Sakura", "release_date": ""},
        ]
        self.client.request = Mock(return_value={"results": self.rows, "total_pages": 3, "total_results": 50})

    def test_automatic_match_cannot_overwrite_confirmed_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "test.db"
            result = import_content("Film (2024) https://115.com/s/guard", "test", db_path=db)
            media_id = result["media_ids"][0]
            link_tmdb(media_id, {"tmdb_id": 42, "media_type": "movie", "title": "Manual"}, 1, "manual", db)
            save_candidates(media_id, [], "review", db_path=db)
            link_tmdb(media_id, {"tmdb_id": 99, "media_type": "movie", "title": "Auto"}, 1, "auto", db, only_if_unmatched=True)
            with connect(db) as connection:
                row = connection.execute("SELECT tmdb_id, tmdb_status, tmdb_title FROM media_items WHERE id=?", (media_id,)).fetchone()
            self.assertEqual(tuple(row), (42, "matched", "Manual"))

    def test_background_match_returns_immediately_and_deduplicates(self):
        started, release = threading.Event(), threading.Event()
        def run(*args, **kwargs):
            started.set()
            release.wait(2)
            return {"processed": 1, "matched": 1}
        with tempfile.TemporaryDirectory() as directory, patch("backend.tmdb.TmdbClient") as client, patch("backend.tmdb.bulk_match", side_effect=run) as match:
            client.return_value.configured = True
            db = Path(directory) / "test.db"
            try:
                self.assertTrue(start_bulk_match(20, db)["running"])
                self.assertTrue(started.wait(1))
                self.assertTrue(start_bulk_match(20, db)["running"])
                self.assertEqual(match.call_count, 1)
            finally:
                release.set()
            for _ in range(100):
                state = bulk_match_status(db)
                if not state["running"]:
                    break
                threading.Event().wait(0.01)
            self.assertEqual(state["matched"], 1)

    def test_manual_results_preserve_order_types_and_different_years_without_scoring(self):
        result = self.client.manual_search(" Sakura ")
        self.assertEqual([(r["tmdb_id"], r["media_type"]) for r in result["results"]], [(10, "movie"), (11, "movie"), (10, "tv")])
        self.assertEqual(result["excluded_undated"], 1)
        self.assertEqual((result["query"], result["page"], result["pages"]), ("Sakura", 1, 3))
        self.assertTrue(all("score" not in row and "payload" not in row for row in result["results"]))
        self.client.request.assert_called_once_with("/search/multi", {"query": "Sakura", "language": "zh-CN", "page": 1, "include_adult": "false"})

    def test_search_type_page_and_adult_options_are_forwarded(self):
        self.client.request.return_value = {"results": [{"id": 1, "name": "Show", "first_air_date": "2025-01-01"}], "total_pages": 8}
        result = self.client.manual_search("Show", media_type="tv", page=2, include_adult=True)
        self.assertEqual(result["results"][0]["media_type"], "tv")
        self.client.request.assert_called_once_with("/search/tv", {"query": "Show", "language": "zh-CN", "page": 2, "include_adult": "true"})

    def test_duplicate_ids_are_deduplicated_within_type_only(self):
        self.rows.extend(self.rows[:3])
        self.assertEqual(len(self.client.manual_search("Sakura")["results"]), 3)

    def test_people_missing_years_and_malformed_rows_are_not_linkable(self):
        self.client.request.return_value = {"results": [None, {"id": True, "title": "Bad"}, {"id": -1, "media_type": "movie"}, *self.rows[3:]], "total_pages": 2}
        result = self.client.manual_search("Sakura")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["excluded_undated"], 1)

    def test_invalid_input_never_sends_a_tmdb_request(self):
        for query, params in [(" ", {}), ("x" * 201, {}), ("Show", {"media_type": "person"}),
                              ("Show", {"page": 0}), ("Show", {"page": 501}), ("Show", {"page": True})]:
            with self.subTest(query=query, params=params), self.assertRaises(ValueError):
                self.client.manual_search(query, **params)
        self.client.request.assert_not_called()

    def test_empty_response_and_max_pages_follow_tmdb_bounds(self):
        self.client.request.return_value = {"results": [], "total_pages": 0}
        self.assertEqual(self.client.manual_search("empty")["pages"], 1)
        self.client.request.return_value = {"results": [], "total_pages": 1000}
        self.assertEqual(self.client.manual_search("big")["pages"], 500)

    def test_network_errors_are_not_an_empty_search_result(self):
        self.client.request.side_effect = TmdbError("TMDB unavailable", 429)
        with self.assertRaises(TmdbError):
            self.client.manual_search("Sakura")
        self.assertEqual(self.client.request.call_count, 1)

    def test_invalid_response_is_a_clear_search_error(self):
        for payload in [None, [], {}, {"results": {}}, {"results": [], "total_pages": "invalid"}]:
            self.client.request.return_value = payload
            with self.subTest(payload=payload), self.assertRaises(TmdbError):
                self.client.manual_search("Sakura")

    def test_movie_search_does_not_return_unexpected_tv_rows(self):
        self.assertEqual([r["tmdb_id"] for r in self.client.manual_search("Sakura", media_type="movie")["results"]], [10, 11])

    def test_public_api_is_read_only_and_does_not_access_shares(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "test.db"
            import_content("Sakura (2020) https://115.com/s/test", "test.txt", db_path=db)
            mid = list_media(db_path=db)["items"][0]["id"]
            save_candidates(mid, [{"tmdb_id": 3, "media_type": "movie", "title": "Kept", "score": 0.9}], "review", db_path=db)
            before = get_media(mid, db)
            app = api_app(db, Path(directory))
            with live_server(app) as base, patch(
                "backend.fastapi_app.TmdbClient", return_value=self.client
            ), patch("backend.share115.Share115Client._fetch_page", side_effect=AssertionError("must not access 115")):
                url = base + "/api/tmdb/search"
                with urlopen(api_request(base, "/api/tmdb/search?q=Sakura&type=tv&page=2&include_adult=true"), timeout=10) as response:
                    payload = json.load(response)
                self.assertEqual(payload["page"], 2)
                self.assertTrue(payload["include_adult"])
                self.assertEqual(get_media(mid, db), before)
                self.assertNotIn("api_key", json.dumps(payload))
                with self.assertRaises(HTTPError) as error:
                    urlopen(api_request(base, "/api/tmdb/search?q=Sakura&page=0"), timeout=10)
                self.assertEqual(error.exception.code, 422)
                self.client.request.side_effect = TmdbError("unavailable")
                with self.assertRaises(HTTPError) as error:
                    urlopen(api_request(base, "/api/tmdb/search?q=Sakura"), timeout=10)
                self.assertEqual(error.exception.code, 502)

    def test_a_manual_result_can_be_linked_through_the_existing_api(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "test.db"
            import_content("Sakura (2020) https://115.com/s/test", "test.txt", db_path=db)
            mid = list_media(db_path=db)["items"][0]["id"]
            app = api_app(db, Path(directory))
            details = {"tmdb_id": 10, "media_type": "tv", "title": "Sakura", "release_date": "2020-01-01"}
            with live_server(app) as base, patch(
                "backend.fastapi_app.TmdbClient", return_value=self.client
            ), patch.object(self.client, "details", return_value=details) as lookup:
                with urlopen(api_request(base, "/api/tmdb/search?q=Sakura"), timeout=10) as response:
                    candidate = json.load(response)["results"][-1]
                request = api_request(base, f"/api/media/{mid}/tmdb/link", data=json.dumps({
                    "tmdb_id": candidate["tmdb_id"], "media_type": candidate["media_type"], "method": "manual",
                }).encode())
                with urlopen(request, timeout=10) as response:
                    linked = json.load(response)
            lookup.assert_called_once_with("tv", 10)
            self.assertEqual((linked["tmdb_status"], linked["tmdb_id"], linked["tmdb_media_type"], linked["match_method"]), ("matched", 10, "tv", "manual"))
            self.assertEqual(linked["source_count"], 1)


if __name__ == "__main__":
    unittest.main()

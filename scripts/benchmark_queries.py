#!/usr/bin/env python3
"""Reproducible SQLite query benchmark for the PanBox read paths.

The script creates a throwaway database, never uses ``data/media.db``, and
reports cold/warm timings plus query plans. It is intentionally dependency-free
so it can be run on the NAS with the repository's Python environment.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.repository import get_dashboard_overview, get_stats, import_content
from backend.resources import get_resource_filters, list_resources
from backend.schema import DEFAULT_DB_PATH, connect, init_db, resolve_db_path


def build_fixture(path: Path, media_count: int, sources_per_media: int, raw_size: int) -> None:
    # Reserve the exact path SQLite will open, before running any migrations.
    path = resolve_db_path(path)
    if path in (DEFAULT_DB_PATH.resolve(), resolve_db_path(None)):
        raise ValueError("不能使用业务数据库路径进行基准测试")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=False)
    init_db(path)
    chunk = ("标题与频道原文用于基准测试。" * ((raw_size // 10) + 1))[:raw_size]
    rows = []
    for media_id in range(media_count):
        title = f"基准电影 {media_id:05d}"
        lines = [f"{title} (2024) https://115.com/s/benchmark-{media_id:05d}?password=abcd"]
        for source_id in range(1, sources_per_media):
            digest = f"{media_id * sources_per_media + source_id:032x}"
            lines.append(f"ed2k://|file|{title} (2024).mkv|1024|{digest}|/")
        rows.append("\n".join(lines))
    # Import through the normal parser so the fixture has the same indexes,
    # search_text materialisation and classification as a real local import.
    for index, content in enumerate(rows):
        import_content(content, f"benchmark-{index}.txt", kind="mixed", db_path=path)
    with connect(path) as db:
        db.execute("UPDATE source_records SET raw_text = ? WHERE import_id IN "
                   "(SELECT id FROM imports WHERE source_name LIKE 'benchmark-%.txt')", (chunk,))
        db.commit()


def explain(path: Path, sql: str, args=()) -> list[str]:
    with connect(path) as db:
        return [str(row[3]) for row in db.execute("EXPLAIN QUERY PLAN " + sql, args)]


def timed(fn, repeats: int) -> dict[str, float | list[float]]:
    samples = []
    for _ in range(max(1, repeats)):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    ordered = sorted(samples)
    return {"min_ms": round(min(samples), 3), "p50_ms": round(statistics.median(samples), 3),
            "p95_ms": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 3),
            "max_ms": round(max(samples), 3), "samples_ms": [round(item, 3) for item in samples]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", type=int, default=1000)
    parser.add_argument("--sources-per-media", type=int, default=3)
    parser.add_argument("--raw-size", type=int, default=1024)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--db", type=Path, help="Optional throwaway database path")
    args = parser.parse_args()
    if min(args.media, args.sources_per_media, args.raw_size, args.repeats) < 1:
        parser.error("all numeric values must be positive")
    owned = tempfile.TemporaryDirectory(prefix="panbox-benchmark-") if args.db is None else None
    db = resolve_db_path(args.db) if args.db else Path(owned.name) / "benchmark.db"
    try:
        try:
            build_fixture(db, args.media, args.sources_per_media, args.raw_size)
        except (FileExistsError, ValueError):
            parser.error("--db 必须指向尚不存在的独立测试库")
        with connect(db) as connection:
            media = connection.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
            sources = connection.execute("SELECT COUNT(*) FROM source_records").fetchone()[0]
        calls = {
            "stats": lambda: get_stats(db),
            "dashboard_overview": lambda: get_dashboard_overview(db, days=30),
            "resources_empty": lambda: list_resources(q="", resource_group="all", page=1, page_size=30, db_path=db),
            "resource_filters": lambda: get_resource_filters(db),
            "resources_keyword": lambda: list_resources(q="基准电影 0001", resource_group="all", page=1, page_size=30, db_path=db),
            "resources_provider": lambda: list_resources(provider="115", resource_group="all", page=1, page_size=30, db_path=db),
        }
        results = {"fixture": {"media": media, "sources": sources, "raw_size": args.raw_size}, "queries": {}}
        # First invocation is cold; subsequent calls exercise the local read cache.
        for name, fn in calls.items():
            cold = timed(fn, 1)
            hot = timed(fn, args.repeats)
            results["queries"][name] = {"cold": cold, "hot": hot}
        results["explain"] = {
            "stats_sources": explain(db, "SELECT COUNT(*), SUM(file_size) FROM source_records"),
            "dashboard_received": explain(db, "SELECT COUNT(*) FROM ingestion_events WHERE received_at >= ?", ("1970-01-01",)),
            "resource_availability": explain(db, "SELECT COUNT(*) FROM source_records WHERE availability_status = ?", ("unknown",)),
        }
        print(json.dumps(results, ensure_ascii=False, indent=2))
    finally:
        if owned:
            owned.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

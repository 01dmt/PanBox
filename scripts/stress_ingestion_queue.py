#!/usr/bin/env python3
"""Bounded queue stress check using only local mock tasks."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.ingestion import IngestionTaskQueue, QueueFullError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--capacity", type=int, default=64)
    args = parser.parse_args()
    if min(args.tasks, args.workers, args.capacity) < 1:
        parser.error("tasks, workers and capacity must be positive")
    completed = set()
    lock = threading.Lock()
    queue = IngestionTaskQueue(workers=args.workers, max_pending=args.capacity)

    def task(number: int):
        time.sleep(0.001)
        with lock:
            completed.add(number)

    def submit(number: int):
        deadline = time.monotonic() + max(30.0, args.tasks / max(args.workers, 1))
        attempts = 0
        while time.monotonic() < deadline:
            attempts += 1
            try:
                return {"admitted": bool(queue.submit(task, number, task_key=f"task:{number}")), "attempts": attempts}
            except QueueFullError:
                time.sleep(0.001)
        return {"admitted": False, "attempts": attempts}

    try:
        with ThreadPoolExecutor(max_workers=min(32, args.tasks)) as executor:
            submissions = list(executor.map(submit, range(args.tasks)))
            admitted = sum(int(item["admitted"]) for item in submissions)
        queue.wait_idle(timeout=max(10, args.tasks / max(args.workers, 1)))
        stats = queue.stats()
        print(json.dumps({"requested": args.tasks, "admitted": admitted,
                          "submission_attempts": sum(item["attempts"] for item in submissions),
                          "completed": len(completed), "lost_admitted": admitted - len(completed),
                          "stats": stats}, ensure_ascii=False, indent=2))
        if admitted != len(completed) or stats["running"] != 0 or stats["pending"] != 0:
            return 1
    finally:
        queue.shutdown(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

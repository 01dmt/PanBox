from __future__ import annotations

import threading
import time
import unittest

from backend.ingestion import IngestionTaskQueue, QueueFullError


class IngestionTaskQueueTests(unittest.TestCase):
    def test_admission_is_bounded_and_shutdown_stops_accepting(self):
        started = threading.Event()
        release = threading.Event()

        def blocking_task():
            started.set()
            release.wait(2)

        task_queue = IngestionTaskQueue(workers=1, max_pending=1)
        self.addCleanup(lambda: (release.set(), task_queue.shutdown(timeout=2)))
        task_queue.submit(blocking_task)
        self.assertTrue(started.wait(1))
        task_queue.submit(lambda: None)
        with self.assertRaises(QueueFullError):
            task_queue.submit(lambda: None)
        self.assertEqual(task_queue.stats()["pending"], 1)

        task_queue.shutdown(timeout=0)
        with self.assertRaises(QueueFullError):
            task_queue.submit(lambda: None)
        release.set()
        time.sleep(0.05)
        stats = task_queue.stats()
        self.assertEqual(stats["accepted"], 2)
        self.assertGreaterEqual(stats["rejected"], 2)
        self.assertEqual(stats["completed"], 2)
        self.assertEqual(stats["failed"], 0)
        self.assertTrue(task_queue.wait_idle(1))

    def test_worker_exception_does_not_kill_the_worker(self):
        completed = threading.Event()

        def broken_task():
            raise RuntimeError("expected test failure")

        def healthy_task():
            completed.set()

        task_queue = IngestionTaskQueue(workers=1, max_pending=2)
        self.addCleanup(lambda: task_queue.shutdown(timeout=2))
        task_queue.submit(broken_task)
        task_queue.submit(healthy_task)
        self.assertTrue(completed.wait(1))
        self.assertEqual(task_queue.stats()["running"], 0)
        self.assertTrue(task_queue.wait_idle(1))
        self.assertEqual(task_queue.stats()["failed"], 1)
        self.assertEqual(task_queue.stats()["completed"], 1)

    def test_task_key_deduplicates_inflight_work_and_is_released_after_completion(self):
        started = threading.Event()
        release = threading.Event()
        completed = threading.Event()

        def blocking_task():
            started.set()
            release.wait(2)

        task_queue = IngestionTaskQueue(workers=1, max_pending=2)
        self.addCleanup(lambda: (release.set(), task_queue.shutdown(timeout=2)))
        self.assertTrue(task_queue.submit(blocking_task, task_key="event:1"))
        self.assertTrue(started.wait(1))
        self.assertFalse(task_queue.submit(lambda: None, task_key="event:1"))
        release.set()
        time.sleep(0.05)
        self.assertTrue(task_queue.submit(completed.set, task_key="event:1"))
        self.assertTrue(completed.wait(1))
        self.assertGreaterEqual(task_queue.stats()["deduplicated"], 1)

    def test_wait_idle_after_shutdown_does_not_busy_wait(self):
        task_queue = IngestionTaskQueue(workers=1, max_pending=1)
        task_queue.shutdown(timeout=1)
        started = time.monotonic()
        self.assertTrue(task_queue.wait_idle(0.2))
        self.assertLess(time.monotonic() - started, 0.05)


if __name__ == "__main__":
    unittest.main()

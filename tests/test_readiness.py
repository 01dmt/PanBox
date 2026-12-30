"""Read-only diagnostics and offline tests for the actual deployment script."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import app
from backend.schema import init_db


class DatabaseCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "检查 #1?mode=rwc.db"

    def check(self, expected):
        out = io.StringIO()
        with patch.object(app, "load_env"), patch.object(sys, "argv", ["app.py", "--db", str(self.path), "check-db"]), \
             contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as result:
            app.main()
        self.assertEqual(result.exception.code, 0 if expected else 1)
        report = json.loads(out.getvalue())
        self.assertIs(report["ok"], expected)
        return report

    def test_missing_database_and_parent_are_not_created(self):
        self.path = self.path.parent / "missing" / "media.db"
        self.assertIn("error", self.check(False))
        self.assertFalse(self.path.parent.exists())

    def test_legacy_database_is_reported_without_running_migrations(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE original (body TEXT)")
            db.execute("INSERT INTO original VALUES ('保留原文')")
            db.commit()
        before = self.path.read_bytes()
        report = self.check(False)
        self.assertIn("schema_migrations", report["missing"]["tables"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_unreadable_format_is_a_failed_json_check(self):
        original = b"not a sqlite database"
        self.path.write_bytes(original)
        self.assertIn("error", self.check(False))
        self.assertEqual(self.path.read_bytes(), original)

    def test_foreign_key_violation_is_reported_without_removing_the_source(self):
        init_db(self.path)
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("""INSERT INTO source_records(media_id, source_type, source_key, raw_text, raw_label, url, created_at)
                          VALUES(777, '115', 'orphan', '保留原文', '样本', 'local', '2026')""")
            db.commit()
            report = self.check(False)
            self.assertEqual(report["foreign_key_check"][0][0], "source_records")
            self.assertEqual(db.execute("SELECT media_id, raw_text FROM source_records").fetchall(), [(777, "保留原文")])

    def test_live_wal_and_schema_damage_are_visible_without_any_repair(self):
        init_db(self.path)
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            self.assertTrue(self.check(True)["foreign_keys"])
            db.execute("DROP INDEX idx_sources_stats")
            db.execute("DELETE FROM schema_migrations WHERE name='source_metadata_search_v1'")
            db.commit()
            wal = Path(str(self.path) + "-wal")
            before = self.path.read_bytes(), wal.read_bytes()
            report = self.check(False)
            self.assertEqual(report["missing"]["indexes"], ["idx_sources_stats"])
            self.assertEqual(report["missing"]["migrations"], ["source_metadata_search_v1"])
            self.assertEqual((self.path.read_bytes(), wal.read_bytes()), before)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_sources_stats'").fetchone())


class DeploymentReadinessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bin = Path(temp.name)
        self.script = Path(__file__).resolve().parents[1] / "scripts" / "deploy-nas.sh"
        # The script runs with no real SSH, rsync, scp or Docker in PATH.
        for name, executable in (("python3", sys.executable), ("seq", shutil.which("seq")), ("dirname", shutil.which("dirname"))):
            (self.bin / name).symlink_to(executable)
        for name in ("rsync", "sleep"):
            self.stub(name, "exit 0")
        self.stub("ssh", """
case "$2" in
    *"/api/health/live"*) echo live >> "$CALLS"; exit "$LIVE_STATUS" ;;
    *"/api/health"*) echo full >> "$CALLS"; printf '%s' "$HEALTH"; exit "$CURL_STATUS" ;;
    *" ps") echo ps >> "$CALLS" ;;
esac
exit 0
""")

    def stub(self, name, code):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + code + "\n")
        path.chmod(0o700)

    def deploy(self, report, live_status=0, curl_status=0):
        calls = self.bin / "calls"
        calls.write_text("")
        env = {"PATH": str(self.bin), "PANBOX_NAS_HOST": "test.invalid", "HEALTH": report,
               "LIVE_STATUS": str(live_status), "CURL_STATUS": str(curl_status), "CALLS": str(calls)}
        result = subprocess.run(["/bin/bash", str(self.script)], env=env, capture_output=True, text=True, timeout=10)
        return result, calls.read_text().splitlines()

    def test_missing_local_python_fails_before_remote_changes(self):
        (self.bin / "python3").unlink()
        result, calls = self.deploy('{}')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("python3", result.stderr)
        self.assertNotIn("准备 NAS", result.stdout)
        self.assertEqual(calls, [])

    def test_success_requires_liveness_and_full_readiness(self):
        result, calls = self.deploy('{"ok":true,"database":"ok"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("已就绪", result.stdout)
        self.assertEqual(calls, ["live", "full", "ps"])

    def test_http_success_alone_and_invalid_json_cannot_announce_readiness(self):
        for report in ('{"ok":false,"database":"error"}', '{"ok":true,"database":"error"}',
                       '{"ok":"false","database":"ok"}', '{"ok":true}', '[]', '<html>proxy</html>', ''):
            with self.subTest(report=report):
                result, calls = self.deploy(report)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("已就绪", result.stdout)
                self.assertEqual(calls, ["live", "full"])

    def test_transport_failure_and_liveness_timeout_fail_closed(self):
        good = '{"ok":true,"database":"ok"}'
        result, calls = self.deploy(good, curl_status=28)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["live", "full"])
        result, calls = self.deploy(good, live_status=7)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["live"] * 30)

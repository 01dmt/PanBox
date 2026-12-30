import tempfile
import unittest
from pathlib import Path

from backend.repository import import_content
from backend.schema import connect
from scripts.benchmark_queries import build_fixture


class ScriptSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_benchmark_refuses_existing_database_and_symlink(self):
        path = self.root / "original.db"
        import_content("Existing https://115.com/s/test", "existing", db_path=path)
        alias = self.root / "alias.db"
        alias.symlink_to(path)
        for target in (path, alias):
            with self.assertRaises(FileExistsError):
                build_fixture(target, 2, 3, 128)
        with connect(path) as db:
            rows = db.execute("SELECT raw_text FROM source_records").fetchall()
            self.assertEqual([r[0] for r in rows], ["Existing https://115.com/s/test"])

    def test_benchmark_fixture_matches_requested_scale(self):
        path = self.root / "new.db"
        build_fixture(path, 2, 3, 128)
        with connect(path) as db:
            rows = db.execute("SELECT count(*),min(length(raw_text)) FROM source_records GROUP BY media_id").fetchall()
            self.assertEqual([tuple(row) for row in rows], [(3, 128), (3, 128)])

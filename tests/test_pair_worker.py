"""Run the Worker offline with its production SQL and a temporary SQLite database."""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

NODE = shutil.which("node")
PAIRING = Path(__file__).resolve().parents[1] / "pairing"


class PairWorkerTests(unittest.TestCase):
    def test_upgrade_preserves_live_budgets_on_repeat(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.create_function("unixepoch", 0, lambda: 1700000000)
        db.executescript("""
            CREATE TABLE claim_attempts(id TEXT PRIMARY KEY, handle TEXT, bucket TEXT, expires INTEGER);
            CREATE INDEX claim_failures ON claim_attempts(bucket,expires) WHERE bucket IS NOT NULL;
        """)
        db.executescript((PAIRING / "schema.sql").read_text())
        # Old and new Workers can both write while the deployment rolls out.
        db.executescript("""
            INSERT INTO claim_attempts VALUES ('b','h',NULL,unixepoch()+60);
            INSERT INTO claim_attempts VALUES ('a','h','network',unixepoch()+60);
            INSERT INTO claim_attempts VALUES ('expired','h',NULL,unixepoch());
        """)
        for _ in range(2):
            for file in ("schema.sql", "upgrade-claims.sql"):
                db.executescript((PAIRING / file).read_text())
            self.assertEqual(db.execute("SELECT bucket FROM claim_attempts ORDER BY id").fetchall(),
                             [("network",), ("b",)])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO claim_attempts VALUES ('c','h',NULL,1)")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "db.sqlite"
            db = sqlite3.connect(path)
            try:
                db.executescript((PAIRING / "schema.sql").read_text())
            finally:
                db.close()
            subprocess.run([NODE, "--test", "test_worker.mjs"], cwd=PAIRING,
                           env={**os.environ, "PYTHON": sys.executable, "TEST_DB": str(path)},
                           check=True, timeout=30)

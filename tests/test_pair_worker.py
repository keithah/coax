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


@unittest.skipUnless(NODE, "node is not installed")
class PairWorkerTests(unittest.TestCase):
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

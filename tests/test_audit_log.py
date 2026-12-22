import os
import shutil
import tempfile
import unittest
from unittest import mock

from app import audit


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def test_record_and_read_newest_first(self):
        audit.record(self.dir, "login", "Keith", "203.0.113.9", "tunnel")
        audit.record(self.dir, "change", "local", "192.168.1.5", "local", method="PUT", path="/api/config", status=200)
        rows = audit.read(self.dir)
        self.assertEqual([r["event"] for r in rows], ["change", "login"])
        self.assertEqual(rows[0]["method"], "PUT")
        self.assertEqual(rows[1]["ip"], "203.0.113.9")
        self.assertIn("at", rows[0])
        self.assertEqual(len(audit.read(self.dir, limit=1)), 1)

    def test_path_query_dropped_and_name_trimmed(self):
        audit.record(self.dir, "change", "local", "1.2.3.4", "local", path="/api/x?password=p")
        audit.record(self.dir, "login_failed", "-", "1.2.3.4", "remote", name="n" * 200)
        with open(os.path.join(self.dir, "audit.jsonl")) as handle:
            text = handle.read()
        self.assertNotIn("password=p", text)
        rows = audit.read(self.dir)
        self.assertEqual(rows[1]["path"], "/api/x")
        self.assertEqual(len(rows[0]["name"]), 64)

    def test_rotation(self):
        with mock.patch.object(audit, "AUDIT_MAX", 300):
            for i in range(20):
                audit.record(self.dir, "change", "local", "1.2.3.4", "local", path="/api/%d" % i)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "audit.jsonl.1")))
        rows = audit.read(self.dir, limit=100)
        self.assertEqual(rows[0]["path"], "/api/19")
        self.assertGreater(len(rows), 3)

    def test_text_that_is_not_unicode_is_still_recorded(self):
        for name in ("\ud800x", "Café TV"):
            audit.record(self.dir, "device_added", "Sam", "203.0.113.9", "remote", name=name)
            self.assertEqual(audit.read(self.dir)[0]["name"], name)

    def test_never_raises(self):
        audit.record(os.path.join(self.dir, "missing", "\0bad"), "login", "x", "1.2.3.4", "local")
        self.assertEqual(audit.read(os.path.join(self.dir, "nope")), [])


if __name__ == "__main__":
    unittest.main()

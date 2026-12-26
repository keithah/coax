"""The recordings file store (app.recordings.store) in a temp folder."""
import os
import tempfile
import unittest
from collections import namedtuple
from unittest import mock

from app.recordings import store

Usage = namedtuple("Usage", "total used free")
ROW = {"file": "v0-1.m4s", "duration": 4.0, "keys": ['#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://made-up"'],
       "map": "v0-init.mp4", "discontinuity": False}


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.root = os.path.join(tmp.name, "recordings")
        os.mkdir(self.root)
        self.store = store.Store(self.root)

    def new(self, start=100.0, owner="pat"):
        channel = {"uid": "c1", "name": "Raccoon Network HD", "url": "https://8.8.8.8/a.m3u8?token=abc"}
        return self.store.create(owner, channel, "p1", "s1", start, start + 60, "shared")

    def read(self, rec_id, name="recording.json"):
        with open(os.path.join(self.root, rec_id, name), "rb") as handle:
            return handle.read()

    def test_create_and_get(self):
        rec = self.new()
        self.assertRegex(rec["id"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(rec, {
            "id": rec["id"], "owner": "pat", "channel": {"uid": "c1", "name": "Raccoon Network HD"},
            "provider": "p1", "stream": "s1", "start": 100.0, "end": 160.0, "copy": "shared", "systems": [],
            "key_ids": [], "state": "recording", "reason": "", "refused": [], "tracks": []})
        self.assertEqual(store.Store(self.root).get(rec["id"]), rec)

    def test_all_newest_first_and_skips_what_is_not_a_recording(self):
        old, new = self.new(100.0), self.new(900.0)
        os.mkdir(os.path.join(self.root, "lost+found"))
        os.mkdir(os.path.join(self.root, "0" * 32))
        self.assertEqual([r["id"] for r in self.store.all()], [new["id"], old["id"]])
        self.assertEqual(store.Store(os.path.join(self.tmp, "missing")).all(), [])

    def test_update_and_delete(self):
        rec = self.new()
        self.assertEqual(self.store.update(rec["id"], state="done")["state"], "done")
        self.assertEqual(self.store.get(rec["id"])["state"], "done")
        self.store.delete(rec["id"])
        self.assertEqual(os.listdir(self.root), [])
        self.assertIsNone(self.store.get(rec["id"]))
        self.store.delete(rec["id"])

    def test_nothing_brings_a_deleted_recording_back(self):
        rec_id = self.new()["id"]
        self.store.delete(rec_id)
        for call in (lambda: self.store.update(rec_id, state="done"),
                     lambda: self.store.add_track(rec_id, {"id": "v0", "kind": "video", "line": ""}),
                     lambda: self.store.append(rec_id, "v0", ROW),
                     lambda: self.store.write(rec_id, "v0-1.m4s", b"x"),
                     lambda: self.store.set_position(rec_id, "pat", 1.0)):
            self.assertRaises(KeyError, call)
        self.assertEqual(os.listdir(self.root), [])

    def test_tracks_keep_order_and_no_source_address(self):
        rec_id = self.new()["id"]
        url = "https://8.8.8.8/v.m3u8?token=abc"
        self.store.add_track(rec_id, {"id": "v0", "kind": "video", "line": "#V", "url": url})
        self.store.add_track(rec_id, {"id": "a0", "kind": "audio", "line": "#A", "url": ""})
        self.store.add_track(rec_id, {"id": "a1", "kind": "audio", "line": "#B"})
        self.assertEqual(self.store.get(rec_id)["tracks"], [
            {"id": "v0", "kind": "video", "line": "#V"},
            {"id": "a0", "kind": "audio", "line": "#A", "url": ""},
            {"id": "a1", "kind": "audio", "line": "#B"}])
        self.assertNotIn(b"token=abc", self.read(rec_id))

    def test_rows_keep_order_across_a_restart(self):
        rec_id = self.new()["id"]
        second = dict(ROW, file="v0-2.m4s", discontinuity=True)
        self.store.append(rec_id, "v0", ROW)
        store.Store(self.root).append(rec_id, "v0", second)
        self.assertEqual(store.Store(self.root).rows(rec_id, "v0"), [ROW, second])
        self.assertEqual(self.store.rows(rec_id, "a0"), [])
        self.assertEqual(self.store.rows(rec_id, "../v0"), [])
        self.assertRaises(ValueError, self.store.append, rec_id, "../v0", ROW)

    def test_has_rows(self):
        rec_id = self.new()["id"]
        path = os.path.join(self.root, rec_id, "v0.jsonl")
        self.assertFalse(self.store.has_rows(rec_id, "v0"))
        with open(path, "w") as handle:
            handle.write('{"file": "v0-')   # torn by a crash
        self.assertFalse(self.store.has_rows(rec_id, "v0"))
        os.remove(path)
        self.store.append(rec_id, "v0", ROW)
        self.assertTrue(self.store.has_rows(rec_id, "v0"))
        self.assertFalse(self.store.has_rows(rec_id, "../v0"))
        self.assertFalse(self.store.has_rows("0" * 32, "v0"))

    def test_a_torn_row_does_not_take_the_next_one_with_it(self):
        rec_id = self.new()["id"]
        self.store.append(rec_id, "v0", ROW)
        with open(os.path.join(self.root, rec_id, "v0.jsonl"), "a") as handle:
            handle.write('{"file": "v0-')
        second = dict(ROW, file="v0-2.m4s")
        self.store.append(rec_id, "v0", second)
        with self.assertLogs("coax.recordings", "WARNING"):
            self.assertEqual(self.store.rows(rec_id, "v0"), [ROW, second])

    def test_write_and_path(self):
        rec_id = self.new()["id"]
        self.store.write(rec_id, "v0-1.m4s", b"segment")
        path = self.store.path(rec_id, "v0-1.m4s")
        self.assertEqual(path, os.path.realpath(os.path.join(self.root, rec_id, "v0-1.m4s")))
        self.assertEqual(self.read(rec_id, "v0-1.m4s"), b"segment")
        for name in ("../recording.json", "/etc/passwd", "a%2f..%2fb.mp4", "recording.json", "a.mp4\n", "A.mp4", "",
                     "a" * 65 + ".mp4"):
            self.assertIsNone(self.store.path(rec_id, name), name)
            self.assertRaises(ValueError, self.store.write, rec_id, name, b"x")
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, rec_id))), ["recording.json", "v0-1.m4s"])

    def test_a_symlink_out_of_the_folder_is_refused(self):
        rec_id = self.new()["id"]
        outside = os.path.join(self.tmp, "outside.mp4")
        with open(outside, "wb") as handle:
            handle.write(b"secret")
        os.symlink(outside, os.path.join(self.root, rec_id, "x.mp4"))
        self.assertIsNone(self.store.path(rec_id, "x.mp4"))

    def test_bad_ids_are_unknown(self):
        rec = self.new()
        for bad in ("", ".", "..", "../recordings", rec["id"].upper(), rec["id"] + "\n", "0" * 32, None):
            self.assertIsNone(self.store.get(bad), repr(bad))
            self.assertIsNone(self.store.path(bad, "a.mp4"), repr(bad))
            self.assertEqual(self.store.rows(bad, "v0"), [])
            self.assertEqual(self.store.position(bad, "pat"), 0.0)
            self.assertRaises(KeyError, self.store.update, bad, state="done")
            self.store.delete(bad)
        self.assertEqual(self.store.all(), [rec])

    def test_write_stops_at_the_floor_but_the_state_can_still_be_saved(self):
        rec_id = self.new()["id"]
        with mock.patch("shutil.disk_usage", return_value=Usage(0, 0, store.FLOOR - 1)):
            self.assertRaises(store.Full, self.store.write, rec_id, "v0-1.m4s", b"x")
            self.store.update(rec_id, state="stopped")
        self.assertEqual(os.listdir(os.path.join(self.root, rec_id)), ["recording.json"])
        with mock.patch("shutil.disk_usage", return_value=Usage(0, 0, store.FLOOR)):
            self.store.write(rec_id, "v0-1.m4s", b"x")

    def test_positions_are_per_user(self):
        rec_id = self.new()["id"]
        self.assertEqual(self.store.position(rec_id, "pat"), 0.0)
        self.store.set_position(rec_id, "pat", 12.5)
        self.store.set_position(rec_id, "mia", 90)
        again = store.Store(self.root)
        self.assertEqual((again.position(rec_id, "pat"), again.position(rec_id, "mia")), (12.5, 90.0))

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_a_folder_that_cannot_be_read_is_not_deleted(self):
        rec_id = self.new()["id"]
        folder = os.path.join(self.root, rec_id)
        self.addCleanup(os.chmod, folder, 0o700)
        os.chmod(folder, 0)
        self.assertRaises(OSError, self.store.get, rec_id)
        self.assertRaises(OSError, self.store.update, rec_id, state="done")

    def test_a_corrupt_recording_is_not_deleted(self):
        rec_id = self.new()["id"]
        with open(os.path.join(self.root, rec_id, "recording.json"), "w") as handle:
            handle.write("{")
        self.assertRaises(ValueError, self.store.get, rec_id)

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_all_lists_the_others_and_logs_an_unreadable_one_once(self):
        good, locked, corrupt = self.new(100.0), self.new(200.0), self.new(300.0)
        folder = os.path.join(self.root, locked["id"])
        self.addCleanup(os.chmod, folder, 0o700)
        os.chmod(folder, 0)
        with open(os.path.join(self.root, corrupt["id"], "recording.json"), "w") as handle:
            handle.write("{")
        with self.assertLogs("coax.recordings", "WARNING") as logs:
            self.assertEqual(self.store.all(), [good])
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn(self.root, " ".join(logs.output))
        with self.assertNoLogs("coax.recordings", "WARNING"):
            self.assertEqual(self.store.all(), [good])

    def test_an_interrupted_delete_can_be_repeated(self):
        rec_id = self.new()["id"]
        self.store.write(rec_id, "v0-2.m4s", b"x")

        def failing(real):
            def remove(path, *args, **kwargs):
                if os.path.basename(path) == "v0-2.m4s":
                    raise OSError("made up")
                real(path, *args, **kwargs)
            return remove

        with mock.patch("os.remove", failing(os.remove)), mock.patch("os.unlink", failing(os.unlink)):
            self.assertRaises(OSError, self.store.delete, rec_id)
        self.assertEqual(self.store.get(rec_id)["id"], rec_id)
        self.store.delete(rec_id)
        self.assertEqual(os.listdir(self.root), [])

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_an_unreadable_file_is_not_an_empty_one(self):
        rec_id = self.new()["id"]
        self.store.set_position(rec_id, "pat", 12.0)
        self.store.set_position(rec_id, "mia", 90.0)
        path = os.path.join(self.root, rec_id, "positions.json")
        os.chmod(path, 0)
        self.assertRaises(OSError, self.store.set_position, rec_id, "pat", 13.0)
        os.chmod(path, 0o600)
        self.assertEqual((self.store.position(rec_id, "pat"), self.store.position(rec_id, "mia")), (12.0, 90.0))

    def test_usable_needs_an_existing_folder(self):
        self.assertTrue(self.store.usable())
        self.assertFalse(store.Store("").usable())
        missing = store.Store(os.path.join(self.tmp, "missing"))
        self.assertFalse(missing.usable())
        self.assertRaises(OSError, missing.create, "pat", {"uid": "c1", "name": "x"}, "p1", "s1", 1, 2, "shared")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "missing")))


if __name__ == "__main__":
    unittest.main()

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import admarkers, cleanup


class MarkerExpiry(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.path = Path(self.root, "cache", "ad-markers.json")
        self.now = 1700000000

    def sweep(self, history):
        cleanup.run({}, self.root, tmp_dir=self.root, now=self.now, prune_markers=history.prune)

    def test_recordings_pruned_even_when_marker_cleanup_fails(self):
        markers = Mock(side_effect=ValueError("invalid marker"))
        recordings = Mock()
        with self.assertLogs(cleanup.log, level="ERROR"):
            cleanup.run({}, self.root, tmp_dir=self.root, now=self.now,
                        prune_markers=markers, prune_recordings=recordings)
        markers.assert_called_once_with(self.now)
        recordings.assert_called_once_with()

    def test_startup_removes_expired_rows_filtered_on_load(self):
        fresh = ["provider", "2", "sei", self.now]
        self.path.parent.mkdir()
        self.path.write_text(json.dumps([
            ["provider", "1", "player-dash-scte35", self.now - 31 * admarkers.DAY], fresh,
        ]))
        with patch.object(admarkers.time, "time", return_value=self.now):
            history = admarkers.History(self.root)
        self.sweep(history)
        self.assertEqual(json.loads(self.path.read_text()), [fresh])

    def test_relay_reuses_marker_kinds_until_tags_change(self):
        history = admarkers.History(self.root)
        first, second = ("p", "1"), ("p", "2")
        cue = "#EXTM3U\n#EXT-X-CUE-OUT:30\n"
        with patch.object(admarkers.adbreaks, "of_hls", wraps=admarkers.adbreaks.of_hls) as parse:
            history.manifest(first, cue)
            self.assertFalse(history.known(first))
            history.manifest(first, cue + "one.ts")
            history.manifest(second, cue + "two.ts")
            self.assertTrue(history.known(first))
            self.assertTrue(history.known(second))
            self.assertEqual(parse.call_count, 2)
            history.manifest(first, cue.replace("30", "60") + "three.ts")
            self.assertEqual(parse.call_count, 3)

    def test_batch_snapshot_does_not_block_or_lose_new_notes(self):
        history = admarkers.History(self.root)
        def observe_write(path, data):
            self.assertFalse(history.lock.locked())
            self.assertTrue(history.known(("provider", "1")))
            history.note(("provider", "2"), "sei")
            self.assertEqual(len(json.loads(data)), 1)

        with patch.object(admarkers, "atomic_write", side_effect=observe_write) as write:
            history.note(("provider", "1"), "sei")
            write.assert_not_called()
            stop = Mock()
            stop.wait.side_effect = [False, True]
            history.persist(stop)
            write.assert_called_once()
        history.flush()
        self.assertEqual(len(json.loads(self.path.read_text())), 2)

    def test_idle_cleanup_expires_last_marker_and_retries_failed_write(self):
        history = admarkers.History(self.root)
        with patch.object(admarkers.time, "time", return_value=self.now - 30 * admarkers.DAY):
            history.note(("provider", "1"), "sei")
        history.flush()
        with patch.object(admarkers, "atomic_write", side_effect=OSError), self.assertLogs(admarkers.log):
            self.sweep(history)
        self.assertTrue(json.loads(self.path.read_text()))
        self.sweep(history)
        self.assertEqual(json.loads(self.path.read_text()), [])
        self.assertEqual(history.rows, {})

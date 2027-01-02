"""Daily cleanup: removes stale engine state and orphaned caches, keeps everything in use."""

import os
import tempfile
import time
import unittest
from unittest import mock

from app import cleanup


def touch(path, age=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("x")
    t = time.time() - age
    os.utime(path, (t, t))


class CleanupTest(unittest.TestCase):
    def test_daily_history_cleanup_survives_a_failure(self):
        stop, prune = mock.Mock(), mock.Mock(side_effect=[RuntimeError("broken"), None])
        stop.is_set.side_effect = [False, False, True]
        with mock.patch.object(cleanup, "_STOP", stop), mock.patch.object(cleanup, "run", return_value=1), \
                mock.patch.object(cleanup.threading, "Thread") as worker, self.assertLogs(cleanup.log, "ERROR"):
            cleanup.start(mock.Mock(), "/data", prune_history=prune)
            worker.call_args.kwargs["target"]()
        self.assertEqual(prune.call_count, 2)

    def test_daily_recording_limits_use_the_configured_folder(self):
        from app.recordings.store import PLAYBACK_GRACE, Store
        with tempfile.TemporaryDirectory() as root:
            recordings = Store(root)
            channel = {"uid": "1", "name": "News"}
            old, active = [recordings.create("pat", channel, "p", "s", 0, 60, "shared")["id"] for _ in range(2)]
            recordings.update(old, state="done")
            cfg = {"recorder": {"root": root, "keep_days": 1}}
            def daily():
                recordings.prune(cfg["recorder"]["keep_days"], 0, 2 * cleanup.DAY)

            recordings.playing(old)
            self.assertEqual(cleanup.run(cfg, root, tmp_dir=root, now=2 * cleanup.DAY, prune_recordings=daily), 0)
            self.assertIsNotNone(recordings.get(old))
            recordings._playing[old] -= PLAYBACK_GRACE + 1
            self.assertEqual(cleanup.run(cfg, root, tmp_dir=root, now=2 * cleanup.DAY, prune_recordings=daily), 0)
            self.assertEqual([r["id"] for r in recordings.all()], [active])

    def test_prunes_stale_and_keeps_live(self):
        old = 2 * cleanup.DAY
        with tempfile.TemporaryDirectory() as d:
            tmp, data = os.path.join(d, "tmp"), os.path.join(d, "data")
            c = os.path.join(data, "cache")
            files = {
                # removed
                os.path.join(tmp, "hlsloop-abc.json"): (old, False),
                os.path.join(tmp, "tsloop-abc~1.json"): (old, False),
                os.path.join(c, "hlsloop-jobs-9.json"): (old, False),
                os.path.join(c, ".tmp-dl-1.xml"): (old, False),
                os.path.join(c, "catalog-gone.json"): (old, False),
                os.path.join(c, "xmltv-ids-gone.json"): (old, False),
                os.path.join(c, "xmltv-oldlineup.xml"): (old, False),
                os.path.join(c, "gracenote-index-USA10001.json"): (40 * cleanup.DAY, False),
                os.path.join(c, "history", "99.jsonl"): (old, False),
                # kept
                os.path.join(tmp, "hlsloop-live.json"): (5, True),
                os.path.join(tmp, "other.txt"): (old, True),
                os.path.join(c, "catalog-p1.json"): (old, True),
                os.path.join(c, "xmltv-ids-p1.json"): (old, True),
                os.path.join(c, "xmltv-ids-x1.json"): (old, True),
                os.path.join(c, "xmltv-main.xml"): (old, True),
                os.path.join(c, "gracenote-index-USA10001x.json"): (old, True),
                os.path.join(c, "history", "7.jsonl"): (old, True),
                os.path.join(c, "catalog-gone2.json"): (60, True),
                os.path.join(data, "config.json"): (old, True),
            }
            for path, (age, _) in files.items():
                touch(path, age)
            cfg = {"providers": [{"id": "p1"}], "xmltv_sources": [{"id": "x1"}],
                   "lineups": [{"id": "main"}], "channels": [{"id": 7}]}
            n = cleanup.run(cfg, data, tmp_dir=tmp)
            self.assertEqual(n, sum(1 for _, keep in files.values() if not keep))
            for path, (_, keep) in files.items():
                self.assertEqual(os.path.exists(path), keep, path)

    def test_livetv_prog_files_of_existing_lineups_are_kept(self):
        # livetv-prog-<lineup>.xml is a lineup's programmes file (prog_path), in its own livetv-
        # namespace: kept however old while the lineup exists, aged out a day after it goes.
        # xmltv-<lineup>.xml (the plain guide) follows the same rule for every id:
        # xmltv-prog-main.xml is the pre-rename programmes file of `main` and goes once
        # old, while xmltv-prog-foo.xml is prog-foo's own guide and stays while it lives.
        old = 2 * cleanup.DAY
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "data", "cache")
            names = {"livetv-prog-main.xml": True, "livetv-prog-gone.xml": False,
                     "xmltv-main.xml": True, "xmltv-gone.xml": False,
                     "xmltv-prog-main.xml": False, "xmltv-prog-gone.xml": False,
                     "xmltv-prog-foo.xml": True}
            for name in names:
                touch(os.path.join(c, name), old)
            cleanup.run({"lineups": [{"id": "main"}, {"id": "prog-foo"}]},
                        os.path.join(d, "data"), tmp_dir=os.path.join(d, "tmp"))
            for name, keep in names.items():
                self.assertEqual(os.path.exists(os.path.join(c, name)), keep, name)

    def test_young_files_are_kept_whatever_the_lineup(self):
        # Nothing is deleted inside a day: a just-deleted lineup's programmes file, its guide and
        # a legacy xmltv-prog- artifact all survive until they are a day old.
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "data", "cache")
            names = ("livetv-prog-gone.xml", "xmltv-gone.xml", "xmltv-prog-main.xml")
            for name in names:
                touch(os.path.join(c, name), 60)
            cleanup.run({"lineups": [{"id": "main"}]},
                        os.path.join(d, "data"), tmp_dir=os.path.join(d, "tmp"))
            for name in names:
                self.assertTrue(os.path.exists(os.path.join(c, name)), name)

    def test_lineup_numbers_in_use_are_kept_however_old(self):
        old = (cleanup.STALE_DAYS + 1) * cleanup.DAY
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "data", "cache")
            names = {"lineup-numbers-USA-CA04487-X.json": True, "lineup-numbers-USA-DITV-X.json": False}
            for name in names:
                touch(os.path.join(c, name), old)
            cleanup.run({"lineups": [{"id": "cable", "number_lineup": "USA-CA04487-X"}, {"id": "main"}]},
                        os.path.join(d, "data"), tmp_dir=os.path.join(d, "tmp"))
            for name, keep in names.items():
                self.assertEqual(os.path.exists(os.path.join(c, name)), keep, name)

    def test_guide_indexes(self):
        old = 2 * cleanup.DAY
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "data", "cache")
            names = {"guide-xmltv-gone.db": False, "guide-xmltv-p1.db": True, "guide-xmltv-x1.db": True,
                     "guide-dvr.db": True, "guide-events.db": True}
            for name in names:
                touch(os.path.join(c, name), old)
            cleanup.run({"providers": [{"id": "p1"}], "xmltv_sources": [{"id": "x1"}]},
                        os.path.join(d, "data"), tmp_dir=os.path.join(d, "tmp"))
            for name, keep in names.items():
                self.assertEqual(os.path.exists(os.path.join(c, name)), keep, name)

    def test_plex_guide_days_of_a_deleted_source(self):
        old = 2 * cleanup.DAY
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "data", "cache")
            names = {"plexguide-gone/abc.json.gz": False, "plexguide-gone-stations.json": False,
                     "plexguide-x1/abc.json.gz": True, "plexguide-x1-stations.json": True,
                     "plexguide-new/abc.json.gz": True}
            for name in names:
                touch(os.path.join(c, name), 60 if "new" in name else old)
            for folder in ("plexguide-gone", "plexguide-x1"):
                t = time.time() - old
                os.utime(os.path.join(c, folder), (t, t))
            cleanup.run({"xmltv_sources": [{"id": "x1"}]}, os.path.join(d, "data"), tmp_dir=os.path.join(d, "tmp"))
            for name, keep in names.items():
                self.assertEqual(os.path.exists(os.path.join(c, name)), keep, name)
            self.assertFalse(os.path.exists(os.path.join(c, "plexguide-gone")))

    def test_plex_guide_days_read_as_an_enrichment_stay_while_it_is_switched_on(self):
        old = 2 * cleanup.DAY
        for enabled in (True, False):
            with tempfile.TemporaryDirectory() as d:
                c = os.path.join(d, "data", "cache")
                touch(os.path.join(c, "plexguide-plex", "abc.json.gz"), old)
                t = time.time() - old
                os.utime(os.path.join(c, "plexguide-plex"), (t, t))
                cleanup.run({"plex_guide": {"enabled": enabled}}, os.path.join(d, "data"),
                            tmp_dir=os.path.join(d, "tmp"))
                self.assertEqual(os.path.exists(os.path.join(c, "plexguide-plex", "abc.json.gz")), enabled)

    def test_segment_stores_of_channels_not_played_for_a_day(self):
        with tempfile.TemporaryDirectory() as d:
            stores = os.path.join(d, "data", "hlsseg")
            for name, age in (("old-uuid", 2 * cleanup.DAY), ("old-uuid~1", 2 * cleanup.DAY), ("live-uuid", 60)):
                touch(os.path.join(stores, name, "104.ts"), age)
                t = time.time() - age
                os.utime(os.path.join(stores, name), (t, t))
            n = cleanup.run({}, os.path.join(d, "data"), tmp_dir=os.path.join(d, "tmp"))
            self.assertEqual((n, os.listdir(stores)), (2, ["live-uuid"]))

    def test_not_in_backups(self):
        from types import SimpleNamespace
        from app import snapshots
        with tempfile.TemporaryDirectory() as d:
            touch(os.path.join(d, "cache", "guide-xmltv-p1.db"))
            touch(os.path.join(d, "cache", "feedhealth.json"))
            listed = snapshots._extras(SimpleNamespace(data_dir=d))
            self.assertTrue(listed)
            self.assertFalse([a for a, _ in listed if a.endswith(".db")])

    def test_missing_folders_are_fine(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(cleanup.run({}, os.path.join(d, "nope"), tmp_dir=os.path.join(d, "nope2")), 0)

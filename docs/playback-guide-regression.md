# Playback, guide sync and web regression checks

Use these checks when changing stream clocks, guide output or browser navigation. Run the focused checks for each area first, then verify the complete release.

## Playback and ad timing

A buffered viewer can be on a different clock from the live engine. A retune can also replace the segment store while requests are still in flight. The shared timeline follows the viewer and the store that produced the segment. A finite HLS scan keeps all timestamp runs and separates jumps longer than the segment or ten seconds. Continuous MPEG-TS retains four previous runs to bound memory. An unchanged engine snapshot avoids another state file read. When the snapshot changes, the timeline survives if the segment store ID stays the same.

Run `python3 -m unittest tests.test_adbreaks tests.test_client_api tests.test_hub tests.test_hlsloop_store tests.test_hlscut`. Include failed transfers, repeated timestamps, reordered pictures, late requests, shared viewers and warm restarts. Run `tests.test_quality_ffmpeg` with the image's FFmpeg to check that decoded audio and video continue across a switch.

## DVR sync and XMLTV

A sync pass reads the current configuration under the DVR lock before each lineup. A shared XMLTV rebuild writes every lineup, so it must include changes already published by another Add or Sync. Edits also schedule a later pass. Pending guide refreshes stay on the list until they succeed.

The XMLTV export includes season and episode numbers from Gracenote. Guide grouping ignores the DVR’s numbering because providers can split seasons differently. Conflicting episode numbers from two provider listings still keep their entries separate.

A provider can also declare a station but supply no programmes. The final XMLTV fill checks the current DVR index for Gracenote airings of the same station. Existing programmes win. If an optional source fails, its missing declarations become eligible again when a later source refresh restores them.

Run `python3 -m unittest tests.test_dvr tests.test_live tests.test_guide_index tests.test_guide_xmltv tests.test_guide_dvr tests.test_guide_browse`. Compare each M3U, including its HLS split, with its HDHomeRun listing. Parse every programme reference. Check for empty declarations, duplicate numbers and guide refreshes still pending after Sync now.

## Web navigation, accessibility and Sports

Delayed responses could overwrite a newer view, drop keyboard focus or leave failed actions looking available. The pages now track the active request and preserve focus through retries and redraws. Catalog rows can recover a failed station logo from a matching entry on the same provider.

Use the pinned dependencies from `.github/browser-requirements.txt` with Playwright’s cached Chromium or set `COAX_TEST_CHROME` to an installed Chromium executable. Without an explicit browser path, rendered tests skip if Playwright or cached Chromium is missing. With `COAX_TEST_CHROME` set, a missing dependency or invalid path fails the run.

Run `python3 -m unittest tests.test_ui_pages tests.test_navigation_regression tests.test_mobile_navigation tests.test_dialog_controls tests.test_control_labels tests.test_sports_page` with Node and Playwright Chromium. In Settings, expand the disconnected DVR clients and use Tab to focus a row. Open its settings and check that focus stays on the same client through the redraw. In a browser, navigate away immediately after filtering, exercise the Guide by keyboard and retry a failed Sports request. Check the pending state, then the active element after recovery. Check light and dark modes at phone and desktop widths.

## Full regression

Run `python3 -m unittest discover tests -v` with the pinned dependencies on Python 3.11 and 3.13. Use the image for FFmpeg cases and a browser-enabled environment for the rendered accessibility test. Confirm the running image revision and compare changed assets with the checkout before repeating live tests.

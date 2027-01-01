# Playback, guide sync and web regression checks

Use these checks when changing stream clocks, guide output or browser navigation. Run the focused checks for each area first, then verify the complete release.

## Playback and ad timing

A buffered viewer can be on a different clock from the live engine. A retune can also replace the segment store while requests are still in flight. The shared timeline follows the viewer and the store that produced the segment. A finite HLS scan keeps all timestamp runs and separates jumps longer than the segment or ten seconds. Continuous MPEG-TS retains four previous runs to bound memory. An unchanged engine snapshot avoids another state file read. When the snapshot changes, the timeline survives if the segment store ID stays the same.

Run `python3 -m unittest tests.test_adbreaks tests.test_client_api tests.test_hub tests.test_hlsloop_store tests.test_hlscut`. Include failed transfers, repeated timestamps, reordered pictures, late requests, shared viewers and warm restarts. Run `tests.test_quality_ffmpeg` with the image's FFmpeg to check that decoded audio and video continue across a switch.

### Continuity at the tuner

Run the fast packet, clock and shared reader tests on the host. Run the HTTP checks with Jellyfin FFmpeg
8.1.3 and ffprobe in the coax image. The default image run covers a short pause and four compatible manual
switches. Each input runs with a backup starting at the fault and again with the full 30-second window. The extended run adds two successive outages per input, a recording and automatic
failover with software transcoding. Allow several minutes for real reserve depletion and recovery.
A skipped case leaves that check open. Run from the repository root as a non-root user.

```sh
python3 -m unittest tests.test_playback_continuity.Fast
image=ghcr.io/keithah/coax@sha256:52e6a2dc84cb47294d03cdf8233310f53fd984d2e50e14d1a5265e0aed966ff2
out=$(mktemp -d)
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/src:ro" -v "$out:/evidence" -w /src \
  -e COAX_TEST_OUTPUT=/evidence --entrypoint python3 "$image" -B -m unittest -v tests.test_playback_continuity
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/src:ro" -v "$out:/evidence" -w /src \
  -e COAX_TEST_OUTPUT=/evidence -e COAX_TEST_EXTENDED=1 --entrypoint python3 "$image" \
  -B -m unittest -v tests.test_playback_continuity
```

The local feeds share a 25 fps frame counter. A white bar identifies program video, the next bar
identifies the source and the remaining bars encode the counter. Audio pulses start on whole seconds.
Each 60 ms pulse is followed at 80 ms from its start by twelve 30 ms slots. A 15 ms tone
at the start of a slot marks a set bit. The first ten bits encode the source second, least
significant bit first, and the eleventh identifies feed B. The last slot always has a tone
so a cut to silence cannot masquerade as zero bits. Decode only complete words with continuous
audio timestamps and quiet second halves of all twelve slots. Otherwise a switch can join
a partial word to the next feed and falsely duplicate an earlier second. Each settled whole-second video frame
must have exactly one marker for its feed and frame counter divided by 25. This catches
a one-second shift in either direction even when a neighboring pulse lands on the frame.
The uninterrupted opening of each tune supplies its own control with the same codec and rate settings.
After settling, the pulse offset may differ from the control by one frame and one AAC access unit
(1,920 + 1,024 samples at 48 kHz). Check decoded presentation times separately from packet decode times.
At deliberate disconnect the encoder can have sent a reference picture ahead of intervening B frames.
In one TS capture the final decode time was 3,729,600 ticks and the last two displayed frames had
timestamps 3,733,200 and 3,740,400. Another capture ended at decode time 4,442,400 with reference
pictures at 4,449,600 and 4,456,800. Allow gaps only in the last one or two backup pairs, starting
at or beyond the final decode time. The whole affected span must fit within four 25 fps frame
periods and every counter increment must match the timestamp difference exactly.
On failure, look under `$out` for the capture directory. Inspect the original HTTP body in `viewer.ts`, `viewer.csv` (monotonic arrival time,
cumulative bytes, null packets and video starts), `manifest.jsonl` (stages, live segment number,
reserve, process and session event kinds), `decoder.log` and any completed runs in `offsets.jsonl`.
The fixture deletes successful captures. Each segment spans 50 frames and the segment number in
the manifest is the next publication. Automatic failover uses a backup starting at the fault boundary by default.
Setting `COAX_TEST_OVERLAP=1` gives the original switch and automatic failover tests the full
window and skips the two dedicated full-window tests to avoid duplicate runs.
Run `python3 -m unittest tests.test_screen tests.test_hlscut tests.test_drm_relay tests.test_recordings_recorder`
for screen eligibility, HLS delivery and protected paths.

#### Audio timing on automatic HLS failover

With 720p25 software transcoding, audio DTS previously moved from 2,951,520 to 2,950,080 ticks
at takeover, a 16 ms reversal. Run from the repository root as a non-root user.

```sh
out=$(mktemp -d)
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/src:ro" -v "$out:/evidence" -w /src \
  -e COAX_TEST_OUTPUT=/evidence -e COAX_TEST_EXTENDED=1 --entrypoint python3 \
  ghcr.io/keithah/coax@sha256:52e6a2dc84cb47294d03cdf8233310f53fd984d2e50e14d1a5265e0aed966ff2 \
  -m unittest -v tests.test_playback_continuity.Tuner.test_auto_hls
```

Check that this extended case runs without skipping. Each track’s unwrapped DTS must stay
nondecreasing through automatic takeover. The same HTTP response must carry decodable audio
and video on both sides. After recovery, pulse offset must stay within 2,944 samples of the control.
Check `recovery.failovers` in `manifest.jsonl` and the failover count in Status. It must rise from zero to one after
sustained backup output. The first 400 pictures can include buffered video, so the test allows
up to 30 more seconds for confirmation.

#### Manual switches between overlapping live windows

With both sources offering the full 30-second window, a manual switch previously replayed source time
from frame 676 to 50 with HLS and from 399 to 350 with TS. Exact frames depend on switch timing.
Run from the repository root as a non-root user.

```sh
out=$(mktemp -d)
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/src:ro" -v "$out:/evidence" -w /src \
  -e COAX_TEST_OUTPUT=/evidence --entrypoint python3 \
  ghcr.io/keithah/coax@sha256:52e6a2dc84cb47294d03cdf8233310f53fd984d2e50e14d1a5265e0aed966ff2 \
  -m unittest -v tests.test_playback_continuity.Tuner.test_switch_full_window_hls tests.test_playback_continuity.Tuner.test_switch_full_window_ts
```

Check that both cases run without skipping and decode both sources on one response per tune.
With the full window still available, the decoded frame counter must never go backwards or
lose runs outside the injected gap. The primary must never reappear after backup video begins.
Check the same 2,944-sample pulse tolerance and confirm final disconnect releases the slot.
Manual switches must leave the failover count at zero even after sustained backup output.

The feeds share a program clock so the counter can detect replay. Independent providers can
deliver the same program at different delays and use unrelated timestamps. These tests cannot
guarantee a frame-accurate handoff between such feeds.

### Failure screen benchmark

Before changing how coax renders failure messages, run this smoke check from the repository root
on Linux. It uses synthetic names and reasons alongside a healthy stream.

```sh
IMAGE_ID=$(docker image inspect ghcr.io/keithah/coax:latest --format '{{.Id}}')
docker run --rm -v "$PWD:/src:ro" -w /src --entrypoint python3 "$IMAGE_ID" \
  scripts/benchmark-screens.py --trials 1 --format h264-aac --failures 1 > smoke.json
```

**Smoke only.** One cold and warm pair on an x86_64 Core i5-11320H with Jellyfin FFmpeg 8.1.3
(image cb6821fb31c2) took 93.0 ms and 59.3 ms respectively to the first decodable message.
CPU time was 1.32 s and 1.30 s over the ten-second runs. Neither had a healthy stream gap over 100 ms.

Keep on-demand rendering pending comparative data. One pair cannot establish a p95 improvement.
For a comparison, run the current code and the proposed change on the same quiet host with the
same image ID. Replace all script arguments with `--trials 30` and save separate JSON files.
This covers one and three failures for H.264/AAC, H.264/AC-3 and HD HEVC/AAC.
Compare cold and warm results separately for median and p95 delay, CPU time, peak memory,
temporary storage and healthy stream gaps. Include any preparation costs.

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

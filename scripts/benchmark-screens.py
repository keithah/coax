"""Benchmark coax's on-demand failure messages on Linux. Write JSON to stdout.

Run in one pinned coax image on an otherwise quiet host. For example,
  docker run --rm -v "$PWD:/src:ro" -w /src --entrypoint python3 "$IMAGE_ID" \
    scripts/benchmark-screens.py --trials 30 > screens.json

Each trial starts a fresh Python worker (cold), then repeats in that worker
(warm). OS caches stay intact. Both starts launch new probes and encoders.
Each delay ends at arrival of the last packet of the first video frame,
verified by decoding that prefix offline. A simultaneous trial reports the
slowest message. Healthy gaps count video arrivals over 100 ms apart at 30 fps.
CPU includes the worker, probes, screens, healthy remux and teardown. RSS and
allocated screen file bytes are sampled every 20 ms. Fixture creation and
offline checks are excluded. Use fewer than 30 trials for smoke checks only.
"""

import argparse
import json
import math
import os
import platform
import resource
import select
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import screen

FORMATS = ("h264-aac", "h264-ac3", "hevc-aac")
SECONDS = 10


def fixture(path, name):
    video, audio = name.split("-")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30",
                    "-f", "lavfi", "-i", "sine=r=48000", "-t", "1", "-c:v", *screen.VIDEO[video],
                    "-threads", "2", "-bf", "0", "-g", "30", "-ac", "2", "-c:a", audio,
                    "-muxdelay", "0", "-f", "mpegts", str(path)], check=True, timeout=30)


def packets(fd, deadline):
    rest = b""
    while (left := deadline() - time.monotonic()) > 0:
        if not select.select([fd], [], [], left)[0]:
            break
        data = os.read(fd, 65536)
        now = time.monotonic()
        if not data:
            raise RuntimeError("unexpected end of transport stream")
        data = rest + data
        cut = len(data) - len(data) % 188
        rest = data[cut:]
        for i in range(0, cut, 188):
            packet = data[i:i + 188]
            # Both FFmpeg commands map video first, on PID 256.
            video = packet[1] & 31 == 1 and packet[2] == 0 and packet[3] & 16
            yield now, packet, video


def message(head, number, start):
    fmt = screen.format_of(head)
    probed = time.monotonic()
    text = f"Local {number}\nThe source stopped sending video.\nLooking for a backup source..."
    shown = screen.Screen("This stream stopped", text, 100.1, fmt)
    try:
        prefix = bytearray()
        last = complete = None
        for now, packet, video in packets(shown.fd, lambda: start + SECONDS):
            if complete:
                continue
            if video:
                if last and packet[1] & 64:
                    complete = last
                    continue
                last = now
            prefix.extend(packet)
        if not complete:
            raise RuntimeError("no complete screen frame")
        return fmt, prefix, (complete - start) * 1000, (probed - start) * 1000
    finally:
        shown.stop()
        shown.proc.stdout.close()


def verify(fmt, prefix, name):
    video, audio = name.split("-")
    if fmt != dict(screen.DEFAULT, size="1280x720", rate="30/1", codec=video, audio=[(audio, 48000, 2)]):
        raise RuntimeError(f"unexpected probe for {name}: {fmt}")
    frame = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-xerror", "-f", "mpegts", "-i", "-", "-frames:v", "1",
         "-vf", "scale=320:180", "-pix_fmt", "gray", "-f", "rawvideo", "-"], input=prefix, timeout=5)
    if len(frame) != 320 * 180 or any(max(frame[a * 320:b * 320]) < 100 for a, b in [(45, 63), (68, 100)]):
        raise RuntimeError("missing title or explanation in first picture")


def cpu():
    return sum(os.times()[:4])


def usage(root):
    pids = {str(os.getpid())}
    for children in Path("/proc/self/task").glob("*/children"):
        try:
            pids.update(children.read_text().split())
        except FileNotFoundError:
            pass
    rss = storage = 0
    for pid in pids:
        try:
            rss += int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * resource.getpagesize()
        except (FileNotFoundError, ProcessLookupError):
            pass
    for path in root.glob("coax-screen-*/*"):
        try:
            storage += path.stat().st_blocks * 512
        except FileNotFoundError:
            pass
    return rss, storage


def measure(root, path, name, count):
    head = path.read_bytes()[:3 << 19]
    peak = storage = 0
    with ThreadPoolExecutor(count + 1) as pool, subprocess.Popen(
            ["ffmpeg", "-v", "error", "-re", "-stream_loop", "-1", "-i", str(path), "-c", "copy",
             "-muxdelay", "0", "-flush_packets", "1", "-f", "mpegts", "-"], stdout=subprocess.PIPE) as healthy:
        try:
            fd = healthy.stdout.fileno()
            end = time.monotonic() + 5
            stream = packets(fd, lambda: end)
            arrivals = (now for now, packet, video in stream if video and packet[1] & 64)
            # Keep reading the same iterator so partial TS packets survive warmup.
            for _ in range(30):
                previous = next(arrivals, None)
                if previous is None:
                    raise RuntimeError("healthy stream did not start")
            ticks = Path(f"/proc/{healthy.pid}/stat").read_text().split()
            startup_cpu = sum(map(int, ticks[13:15])) / os.sysconf("SC_CLK_TCK")
            before = cpu() + startup_cpu
            start = time.monotonic()
            end = start + SECONDS
            jobs = [pool.submit(message, head, n, start) for n in range(count)]
            readings = pool.submit(list, arrivals)
            while time.monotonic() < end:
                rss, used = usage(root)
                peak, storage = max(peak, rss), max(storage, used)
                time.sleep(.02)
            gaps = []
            for now in readings.result():
                gaps.append(now - previous)
                previous = now
            gaps.append(max(0, start + SECONDS - previous))
        finally:
            healthy.kill()
    work = cpu() - before
    results = [job.result() for job in jobs]
    for fmt, prefix, _, _ in results:
        verify(fmt, prefix, name)
    if list(root.iterdir()):
        raise RuntimeError("screen files left behind")
    return dict(delay_ms=max(r[2] for r in results), probe_ms=max(r[3] for r in results),
                cpu_seconds=work, peak_rss_bytes=peak, peak_temp_bytes=storage,
                healthy_gaps=sum(g > .1 for g in gaps), healthy_max_gap_ms=1000 * max(gaps))


def pair(path, name, count):
    with tempfile.TemporaryDirectory() as folder:
        tempfile.tempdir = folder
        return {state: measure(Path(folder), path, name, count) for state in ("cold", "warm")}


def summary(rows):
    result = {}
    for key in rows[0]:
        values = sorted(row[key] for row in rows)
        result[key] = dict(median=statistics.median(values), p95=values[math.ceil(.95 * len(rows)) - 1],
                           maximum=values[-1])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trials", type=int, default=30, help="cold/warm pairs per case (default 30)")
    parser.add_argument("--format", choices=FORMATS)
    parser.add_argument("--failures", type=int, choices=(1, 3))
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    build = subprocess.check_output(["ffmpeg", "-version"], text=True)
    if "8.1.3-Jellyfin" not in build.splitlines()[0]:
        parser.error("run inside the Jellyfin FFmpeg 8.1.3 coax image")
    cpu_name = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                     if line.startswith(("model name", "Hardware"))), platform.processor())
    cases = []
    with tempfile.TemporaryDirectory() as folder, ProcessPoolExecutor(1, max_tasks_per_child=1) as pool:
        for name in ([args.format] if args.format else FORMATS):
            path = Path(folder) / (name + ".ts")
            fixture(path, name)
            for count in ([args.failures] if args.failures else (1, 3)):
                trials = []
                for i in range(args.trials):
                    print(name, count, i + 1, file=sys.stderr, flush=True)
                    trials.append(pool.submit(pair, path, name, count).result())
                stats = {s: summary([t[s] for t in trials]) for s in ("cold", "warm")}
                cases.append(dict(format=name, failures=count, summary=stats, trials=trials))
    print(json.dumps(dict(cpu=cpu_name, architecture=platform.machine(), cores=os.cpu_count(),
                          ffmpeg=build, seconds=SECONDS, smoke=args.trials < 30, cases=cases), indent=2))


if __name__ == "__main__":
    main()

"""Plex's universal transcoder, for the apps that cannot play a provider file as it is.

Plex Web in a browser (MKV, DTS, TrueHD, E-AC-3, HEVC, Dolby Vision) and some desktop apps ask the server to
convert. coax answers their decision with a conversion (decision_for) and then serves
/video/:/transcode/universal/start.m3u8 (HLS) or start.mpd (DASH) itself: one ffmpeg per session writes segments
into <data>/cache/plex-transcode/<session>/, and the app reads them under .../session/<session>/...

- Direct stream first: the video is copied when the app takes its codec (H.264 always, HEVC when the app says so)
  and fits the asked resolution and bitrate; the audio is copied when it is AAC (or AC-3 the app takes), else it
  becomes AAC stereo. Only a picture that cannot be copied is converted to H.264, on the GPU when coax has one (the
  live engines' detection: VAAPI on /dev/dri/renderD128, then NVENC, else libx264 veryfast on the CPU). HDR and
  Dolby Vision are tone mapped to SDR when converted; when a tone mapping (or the GPU) fails at the start, the next
  try goes without it, and a CPU conversion is the last try, so a title never fails for a filter.
- ffmpeg reads coax's own /vod/ address of the part, so the play takes ONE counted provider line through vodproxy
  like any other; it names the Plex app's address (vodproxy.VIEWER_HEADER, honored from 127.0.0.1 only), so a
  viewer's own takeover of their line keeps working.
- Never more than one ffmpeg per session: a new start for the session (a seek is a new start at `offset`) kills the
  old one and waits for it to be gone before the new one opens. Stop ends it; ping keeps it; a session nobody asked
  anything of for IDLE seconds is killed.
"""

import collections
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time

log = logging.getLogger("coax.plex")

WHOLE_IDLE = 45.0           # the same for a whole-title session: its player buffers ahead and asks every 30 s or so, like
                            # any player that reads ahead (vodproxy.LINGER_READING), and the line must not blink meanwhile
IDLE = 20.0                 # a session nobody asked a segment (or a ping) of this long is killed: its line goes
READY_WAIT = 30.0           # a playlist or segment request waits this long for ffmpeg to write it
FALLBACK_WINDOW = 15.0      # an ffmpeg that fails this soon, before its first output, is retried the next way
SEGMENT = 4                 # seconds per segment
READ_RATE = "2"             # a conversion reads at this many times real time once it is ahead: no faster than a player
READ_BURST = "30"           # needs, so it does not run the GPU flat out or read the whole title; these seconds at full speed
SHORT_END = 30.0            # an HLS run that ended cleanly this far short of the title's end lost its read: it goes on
DRY_RESTARTS = 3            # ...but not after this many runs in a row that added nothing (the length was wrong)
HW_CACHE = "/tmp/hlsloop-hw.txt"   # the live engines' GPU detection, shared
RENDER_NODE = "/dev/dri/renderD128"
BROWSERS = ("chrome", "firefox", "safari", "edge", "opera", "microsoft edge", "chromium", "vivaldi", "brave", "arc")
# Plex's own desktop players (mpv inside) play any file; only Plex in a web browser is limited.
NATIVE_DESKTOP = ("htpc", "for mac", "for windows", "for linux", "plexamp")
BROWSER_PLAY = {"containers": {"mp4", "m4v", "mov", "webm"}, "video": {"h264", "vp8", "vp9", "av1"},
                "audio": {"aac", "mp3", "opus", "vorbis", "flac"}}
HDR_TRC = ("smpte2084", "arib-std-b67")
QUALITY_BITRATES = (64, 96, 208, 320, 720, 1500, 2000, 3000, 4000, 8000, 10000, 12000, 20000)
_SAFE = re.compile(r"[^A-Za-z0-9_-]")   # no dots: a session id is a folder name under root, never ".."


# ---------------------------------------------------------------- what the app can take

def _words(text):
    return {w.strip().lower() for w in re.split(r"[,\s]+", text or "") if w.strip()}


def profile_codecs(extra, kind):
    """Codecs an app's X-Plex-Client-Profile-Extra names for `kind` ("videoCodec" or "audioCodec") in its
    transcode targets and direct play profiles (append-transcode-target-codec, add-transcode-target, ...)."""
    found = set()
    for match in re.finditer(r"%s=([A-Za-z0-9_,.-]+)" % kind, extra or ""):
        found |= _words(match.group(1))
    return found


def is_browser(fields):
    """Plex in a web browser (any browser: Chrome, Safari, Firefox, Vivaldi, ...). The product says "Plex Web", the
    platform names the browser, or the request comes with a browser's User-Agent (the apps send their own)."""
    product = (fields.get("X-Plex-Product") or "").lower()
    platform = (fields.get("X-Plex-Platform") or "").lower()
    agent = fields.get("User-Agent") or ""
    if any(word in product for word in NATIVE_DESKTOP):
        return False
    if "web" in product or platform in BROWSERS or any(b in platform for b in BROWSERS):
        return True
    return agent.startswith("Mozilla/") and "Electron" not in agent and "PlexMediaServer" not in agent


def client_fields(query, headers):
    """The X-Plex-* fields an app sends, from the query or the headers (apps use either)."""
    out = {}
    for name in ("X-Plex-Product", "X-Plex-Platform", "X-Plex-Client-Profile-Extra", "X-Plex-Device-Name",
                 "X-Plex-Client-Identifier", "User-Agent"):
        value = query.get(name) or (headers.get(name) if headers is not None else None)
        if value:
            out[name] = value
    return out


MODERN_VIDEO = {"h264", "avc1", "hevc", "h265"}
# What Settings' "convert old formats" leaves alone, and says so on the page and in the README: everything else is converted.
LEFT_ALONE_VIDEO = MODERN_VIDEO | {"av1", "vp9", "vvc", "h266"}
# (MPG too: the name says little. Channels DVR records H.264 in .mpg files. Its video decides, as it does in the others.)
LEFT_ALONE_CONTAINERS = {"mkv", "matroska", "webm", "mp4", "m4v", "mov", "ts", "m2ts", "mts", "mpegts", "mpg", "mpeg"}


def old_format(media):
    """A title Settings' "convert old formats" converts: video or a container not on the lists above. What the file really
    holds is known only once it has been read: until then, its container alone."""
    container = (media.get("container") or "").lower().split(",")[0].strip()
    codec = (media.get("videoCodec") or "").lower()
    return bool(container and container not in LEFT_ALONE_CONTAINERS) or bool(codec and codec not in LEFT_ALONE_VIDEO)


def can_direct_play(query, fields, media):
    """False when the request says the app cannot play the file as it is: directPlay=0, or a browser that does not
    take the container or a codec."""
    if str(query.get("directPlay", "1")) == "0":
        return False
    if not is_browser(fields):
        return True
    extra = fields.get("X-Plex-Client-Profile-Extra") or ""
    containers = BROWSER_PLAY["containers"]
    video = BROWSER_PLAY["video"] | {c for c in profile_codecs(extra, "videoCodec") if c == "hevc" and
                                     "add-direct-play-profile" in extra}
    audio = BROWSER_PLAY["audio"]
    container = (media.get("container") or "").lower()
    if container and container not in containers:
        return False
    if (media.get("videoCodec") or "").lower() not in video | {""}:
        return False
    if (media.get("audioCodec") or "").lower() not in audio | {""}:
        return False
    return True


def _height_of(resolution):
    if not isinstance(resolution, str):
        return None
    match = re.match(r"^\s*(\d+)\s*x\s*(\d+)\s*$", resolution or "")
    if not match or len(match.group(2)) > 10:
        return None
    return int(match.group(2))


def _stream_kind(s):
    """A stream's kind: streamType (int-coerced, so "1" counts) else type/codec_type."""
    if not isinstance(s, dict):
        return ""
    st = _int(s.get("streamType"))
    if st == 1:
        return "video"
    if st == 2:
        return "audio"
    if st == 3:
        return "subtitle"
    t = str(s.get("type") or s.get("codec_type") or "").lower()
    return t if t in ("video", "audio", "subtitle", "subtitles") else ""


def _video_stream(streams):
    return next((s for s in streams or [] if _stream_kind(s) == "video"), None)


def _effective_indices(videos, audios):
    """Rendered indices (library._streams parity): explicit valid indices kept, missing/
    invalid/colliding ones synthesized (video: position; audio: len(video)+position,
    bumped past anything already used) - never negative, never colliding."""
    used, out_v = set(), []
    for n, v in enumerate(videos):
        idx = _int(v.get("index"))
        if idx is None or not (0 <= idx < 10 ** 9) or idx in used:
            idx = n
            while idx in used:
                idx += 1
        used.add(idx)
        out_v.append(idx)
    out_a = []
    for n, a in enumerate(audios):
        idx = _int(a.get("index"))
        if idx is None or not (0 <= idx < 10 ** 9) or idx in used:
            idx = len(videos) + n
            while idx in used:
                idx += 1
        used.add(idx)
        out_a.append(idx)
    return out_v, out_a


def _pick_audio(audio, wanted=None, index=None, video_count=0, videos=()):
    """The audio track from an already-classified audio list. An explicit wanted ID
    (identity) wins over the index; index matching uses effective (synthesized)
    indices, preferring selected/default among duplicates."""
    if wanted:
        for stream in audio:
            if str(stream.get("id")) == str(wanted):
                return stream
    if index is not None:
        want = _int(index)
        if want is not None:
            _v, effs = _effective_indices(list(videos), list(audio))
            matches = [s for s, e in zip(audio, effs) if e == want]
            if matches:
                return next((s for s in matches if s.get("selected")), None) \
                    or next((s for s in matches if s.get("default")), None) or matches[0]
    return next((s for s in audio if s.get("selected")), None) \
        or next((s for s in audio if s.get("default")), None) \
        or (audio[0] if audio else None)


def _audio_stream(streams, wanted=None, index=None, video_count=0):
    return _pick_audio([s for s in streams or [] if _stream_kind(s) == "audio"], wanted, index, video_count)


def plan(facts, query, fields):
    """What to do with a part: {"video": "copy"|"transcode", "audio": "copy"|"aac"|None, "height", "bitrate"
    (kbps), "tonemap", "video_index", "audio_index", "source_video", "source_audio", "hdr"}."""
    facts = facts or {}
    streams = facts.get("streams") or []

    # Separated lists first (library._streams order), then typed streams; identification
    # by streamType (int-coerced) or type/codec_type - the shapes the cleaner preserves.
    _vids = [s for s in (facts.get("video") or []) if isinstance(s, dict)] + \
        [s for s in streams if _stream_kind(s) == "video"]
    _auds = [s for s in (facts.get("audio") or []) if isinstance(s, dict)] + \
        [s for s in streams if _stream_kind(s) == "audio"]
    video = _vids[0] if _vids else {}
    audio = _pick_audio(_auds, query.get("audioStreamID"), query.get("audioIndex"),
                        videos=_vids) if _auds else None
    extra = fields.get("X-Plex-Client-Profile-Extra") or ""
    takes_video = {"h264"} | ({"hevc"} if "hevc" in profile_codecs(extra, "videoCodec") else set())
    takes_audio = {"aac"} | ({"ac3"} if "ac3" in profile_codecs(extra, "audioCodec") else set())
    def _s(v):
        return v if isinstance(v, str) else ""
    codec = (_s(video.get("codec")) or _s(video.get("videoCodec")) or _s(facts.get("videoCodec"))).lower()
    source_height = _int(video.get("height")) or _int(facts.get("height"))
    asked_height = _height_of(query.get("videoResolution"))
    max_rate = _int(query.get("maxVideoBitrate"))
    if max_rate is None and query.get("videoQuality") not in (None, "", "100"):
        quality = _int(query.get("videoQuality"))
        if quality is not None and 0 <= quality < len(QUALITY_BITRATES):
            max_rate = QUALITY_BITRATES[quality]
    source_rate = _int(facts.get("bitrate"))
    hdr = bool(video.get("DOVIPresent")) or _s(video.get("colorTrc") or video.get("color_trc")) in HDR_TRC
    ten_bit = "10" in _s(video.get("pixelFormat") or video.get("pixel_format")) \
        or ((_int(video.get("bitDepth")) or _int(video.get("bit_depth"))) or 8) > 8
    copy_video = (str(query.get("directStream", "1")) != "0" and codec in takes_video
                  and not (codec == "h264" and ten_bit)
                  and not (asked_height and source_height and asked_height < source_height)
                  and not (max_rate and source_rate and max_rate < source_rate))
    height = source_height or 1080
    if asked_height:
        height = min(height, asked_height)
    height = max(int(height) // 2 * 2, 144)
    bitrate = max_rate or {2160: 20000, 1080: 8000, 720: 4000, 576: 2000, 480: 1500}.get(
        next((h for h in (2160, 1080, 720, 576, 480) if height >= h), 480), 1500)
    audio_codec = _s((audio or {}).get("codec") or (audio or {}).get("audioCodec"))
    if audio is None:
        # Facts known and no audio: none. Nothing known (the file could not be read yet, with its line busy): the
        # decision has already told the app AAC, and a title must not play silent: its first track, if it has one.
        audio_mode = "aac" if not (streams or _vids or _auds) else None
    elif str(query.get("directStreamAudio", "1")) != "0" and audio_codec in takes_audio:
        audio_mode = "copy"
    else:
        audio_mode = "aac"
    width = _int(video.get("width")) or _int(facts.get("width")) or 0
    # Re-encoding 4K, HDR or Dolby Vision video is the heavy kind of conversion (Settings decides if coax may).
    heavy = not copy_video and (hdr or (source_height or 0) >= 1600 or width >= 3000)
    # Effective indices (the library's synthesized ones), not raw fields: downstream
    # maps/decisions must name the rendered track even when the facts carry no index.
    # Positions ride along so _conversion can dedupe to exactly the picked streams.
    _apos = next((n for n, s in enumerate(_auds) if s is audio), None)
    _vidxs, _aidxs = _effective_indices(_vids, _auds)
    _aidx = _aidxs[_apos] if audio is not None and _apos is not None else None
    return {"video": "copy" if copy_video else "transcode", "audio": audio_mode, "height": height, "heavy": heavy,
            "bitrate": int(bitrate), "tonemap": hdr and not copy_video, "hdr": hdr,
            "video_index": _vidxs[0] if _vids else None, "audio_index": _aidx,
            "video_pos": 0 if _vids else None, "audio_pos": _apos,
            "audio_id": (audio or {}).get("id"), "source_video": codec, "source_audio": audio_codec,
            "fps": _fps(video.get("frameRate") or video.get("frame_rate") or video.get("fps")
                        or video.get("r_frame_rate"))}


def session_id(text):
    """A session id as it is used in addresses and folder names."""
    return _SAFE.sub("_", text or "")[:80]


def _int(value, default=None):
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _fps(value):
    if isinstance(value, bool):
        return 24.0
    try:
        if isinstance(value, str) and "/" in value:   # ffprobe's "30000/1001"
            _num, _, _den = value.partition("/")
            got = float(_num) / float(_den) if float(_den) else 24.0
        else:
            got = float(value)
    except (TypeError, ValueError, OverflowError):
        return 24.0
    return got if 0 < got < 1000 else 24.0


# ---------------------------------------------------------------- the GPU and the ffmpeg command

def detect_hw(ff):
    """"vaapi", "nvenc" or "cpu": the live engines' answer when they have one (cached an hour), else the same test."""
    try:
        if time.time() - os.path.getmtime(HW_CACHE) < 3600:
            with open(HW_CACHE) as handle:
                value = handle.read().strip()
            if value in ("vaapi", "nvenc", "cpu"):
                return value
    except OSError:
        pass
    test = ["-f", "lavfi", "-i", "color=s=320x240:d=0.3", "-frames:v", "5", "-f", "null", "-"]
    value = "cpu"
    try:
        if os.path.exists(RENDER_NODE) and subprocess.run(
                [ff, "-hide_banner", "-loglevel", "error", "-vaapi_device", RENDER_NODE] + test[:4]
                + ["-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi"] + test[4:],
                capture_output=True, timeout=15).returncode == 0:
            value = "vaapi"
        elif subprocess.run([ff, "-hide_banner", "-loglevel", "error"] + test[:4] + ["-c:v", "h264_nvenc"] + test[4:],
                            capture_output=True, timeout=15).returncode == 0:
            value = "nvenc"
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open(HW_CACHE, "w") as handle:
            handle.write(value)
    except OSError:
        pass
    return value


def attempts(the_plan, hw):
    """The ways to try, best first: [(way, tonemap)]. A copy needs no encoder at all. The GPU first: decoding on it
    and encoding on it, then decoding on the CPU and still encoding on it (a GPU cannot decode every old format: an
    Intel GPU has no MPEG-4 ASP at all), then the CPU for all of it."""
    if the_plan["video"] == "copy":
        return [("copy", False)]
    out = []
    for way in ([hw] if hw in ("vaapi", "nvenc") else []) + ["cpu"]:
        if the_plan["tonemap"]:
            out.append((way, True))
        out.append((way, False))
    if hw in ("vaapi", "nvenc"):
        upload = (hw + "_upload", False)
        # H.264 and HEVC are what GPUs decode. Anything else starts straight at the upload, without a failed try first.
        at = 0 if (the_plan.get("source_video") or "").lower() not in MODERN_VIDEO else next(n for n, entry in enumerate(out) if entry[0] == "cpu")
        out.insert(at, upload)
    return out


def video_args(the_plan, way, tonemap):
    """(input options, output options) for the picture."""
    if way == "copy":
        return [], ["-c:v", "copy"]
    height, rate = the_plan["height"], the_plan["bitrate"]
    gop = str(max(int(round(SEGMENT * float(the_plan.get("fps") or 24))), 1))
    rc = ["-b:v", "%dk" % rate, "-maxrate", "%dk" % rate, "-bufsize", "%dk" % (2 * rate), "-g", gop,
          "-force_key_frames", "expr:gte(t,n_forced*%d)" % SEGMENT]
    if way == "vaapi":
        chain = ("tonemap_vaapi=format=nv12:t=bt709:m=bt709:p=bt709," if tonemap else "") + \
            "scale_vaapi=w=-2:h=%d:format=nv12" % height
        return (["-hwaccel", "vaapi", "-hwaccel_device", RENDER_NODE, "-hwaccel_output_format", "vaapi"],
                ["-vf", chain, "-c:v", "h264_vaapi", "-bf", "0"] + rc)
    if way == "vaapi_upload":
        return (["-init_hw_device", "vaapi=va:%s" % RENDER_NODE, "-filter_hw_device", "va"],
                ["-vf", "format=nv12,hwupload,scale_vaapi=w=-2:h=%d:format=nv12" % height, "-c:v", "h264_vaapi", "-bf", "0"]
                + rc)
    if way == "nvenc_upload":
        return (["-init_hw_device", "cuda=cu", "-filter_hw_device", "cu"],
                ["-vf", "format=nv12,hwupload_cuda,scale_cuda=w=-2:h=%d:format=nv12" % height, "-c:v", "h264_nvenc",
                 "-preset", "p4", "-bf", "0"] + rc)
    if way == "nvenc":
        chain = "scale_cuda=w=-2:h=%d" % height + \
            (",tonemap_cuda=tonemap=bt2390:t=bt709:m=bt709:p=bt709:format=nv12" if tonemap else ":format=nv12")
        return (["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"],
                ["-vf", chain, "-c:v", "h264_nvenc", "-preset", "p4", "-bf", "0"] + rc)
    chain = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
             "zscale=t=bt709:m=bt709:r=tv," if tonemap else "") + "scale=-2:%d,format=yuv420p" % height
    return [], ["-vf", chain, "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high"] + rc


def build_command(ff, url, viewer, outdir, the_plan, protocol, offset, way, tonemap, start_number=0, run_at=0.0):
    """The ffmpeg command for one try. HLS writes index.m3u8 and NNNNN.ts (from start_number); DASH writes
    manifest.mpd, init-<n>.m4s and chunk-<n>-NNNNN.m4s. run_at: an HLS run going on after an earlier one (a pause, a
    dropped read) carries on the earlier run's timestamps from this many seconds, or a player's clock goes back to about
    zero at that point."""
    pre, vout = video_args(the_plan, way, tonemap)
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + pre
    if the_plan["audio"] == "aac":
        cmd += ["-drc_scale:a", "0"]   # Dolby at its own levels, as the live engines decode it
    cmd += ["-headers", "X-Coax-Viewer: %s\r\n" % viewer, "-reconnect", "1", "-reconnect_on_network_error", "1",
            "-reconnect_delay_max", "5"]
    cmd += ["-readrate", READ_RATE, "-readrate_initial_burst", READ_BURST]
    if offset and offset > 0:
        cmd += ["-ss", "%.3f" % offset]
    cmd += ["-i", url]
    if protocol == "dash" and offset and offset > 0:
        cmd += ["-output_ts_offset", "%.3f" % offset]   # segments carry their real time in the title
    elif protocol != "dash" and run_at > 0:
        cmd += ["-output_ts_offset", "%.3f" % run_at]
    vmap = "0:%d" % the_plan["video_index"] if the_plan.get("video_index") is not None else "0:v:0"
    cmd += ["-map", vmap]
    if the_plan["audio"] is not None:
        amap = "0:%d" % the_plan["audio_index"] if the_plan.get("audio_index") is not None else "0:a:0?"
        cmd += ["-map", amap]
    cmd += ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"] + vout
    if the_plan["audio"] == "copy":
        cmd += ["-c:a", "copy"]
    elif the_plan["audio"] == "aac":
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000"]
    if protocol == "dash":
        sets = "id=0,streams=v" + (" id=1,streams=a" if the_plan["audio"] is not None else "")
        # frag_discont: every piece carries its real place in the title (its tfdt), not a time counted from the
        # run's start. A player keeps the init segment of the first run, so after a jump the pieces themselves must
        # say where they belong. The edit list (the B-frame delay) is the same in every run.
        cmd += ["-f", "dash", "-format_options", "movflags=+frag_discont", "-seg_duration", str(SEGMENT), "-use_template", "1",
                "-use_timeline", "0",
                "-window_size", "0", "-adaptation_sets", sets,
                "-init_seg_name", "init-$RepresentationID$.m4s",
                "-media_seg_name", "chunk-$RepresentationID$-$Number%05d$.m4s",
                os.path.join(outdir, "manifest.mpd")]
    else:
        cmd += ["-f", "hls", "-hls_time", str(SEGMENT), "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_flags", "temp_file+independent_segments", "-start_number", str(start_number),
                "-hls_segment_filename", os.path.join(outdir, "%05d.ts"), os.path.join(outdir, "index.m3u8")]
    return cmd


def describe(the_plan, way):
    """The log's words for a conversion: "copy video, AAC audio", "GPU H.264 720p", "CPU H.264 1080p"."""
    if the_plan["video"] == "copy":
        video = "copy video"
    else:
        video = "%s H.264 %dp" % ("CPU" if way == "cpu" else "GPU", the_plan["height"])
        if the_plan["tonemap"]:
            video += " SDR"
    audio = {"copy": "copy audio", "aac": "AAC audio", None: "no audio"}[the_plan["audio"]]
    return "%s, %s" % (video, audio)


# ---------------------------------------------------------------- sessions

def hls_entries(text):
    """[(seconds, name)] of the segments an HLS playlist lists."""
    out, seconds = [], None
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            seconds = float(_num_of(line[8:].split(",")[0]))
        elif line and not line.startswith("#") and seconds is not None:
            out.append((seconds, line))
            seconds = None
    return out


def _num_of(text):
    try:
        return float(text)
    except ValueError:
        return 0.0


def _number(name):
    match = re.match(r"^(\d+)\.ts$", name)
    return int(match.group(1)) if match else -1


def _read(path):
    try:
        with open(path) as handle:
            return handle.read()
    except OSError:
        return ""


class Session:
    def __init__(self, sid, outdir, protocol, title, client, viewer, kind, plan_, duration, client_id=None):
        self.id = sid
        self.root = outdir         # the session's folder; each run (a start, a jump) writes in its own subfolder
        self.run = 0
        self.dir = os.path.join(outdir, "r0")
        self.moving = threading.Lock()
        self.protocol = protocol
        self.title = title
        self.client = client
        self.viewer = viewer
        self.client_id = client_id or viewer   # the Plex app (its client identifier), else its address
        self.kind = kind          # "movie" or "episode", for the grant check of a segment request
        self.plan = plan_
        self.duration = duration   # ms, or None
        self.offset = 0.0
        self.base = 1              # DASH: the global number of the current run's first segment
        self.url = None
        self.ways = None
        self.proc = None
        self.way = None
        self.started = time.time()
        self.last = time.monotonic()
        self.ended = False
        self.args = None           # how it was started (Transcoder.start's arguments), for a revive
        self.paused = False        # the player paused: no ffmpeg, no line; the pieces made are still served
        # HLS: a run stopped before the end of the title (a pause, an error) leaves its listed segments here; the
        # next run goes on from hls_time with segment number hls_next, in the same folder and the same playlist.
        self.made = []             # [(seconds, name)] of the earlier runs
        self.hls_time = 0.0
        self.hls_next = 0
        self.dry_restarts = 0       # runs started in a row, after a short end, that made no segment
        self.whole = False          # the app is given the whole title up front and seeks in it (see whole_playlist)
        self.cond = threading.Condition()

    def mine(self, viewer, client):
        """This session belongs to the Plex app `client` at address `viewer`. An app that sent no identifier (client
        is its address) matches every session there, and so does a session started without one."""
        return self.viewer == viewer and (client in (None, viewer) or self.client_id in (client, viewer))

    def touch(self):
        self.last = time.monotonic()

    def done(self):
        """The current run's ffmpeg has ended. Between runs (a jump: the old one killed, the new one about to
        start) there is no ffmpeg, and that is not the end."""
        return self.ended or (self.proc is not None and self.proc.poll() is not None)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _kill(proc, wait=5.0):
    """Stop an ffmpeg and wait until it is gone (its /vod/ connection with it)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


class Transcoder:
    """Every conversion session. ffmpeg, hw and popen are for tests."""

    def __init__(self, root, ffmpeg=None, hw=None, popen=subprocess.Popen, idle=IDLE, clock=time.monotonic):
        self.root = root
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"
        self._hw = hw
        self.popen = popen
        self.idle = idle
        self.clock = clock
        self._lock = threading.Lock()
        self._sessions = {}
        self._idle_ended = collections.OrderedDict()   # sid -> (how it was started, where HLS was), for revive()
        self._starting = {}                            # sid -> [lock, users]: one start per session at a time
        self._janitor = None
        self._stopping = threading.Event()
        # What a crash or a restart left behind: no conversion survives coax, so its files go.
        shutil.rmtree(root, ignore_errors=True)

    def hw(self):
        if self._hw is None:
            self._hw = detect_hw(self.ffmpeg)
        return self._hw

    def count(self):
        with self._lock:
            return sum(1 for s in self._sessions.values() if not s.ended)

    def get(self, sid):
        with self._lock:
            session = self._sessions.get(sid)
        return session if session is not None and not session.ended else None

    def _ensure_janitor(self):
        if self._janitor is None:
            self._janitor = threading.Thread(target=self._sweep, name="plex-transcode", daemon=True)
            self._janitor.start()

    def _sweep(self):
        while not self._stopping.wait(1.0):
            self.sweep()

    def sweep(self):
        now = self.clock()
        with self._lock:
            idle = [s for s in self._sessions.values()
                    if not s.ended and now - s.last > (max(self.idle, WHOLE_IDLE) if s.whole else self.idle)]
        for session in idle:
            log.info("Plex: %s stopped watching %s (idle)", session.client, session.title)
            if self.stop(session.id, quiet=True, sync=True) and session.args:
                with self._lock:   # the player may only have had a full buffer: revive() brings it back
                    self._idle_ended[session.id] = (session.args, (session.hls_time, session.hls_next,
                                                                   list(session.made)))
                    while len(self._idle_ended) > 20:
                        self._idle_ended.popitem(last=False)

    def pause_viewer(self, viewer, client=None):
        """The app paused: its conversions stop, so they hold no provider line. The pieces already made stay and
        are served; DASH starts again at the first piece asked for that is not made, HLS when the app plays on
        (resume_viewer) or asks for a segment that is not made. Returns how many paused."""
        with self._lock:
            mine = [s for s in self._sessions.values() if s.mine(viewer, client) and not s.ended and not s.paused]
        paused = 0
        for s in mine:
            with s.moving:
                with s.cond:
                    proc = s.proc
                    if s.paused or proc is None or proc.poll() is not None:
                        continue   # nothing running, so no line held
                    s.proc = None
                    s.paused = True
                    s.cond.notify_all()
                _kill(proc)
                if s.protocol == "dash":
                    # ffmpeg ends on SIGTERM by saving the piece it was writing, short: it goes, so playing on
                    # makes it again whole instead of skipping the rest of it
                    for rep in ("0", "1"):
                        made = self._made(s, rep)
                        if made:
                            _remove(os.path.join(s.dir, "chunk-%s-%05d.m4s" % (rep, made)))
                else:
                    self._hls_keep(s)
            paused += 1
            log.info("Plex: %s paused %s; its line is free until it plays on", s.client, s.title)
        return paused

    def resume_viewer(self, viewer, client=None):
        """The app plays on (its timeline): its paused HLS conversions start again after the last segment made.
        (An HLS player only asks for the segments its playlist lists, so it cannot ask for the next one itself.)"""
        with self._lock:
            mine = [s for s in self._sessions.values() if s.mine(viewer, client) and not s.ended and s.paused
                    and s.protocol != "dash"]
        for s in mine:
            with s.moving:
                if s.paused:
                    self._hls_restart(s)

    def touch_viewer(self, viewer, client=None):
        """The app says it is still playing (its timeline): its conversions are not idle, even while its buffer is
        full and it asks for nothing."""
        with self._lock:
            for s in self._sessions.values():
                if s.mine(viewer, client) and not s.ended:
                    s.touch()

    def revive(self, sid, viewer, number=None, allowed=None):
        """A request for a conversion ended for being idle, from the app that had it: start it again where it was
        (DASH: at piece `number`, HLS: after the last segment made). allowed(args) may refuse it (Settings, the
        token's grant). None if there is nothing to revive."""
        with self._lock:
            entry = self._idle_ended.get(sid)
            if entry is None or entry[0]["viewer"] != viewer or sid in self._sessions:
                return self.get(sid) if entry is not None else None
            args, resume = entry
            if allowed is not None and not allowed(args):
                return None
            del self._idle_ended[sid]
        log.debug("Plex: %s is back on %s", args["client"], args["title"])
        if args["protocol"] == "dash":
            if number:
                args = dict(args, offset=(number - 1) * SEGMENT)
            resume = None
        return self.start(sid, resume=resume, **args)

    def start(self, sid, url, viewer, the_plan, protocol, offset, title, client, kind, duration=None,
              client_id=None, resume=None, whole=False):
        """Start (or restart, for a seek) a session's ffmpeg. The old one is gone before the new one opens. One start
        per session id at a time: a second one waits, then finds this one's session."""
        sid = session_id(sid) or "session"
        with self._lock:
            gate = self._starting.setdefault(sid, [threading.Lock(), 0])
            gate[1] += 1
        try:
            with gate[0]:
                return self._start(sid, url, viewer, the_plan, protocol, offset, title, client, kind, duration, whole,
                                   client_id, resume)
        finally:
            with self._lock:
                gate[1] -= 1
                if not gate[1]:
                    self._starting.pop(sid, None)

    def _start(self, sid, url, viewer, the_plan, protocol, offset, title, client, kind, duration, whole, client_id,
               resume):
        safe = sid
        old = None
        with self._lock:
            self._ensure_janitor()
            same = self._sessions.get(sid)
            if same is not None and not same.ended and same.protocol == protocol and same.plan == the_plan \
                    and abs(same.offset - float(offset or 0)) < 1.0:
                # The player asking for the manifest again (a stream still being made is re-read every few
                # seconds): the conversion goes on as it is. Only a seek or another quality starts it again.
                same.touch()
                return same
            old = self._sessions.pop(sid, None)
            # The same app starting this title again under a new session (a quality change, a retry) ends its other
            # conversions first: they hold the provider line the new one needs.
            stale = [s for k, s in self._sessions.items() if s.mine(viewer, client_id) and s.title == title]
            for s in stale:
                self._sessions.pop(s.id, None)
        for s in stale:
            self._end(s)
        if old is not None:
            self._end(old)
        outdir = os.path.join(self.root, safe)
        if os.path.dirname(os.path.realpath(outdir)) != os.path.realpath(self.root):
            raise ValueError("bad session id")
        shutil.rmtree(outdir, ignore_errors=True)
        os.makedirs(outdir, exist_ok=True)
        session = Session(sid, outdir, protocol, title, client, viewer, kind, the_plan, duration, client_id)
        os.makedirs(session.dir, exist_ok=True)
        session.offset = float(offset or 0)
        session.base = int(session.offset // SEGMENT) + 1
        session.hls_time = session.offset
        if resume:   # an HLS revive: on after the segments the player already has
            session.hls_time, session.hls_next, session.made = resume
        session.url = url
        session.whole = bool(whole and protocol != "dash" and duration and the_plan["video"] == "transcode")
        if session.whole:   # (a revive's place is the next segment asked for)
            session.hls_time, session.hls_next, session.made = 0.0, 0, []
        session.args = dict(url=url, viewer=viewer, the_plan=the_plan, protocol=protocol, offset=offset,
                            title=title, client=client, kind=kind, duration=duration, client_id=client_id, whole=whole)
        with self._lock:
            self._idle_ended.pop(sid, None)
            self._sessions[sid] = session
        ways = attempts(the_plan, self.hw())
        session.ways = ways
        if protocol == "dash":
            offset = (session.base - 1) * SEGMENT   # runs start on a segment boundary
        else:
            offset = session.hls_time
        self._launch(session, url, offset, ways)
        if old is None:
            log.info("Plex: converting %s for %s (%s)", title, client, describe(the_plan, session.way))
        return session

    def _launch(self, session, url, offset, ways):
        way, tonemap = ways[0]
        cmd = build_command(self.ffmpeg, url, session.viewer, session.dir, session.plan, session.protocol, offset,
                            way, tonemap, session.hls_next, run_at=max(float(offset or 0) - session.offset, 0.0))
        with session.cond:
            if session.ended:
                return
            session.way = way
            session.proc = self.popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, start_new_session=True)
            proc = session.proc
        threading.Thread(target=self._watch, args=(session, proc, url, offset, ways), name="plex-ffmpeg",
                         daemon=True).start()

    def _watch(self, session, proc, url, offset, ways):
        started = time.monotonic()
        try:
            _out, err = proc.communicate()
        except (OSError, ValueError):
            err = b""
        with session.cond:
            session.cond.notify_all()
        if proc.returncode in (0, None):
            return
        lines = (err or b"").decode("utf-8", "replace").strip().splitlines()
        reason = lines[-1] if lines else "exit %s" % proc.returncode
        with session.moving:   # a jump, a pause or a restart replaces the run first: then this one is done with
            if session.ended or session.paused or session.proc is not proc:
                return
            if len(ways) > 1 and time.monotonic() - started < FALLBACK_WINDOW and not self._wrote(session):
                log.warning("Plex: converting %s did not start (%s); trying %s", session.title, reason,
                            describe(session.plan, ways[1][0]) + ("" if ways[1][1] else " without tone mapping"
                                                                  if session.plan["tonemap"] else ""))
                session.ways = ways[1:]   # (a seek restarts on the way that works)
                return self._launch(session, url, offset, ways[1:])
        log.warning("Plex: converting %s failed: %s", session.title, reason)

    @staticmethod
    def _wrote(session):
        """The current run has written a segment (HLS runs share a folder: only from its own first number)."""
        try:
            return any(name.endswith(".m4s") or name.endswith(".ts") and _number(name) >= session.hls_next
                       for name in os.listdir(session.dir))
        except OSError:
            return False

    @staticmethod
    def _failed(session):
        """The current run died mid-title: it ended with an error after it wrote something, or after an earlier run
        did (its read was refused: a tune has the line for now), or, since a read refused looks to ffmpeg like the end
        of the file, it ended cleanly well short of the title's end. The app's next request starts it again."""
        proc = session.proc
        if session.paused or proc is None:
            return False
        code = proc.poll()
        if code is None:
            return False
        if code != 0:
            return bool(session.made) or Transcoder._wrote(session)
        return Transcoder._ended_short(session)

    @staticmethod
    def _ended_short(session):
        if session.protocol == "dash" or not session.duration or session.dry_restarts >= DRY_RESTARTS:
            return False
        path = os.path.join(session.dir, "index.m3u8")
        run = sum(seconds for seconds, _name in hls_entries(_read(path)))
        return session.hls_time + run < session.duration / 1000.0 - SHORT_END

    def _hls_keep(self, session):
        """The segments the stopped HLS run listed join session.made, and the next run goes on after them. Its
        playlist goes: ffmpeg ended it, and a player must not read the end of the title there."""
        path = os.path.join(session.dir, "index.m3u8")
        first = bool(session.made)   # (seconds, name, a new run starts there: a discontinuity)
        for seconds, name in hls_entries(_read(path)):
            if _number(name) >= session.hls_next and os.path.isfile(os.path.join(session.dir, name)):
                session.made.append((seconds, name, first))
                first = False
                session.hls_time += seconds
                session.hls_next = _number(name) + 1
        _remove(path)

    def _whole_move(self, session, number):
        """The run of a whole-title session goes to segment `number` (the caller holds session.moving)."""
        with session.cond:
            if session.ended:
                return
            proc, session.proc = session.proc, None
        _kill(proc)
        session.paused = False
        session.hls_next, session.hls_time = number, number * float(SEGMENT)
        self._launch(session, session.url, session.hls_time, session.ways)

    def _whole_segment(self, session, name):
        """A whole-title segment: made already, or coming soon from the run. Anything else, a seek: the run moves."""
        number = _number(name)
        path = os.path.join(session.dir, name)
        with session.moving:
            if not os.path.isfile(path):
                proc = session.proc
                running = proc is not None and proc.poll() is None and not session.paused
                made = session.hls_next
                try:
                    made = max([_number(n) for n in os.listdir(session.dir) if n.endswith(".ts")
                                and _number(n) >= session.hls_next] + [session.hls_next])
                except OSError:
                    pass
                if not running or number < session.hls_next or number > made + self.AHEAD:
                    self._whole_move(session, number)
        return self.wait_for(session, name, lambda p: os.path.getsize(p) > 0)

    def _hls_restart(self, session):
        """Start the HLS conversion again after its last segment made (the caller holds session.moving)."""
        if session.whole:   # (the next segment asked for moves it there)
            session.paused = False
            return
        with session.cond:
            if session.ended:
                return
            proc, session.proc = session.proc, None
        _kill(proc)
        before = session.hls_next
        if proc is not None:
            self._hls_keep(session)
        session.dry_restarts = 0 if session.hls_next != before else session.dry_restarts + 1
        session.paused = False
        log.debug("Plex: %s plays %s on from %d:%02d", session.client, session.title, session.hls_time // 60,
                 session.hls_time % 60)
        self._launch(session, session.url, session.hls_time, session.ways)

    def _end(self, session):
        with session.cond:
            session.ended = True
            proc = session.proc
            session.cond.notify_all()
        _kill(proc)
        if session.protocol != "dash" and proc is not None:
            self._hls_keep(session)   # where a revive goes on
        # Only remove the folder when no newer session has taken this id since (RevEngine review): the async
        # end can outlive a restart of the same session id, and rmtree would delete the new session's output.
        with self._lock:
            current = self._sessions.get(session.id)
            starting = session.id in self._starting     # made again, not yet in _sessions: the new session's folder
        if current is session or (current is None and not starting):
            shutil.rmtree(session.root, ignore_errors=True)

    def _end_async(self, sessions, quiet=False):
        """End popped sessions off the caller's thread (Dec 2026 review): _end waits on ffmpeg (SIGTERM, then
        SIGKILL), up to ~10 s a session, and the timeline handler that asked for the stop must answer at once or
        the app retries and stacks more stop work. The sessions are already out of _sessions, so each still ends
        exactly once. Returns the thread: stop paths join it briefly (below) so the common fast death is done
        before answering, keeping the next play's line free (RevEngine review)."""
        def go():
            for s in sessions:
                self._end(s)
                if not quiet:
                    log.info("Plex: %s stopped watching %s", s.client, s.title)
        if sessions:
            thread = threading.Thread(target=go, name="plex-end", daemon=True)
            thread.start()
            return thread
        return None

    def stop(self, sid, quiet=False, sync=False):
        with self._lock:
            session = self._sessions.pop(sid, None)
        if session is None:
            return False
        if sync:
            # The idle sweeper ends inline: it records the revive state (where HLS was) right after stop()
            # returns, and that state is only complete once _hls_keep has run inside _end.
            self._end(session)
        else:
            thread = self._end_async([session], quiet=quiet)
            if thread is not None:
                thread.join(2.0)   # the common case dies on SIGTERM at once: answer only once it is gone
        return True

    def stop_viewer(self, viewer, client=None):
        """The app stopped playing (its timeline said so): its conversions end now, freeing the provider line.
        Returns how many."""
        with self._lock:
            gone = [s for s in self._sessions.values() if s.mine(viewer, client)]
            for s in gone:
                self._sessions.pop(s.id, None)
            for sid in [k for k, (a, _r) in self._idle_ended.items()
                        if a["viewer"] == viewer and (client in (None, viewer)
                                                      or (a.get("client_id") or viewer) in (client, viewer))]:
                del self._idle_ended[sid]
        thread = self._end_async(gone)
        if thread is not None:
            thread.join(2.0)   # as stop(): fast deaths are done before answering; wedged ones finish async
        return len(gone)

    def encoder_of(self, viewer, fragment):
        """For the Status page: VAAPI, NVENC, CPU or copy, for this viewer's running conversion of a title."""
        with self._lock:
            sessions = [s for s in self._sessions.values() if s.viewer == viewer and fragment in (s.url or "")]
        way = (sessions[0].way or "") if sessions else ""
        return {"vaapi": "VAAPI", "vaapi_upload": "VAAPI", "nvenc": "NVENC", "nvenc_upload": "NVENC", "cpu": "CPU",
                "copy": "copy"}.get(way, "")

    def stop_titles(self, viewer, client, fragments):
        """The app stopped these titles (their /vod/ addresses), by its timeline: their conversions end now. Another
        title it has gone on to is left alone."""
        with self._lock:
            gone = [s for s in self._sessions.values()
                    if s.mine(viewer, client) and any(f in (s.url or "") for f in fragments)]
            for s in gone:
                self._sessions.pop(s.id, None)
            for sid in [k for k, (a, _r) in self._idle_ended.items()
                        if a["viewer"] == viewer and (client in (None, viewer)
                                                      or (a.get("client_id") or viewer) in (client, viewer))
                        and any(f in (a.get("url") or "") for f in fragments)]:
                del self._idle_ended[sid]
        thread = self._end_async(gone)
        if thread is not None:
            thread.join(2.0)   # as stop(): fast deaths are done before answering; wedged ones finish async
        return len(gone)

    def stop_reading(self, fragment, viewer):
        """End this viewer's conversions whose input address contains `fragment` (a title's /vod/ path): a play stopped
        by hand must not be reopened by its ffmpeg. Another viewer's conversion of the title goes on. Returns how many."""
        with self._lock:
            gone = [s for s in self._sessions.values() if s.viewer == viewer and fragment in (s.url or "")]
            for s in gone:
                self._sessions.pop(s.id, None)
                self._idle_ended.pop(s.id, None)

        def end_stopped():
            for s in gone:
                self._end(s)
                log.info("Plex: %s's conversion of %s stopped from the Status page", s.client, s.title)
        if gone:   # off the Status handler's thread: _end waits on ffmpeg (see _end_async)
            threading.Thread(target=end_stopped, name="plex-end", daemon=True).start()
        return len(gone)

    def stop_all(self):
        self._stopping.set()
        with self._lock:
            sessions, self._sessions = list(self._sessions.values()), {}
        for session in sessions:
            self._end(session)

    # -- seeking (DASH)
    AHEAD = 8   # segments past what the run has made that a request may wait for; further on, the run moves there

    def _made(self, session, rep):
        """The highest local segment number the current run has written for a stream (0: none yet)."""
        best = 0
        try:
            for name in os.listdir(session.dir):
                match = re.match(r"^chunk-%s-(\d+)\.m4s$" % re.escape(str(rep)), name)
                if match:
                    best = max(best, int(match.group(1)))
        except OSError:
            pass
        return best

    def dash_segment(self, session, rep, number):
        """The file of global segment `number` of stream `rep`: from the current run, or from a new run started
        there when the player jumped (before the run, or well past what it has made). None if it never comes."""
        with session.moving:   # one jump at a time; the other stream's request then sees the new run
            local = number - session.base + 1
            if session.paused:
                # Paused: a piece already made is served as it is; the first one missing starts it again there.
                if local < 1 or not os.path.isfile(os.path.join(session.dir, "chunk-%s-%05d.m4s" % (rep, local))):
                    self._move(session, number)
            elif local < 1 or local > self._made(session, rep) + self.AHEAD:
                self._move(session, number)
            elif self._failed(session) and not os.path.isfile(
                    os.path.join(session.dir, "chunk-%s-%05d.m4s" % (rep, local))):
                self._move(session, number)   # the run died mid-title: a new one makes the rest
            local = number - session.base + 1
            folder = session.dir
        name = "chunk-%s-%05d.m4s" % (rep, local)
        return self.wait_for(session, name, self.segment_ready(session, name, folder), folder=folder)

    def _move(self, session, number):
        """Start the session's conversion again at global segment `number` (a jump in the player), in a new folder:
        a piece of the old run can never be served for the new place. The old run's folder goes."""
        with session.cond:
            if session.ended:
                return
            old_dir = session.dir
            session.paused = False
            session.run += 1
            session.base = number
            session.dir = os.path.join(session.root, "r%d" % session.run)
            proc, session.proc = session.proc, None
        os.makedirs(session.dir, exist_ok=True)
        _kill(proc)   # its provider line is the one the new run reads with
        shutil.rmtree(old_dir, ignore_errors=True)
        log.debug("Plex: %s jumped to %d:%02d in %s", session.client, (number - 1) * SEGMENT // 60,
                 (number - 1) * SEGMENT % 60, session.title)
        self._launch(session, session.url, (number - 1) * SEGMENT, session.ways)

    # -- HLS
    def hls_index(self, session):
        """The session's playlist (bytes): the earlier runs' segments, then the current run's. A run that died
        mid-title is started again after its last segment first. None if it never comes."""
        if session.whole:
            return whole_playlist(session)
        with session.moving:
            if self._failed(session):
                self._hls_restart(session)
            folder = session.dir
        if session.made and (session.paused or not os.path.isfile(os.path.join(folder, "index.m3u8"))):
            return hls_playlist(session, "")   # paused or just started again: what is made so far
        path = self.wait_for(session, "index.m3u8", lambda p: "#EXTINF" in _read(p), folder=folder)
        if path is None:
            return hls_playlist(session, "") if session.made else None
        return hls_playlist(session, _read(path))

    def hls_segment(self, session, name):
        """The file of an HLS segment. Asked while paused (or after the run died) and not made: the conversion
        starts again after the last segment made. None if it never comes."""
        if session.whole:
            return self._whole_segment(session, name)
        with session.moving:
            if not os.path.isfile(os.path.join(session.dir, name)) and (session.paused or self._failed(session)):
                self._hls_restart(session)
        return self.wait_for(session, name, self.segment_ready(session, name))

    # -- files
    def wait_for(self, session, name, ready, timeout=READY_WAIT, folder=None):
        """The path of a session file once ready(path) holds, or None after `timeout` (or once ffmpeg is gone and
        the file never came)."""
        path = os.path.join(folder or session.dir, name)
        deadline = time.monotonic() + timeout
        gone_since = None
        while not session.ended:
            if os.path.isfile(path) and ready(path):
                return path
            now = time.monotonic()
            if session.done():
                gone_since = gone_since or now
                if now - gone_since > 1.0:   # a fallback try had its moment to take over: it never comes
                    return None
            else:
                gone_since = None
            if now > deadline:
                return None
            with session.cond:
                session.cond.wait(0.1)
        return None

    def segment_ready(self, session, name, folder=None):
        """A segment is whole once the playlist lists it (HLS), once a later one of its stream exists (DASH), or
        once ffmpeg is done."""
        def ready(path):
            if session.done() or session.paused:   # paused: no ffmpeg is writing; a file there is whole
                return True
            if session.protocol != "dash":
                if any(name == made[1] for made in session.made):
                    return True
                try:
                    with open(os.path.join(folder or session.dir, "index.m3u8")) as handle:
                        return name in handle.read().split()
                except OSError:
                    return False
            if name.startswith("init-"):
                return os.path.isfile(os.path.join(folder or session.dir, "manifest.mpd"))
            match = re.match(r"^chunk-(\d+)-(\d+)\.m4s$", name)
            if not match:
                return False
            later = "chunk-%s-%05d.m4s" % (match.group(1), int(match.group(2)) + 1)
            return os.path.isfile(os.path.join(folder or session.dir, later))
        return ready


def master_playlist(session):
    """start.m3u8: one variant, pointing at ffmpeg's playlist under the session's address."""
    the_plan = session.plan
    bandwidth = the_plan["bitrate"] * 1000 + (192000 if the_plan["audio"] else 0)
    codecs = "avc1.640028" if the_plan["video"] == "transcode" or the_plan["source_video"] == "h264" else "hvc1"
    if the_plan["audio"]:
        codecs += ",mp4a.40.2" if the_plan["audio"] == "aac" or the_plan["source_audio"] == "aac" else ",ac-3"
    return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=%d,CODECS=\"%s\"\nsession/%s/base/index.m3u8\n"
            % (bandwidth, codecs, session.id)).encode("utf-8")


def whole_playlist(session):
    """For an app that plays the address it is given without asking for a decision, so has no way to ask for a new start
    when it seeks: the whole title up front, as a finished video (no LIVE badge, and a player can seek anywhere). coax
    makes each segment when it is asked for. Every segment starts on a forced keyframe, SEGMENT seconds apart."""
    seconds = session.duration / 1000.0
    count = max(int(-(-seconds // SEGMENT)), 1)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:%d" % SEGMENT, "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for number in range(count):
        length = min(float(SEGMENT), seconds - number * SEGMENT)
        lines += ["#EXTINF:%.6f," % length, "%05d.ts" % number]
    lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")


def hls_playlist(session, text):
    """The playlist the app reads (bytes): ffmpeg's own while one run made it all, else every run's segments in one
    list, a discontinuity where a run starts again (its timestamps start over)."""
    if not session.made:
        return text.encode("utf-8")
    current = [(s, n, i == 0) for i, (s, n) in enumerate(e for e in hls_entries(text)
                                                         if _number(e[1]) >= session.hls_next)]
    entries = session.made + current
    lines = ["#EXTM3U", "#EXT-X-VERSION:3",
             "#EXT-X-TARGETDURATION:%d" % max(int(-(-max(e[0] for e in entries) // 1)), SEGMENT),
             "#EXT-X-MEDIA-SEQUENCE:%d" % max(_number(entries[0][1]), 0), "#EXT-X-PLAYLIST-TYPE:EVENT",
             "#EXT-X-INDEPENDENT-SEGMENTS"]
    for seconds, name, new_run in entries:
        if new_run:
            lines.append("#EXT-X-DISCONTINUITY")
        lines += ["#EXTINF:%.6f," % seconds, name]
    if (current or session.dry_restarts >= DRY_RESTARTS) and "#EXT-X-ENDLIST" in text:
        lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")


def static_manifest(session):
    """The DASH manifest Plex Web plays from: the whole title (so it can seek anywhere), fixed segments numbered
    from 1 for the start of the title, addressed under the session. coax makes any segment asked for."""
    the_plan = session.plan
    seconds = max((session.duration or 0) / 1000.0, SEGMENT)
    rate = the_plan["bitrate"] * 1000
    width = int(round(the_plan["height"] * 16 / 9 / 2)) * 2
    prefix = "session/%s/base/" % session.id
    template = ('<SegmentTemplate timescale="1000" duration="%d" startNumber="1" '
                'initialization="%sinit-$RepresentationID$.m4s" media="%schunk-$RepresentationID$-$Number%%05d$.m4s"/>'
                % (SEGMENT * 1000, prefix, prefix))
    parts = ['<?xml version="1.0" encoding="utf-8"?>',
             '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" profiles="urn:mpeg:dash:profile:isoff-live:2011" '
             'type="static" mediaPresentationDuration="PT%.3fS" minBufferTime="PT%dS">' % (seconds, SEGMENT * 2),
             '<Period id="0" start="PT0S">',
             '<AdaptationSet id="0" contentType="video" mimeType="video/mp4" segmentAlignment="true" startWithSAP="1">',
             '<Representation id="0" codecs="avc1.640028" bandwidth="%d" width="%d" height="%d">%s</Representation>'
             % (rate, width, the_plan["height"], template),
             '</AdaptationSet>']
    if the_plan["audio"] is not None:
        parts += ['<AdaptationSet id="1" contentType="audio" mimeType="audio/mp4" segmentAlignment="true" '
                  'startWithSAP="1">',
                  '<Representation id="1" codecs="mp4a.40.2" bandwidth="192000" audioSamplingRate="48000">%s'
                  '</Representation>' % template,
                  '</AdaptationSet>']
    parts += ['</Period>', '</MPD>']
    return "\n".join(parts).encode("utf-8")


def dash_manifest(session, text):
    """ffmpeg's manifest with every segment address under the session's (start.mpd's neighbors)."""
    prefix = "session/%s/base/" % session.id
    return re.sub(r'\b(initialization|media)="(?!session/)', lambda m: '%s="%s' % (m.group(1), prefix), text)

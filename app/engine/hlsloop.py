# ======================================================================
# coax stream engine (HLS input), adapted from the proven Dispatcharr
# "hlsloop" stream profile. Stream, timing, refill, failover, A/V,
# transcode and viewer-buffer logic are unchanged.
#
# Usage: hlsloop.py URL USER_AGENT CHANNEL_ID   (started by coax's hub)
#
# SETTINGS are read once at start from coax's config.json
# (/data/config.json, or the path in COAX_CONFIG for tests). A missing or
# unreadable file falls back to safe defaults: no Channels DVR address
# (shared viewers and recording extension switch off and the coax log
# says why), transcode off, and port 7780.
#   channels_dvr.url  Channels DVR server as http://IP:PORT (needed for
#                     shared viewers and recordings)
#   transcode         see the TRANSCODE help below
#   server.port       coax's port; backup streams and the channel uuid come
#                     from its internal API on 127.0.0.1
#
# TRANSCODE: re-encode every stream to one format, or pass it through.
#
#   "off"       pass through untouched (default, no extra CPU/GPU)
#   "1080p60"   1080p, 59.94 fps, 6 Mbps
#   "1080p30"   1080p, 29.97 fps, 4.5 Mbps
#   "720p60"    720p, 59.94 fps, 4.5 Mbps
#   "720p30"    720p, 29.97 fps, 3 Mbps
#   50 Hz countries (Europe, UK, Australia and others): use
#   "1080p50", "1080p25", "720p50" or "720p25" instead.
#
# Which frame rate? Pick the highest one your channels use.
#   60: sports, news and most US broadcast channels. Smooth motion.
#       A 30 fps channel simply shows each frame twice, so nothing is lost.
#   30: fine if your channels are mostly movies and entertainment, and
#       easier on weak hardware, but 60 fps sports will look choppier.
#   50 or 25: the same choice for 50 Hz countries. Do not use 60 or 30
#       there, it makes motion judder.
# Which size? 1080p if you have a GPU. 720p for weak hardware or when
#   encoding on the CPU. The bitrates match what IPTV providers send
#   (about 3 to 6 Mbps), so quality holds without bloating the stream.
#
# Why transcode? Every channel leaves coax in the same format, so
# a backup with a different frame rate never upsets the player, and the
# video plays at its real speed, except while the reserve refills: if a
# provider problem keeps the reserve below half for 75 seconds, video and
# audio play 3% slower together (pitch unchanged) until it is back to
# three quarters. Costs a few seconds more delay
# and some GPU time. Give the coax container a GPU
# (/dev/dri for Intel or AMD, the NVIDIA runtime for NVIDIA); the README
# shows how. Without one it falls back to the CPU.
# ======================================================================
from datetime import datetime
import os, sys, time, json, signal, re, select, shutil, hashlib, threading, collections, subprocess as sp, urllib.parse as up

def load_settings(path=None):
    """Return (channels_dvr_url, transcode, port, always_dolby, audio_language) from coax's config.json.

    Never raises: a missing, unreadable or malformed file (or any bad value)
    falls back to "", "off", 7780, False and "".
    """
    path = path or os.environ.get("COAX_CONFIG") or "/data/config.json"
    try:
        with open(path) as f:
            c = json.load(f)
    except Exception:
        c = {}
    if not isinstance(c, dict):
        c = {}
    dvr = c.get("channels_dvr")
    dvr = dvr.get("url") if isinstance(dvr, dict) and dvr.get("enabled", True) is not False else ""
    tc = c.get("transcode")
    env_tc = (os.environ.get("COAX_TRANSCODE") or "").strip().lower()
    if env_tc in ("off", "1080p60", "1080p30", "720p60", "720p30", "1080p50", "1080p25", "720p50", "720p25"):
        tc = env_tc   # the hub's per-provider "transcode on input" (coax spawns this engine for that provider)
    srv = c.get("server")
    port = srv.get("port") if isinstance(srv, dict) else None
    port = os.environ["COAX_PORT"] if re.fullmatch("[0-9]+", os.environ.get("COAX_PORT", "")) else port  # the port coax really listens on
    try:
        port = int(port)
        if not 0 < port < 65536:
            raise ValueError
    except Exception:
        port = 7780
    return (dvr if isinstance(dvr, str) else ""), (tc if isinstance(tc, str) else "off"), port, c.get("transcode_dolby") is True, \
        (c.get("audio_language") if isinstance(c.get("audio_language"), str) else "")
CHANNELS_DVR, TRANSCODE, COAX_PORT, DOLBY51, ALANG = load_settings()
TCP = {"1080p60": (1080, 59.94, "6M"), "1080p30": (1080, 29.97, "4.5M"), "720p60": (720, 59.94, "4.5M"), "720p30": (720, 29.97, "3M"), "1080p50": (1080, 50, "6M"), "1080p25": (1080, 25, "4.5M"), "720p50": (720, 50, "4.5M"), "720p25": (720, 25, "3M")}
TC_HEIGHT, TC_FPS, TC_VBITRATE = TCP.get(str(TRANSCODE).lower().strip(), (0, 0, ""))
TRANSCODE = TC_HEIGHT > 0
TC_BUFSIZE, TC_ABITRATE = TC_VBITRATE, ""   # a quality limit sets both (qset)
TC_LEAD = 4.0
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import admarks  # noqa: E402
import aslots  # noqa: E402
import gpu  # noqa: E402
import quality  # noqa: E402
import unusual  # noqa: E402
try:
    import requests
except ImportError:
    print("[hlsloop] python requests module not found", file=sys.stderr)
    sys.exit(1)
import inputclock  # noqa: E402
import provider_error  # noqa: E402
src, ua = (sys.argv[1], sys.argv[2])
chid = sys.argv[3] if len(sys.argv) > 3 else ""
cdvr = CHANNELS_DVR.strip().rstrip("/")
if cdvr and "://" not in cdvr:
    cdvr = "http://" + cdvr
IAPI = "http://127.0.0.1:%d" % COAX_PORT
# Restarted by coax (COAX_RESTART=1): trust the previous state file for up to a minute, even from another line.
RST = os.environ.get("COAX_RESTART") == "1"
RSW = 60 if RST else 4

def ref(u):
    return hashlib.md5((u or "").encode("utf-8", "surrogatepass")).hexdigest()[:8]

def iapi(path):
    # coax's internal API (served on 127.0.0.1 only, no key)
    # Two engines can run as one channel: the session says which one asks.
    r = requests.get(IAPI + path, headers={"Accept": "application/json",
                                           "X-Coax-Session": os.environ.get("COAX_SESSION", "")[1:] or "0"}, timeout=5)
    r.raise_for_status()
    return r.json()

def jobs_load(d):
    # Recordings already extended, by either engine and on any channel (a job's ID is its own, and a shared stream extends
    # the recordings of several channels): another engine must not take an extended Duration for the original and extend it
    # again. A job in several files keeps its first record.
    og = {}
    for f in sorted(os.listdir(d)):
        if not re.fullmatch(r"(hls|ts)loop-jobs-.*\.json", f):
            continue
        try:
            jd = json.load(open(os.path.join(d, f)))
        except FileNotFoundError:
            continue
        except Exception as x:
            log("recording history %s is unreadable (%s); its recordings may be lengthened twice" % (f, x))
            continue
        for a, b in (jd.items() if isinstance(jd, dict) else ()):
            if isinstance(b, list) and len(b) == 2 and isinstance(b[1], (int, float)) and (a not in og or b[1] < og[a][1]):
                og[a] = b
    return og

HSX = re.compile("(/live/[^/?]+/[^/?]+/[0-9]+)(?:\\.ts)?(?=$|\\?)")

def hsu(u):
    return HSX.sub("\\1.m3u8", u or "", count=1)
if HSX.search(src):
    src = hsu(src)
    print("[hlsloop stream] input: provider stream URL is MPEG-TS; using its HLS form", file=sys.stderr, flush=True)
FF = shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"
s = requests.Session()
# The endpoint this stream started on (COAX_PROXY, set by the hub at tune time from app/egress.py). A live
# stream keeps its address for its whole life: the provider's session, redirects and segments belong to it.
if os.environ.get("COAX_PROXY"):
    # The chosen route, and only it: an inherited HTTP(S)_PROXY/ALL_PROXY in the container would otherwise be
    # merged in and could win for one scheme, sending this stream out by an address coax never measured and
    # never records - which is exactly the split the egress setting exists to prevent.
    for _var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        os.environ.pop(_var, None)
    s.proxies.update({"http": "socks5h://%s" % os.environ["COAX_PROXY"],
                      "https": "socks5h://%s" % os.environ["COAX_PROXY"]})
    # Keep `trust_env` on: it also carries REQUESTS_CA_BUNDLE, and turning it off would silently fall back to the
    # public roots for a provider behind a private CA. The variables above are gone from the environment, so what
    # `trust_env` re-reads per request can no longer name a different proxy than the route below.
s.headers["User-Agent"] = ua
PXE = [-1e9]   # when the provider last answered 407 Proxy Authentication Required (a line-wide hiccup, not one stream)
s.hooks["response"].append(lambda r, *a, **k: PXE.__setitem__(0, mono()) if r.status_code == 407 else None)
mono = time.monotonic
BUSY = (429, 503, 509)
AV = {1, 2, 3, 4, 6, 15, 17, 27, 36, 129, 135}
run = 1
CL = 4.0
JB = 5.0
xb = 0.0
pk = 1
lj = 0.0
RF = 30.0
WR = 95443.717688888
fq = collections.deque()
fql = threading.Lock()
shut = {}
wb = time.monotonic()
rb = time.monotonic()
RBT = 45.0
skf = False
rstk = False
DEADT = 60.0
COLDT = 10.0    # an HTTP error that lasts this long before the tune's first video hands off (no reserve to wait on)
COLDV = 8.0     # the same for an empty playlist: of 883 DRM bridge tunes 4 took longer to start (Dec 26, 2026)
QMAX = 60.0
PM = 45.0
LG = threading.Lock()
CNT = collections.Counter()
CK = threading.Lock()
ns = 0

def inc(k, v=1):
    with CK:
        CNT[k] += v

def log(m):
    try:
        with LG:
            sys.stderr.write("[hlsloop stream] " + str(m) + "\n")
            sys.stderr.flush()
    except Exception:
        pass
INPUT = inputclock.InputClock(log)
ff = None
sig = None
cmap = None
off = 0.0
tout = 0.0
HW = None
GPUDEC = [True]
FST = [0.0]

def hwpick():
    global HW
    if HW:
        return HW
    HW = gpu.detect(FF)
    log("transcoding with " + {"vaapi": "Intel/AMD graphics (VAAPI)", "nvenc": "NVIDIA graphics (NVENC)", "cpu": "the CPU (no hardware encoder found)"}[HW])
    return HW

def frs(f):
    for a, b in ((59.94, "60000/1001"), (29.97, "30000/1001"), (23.976, "24000/1001"), (47.952, "48000/1001")):
        if abs(f - a) < 0.01:
            return b
    return "%g" % f
SLOW = 1.03
SPD = 1.0
SPA = 1.0
RP = [None, 0.0]
SWP = [False]
ADJ = [0.0]
OFS = [0.0]
EI = {}
RQ = collections.deque(maxlen=6000)
lowt = None
ltk = -1000000000.0

def rstep(now, qs, lo, hi, win):
    global SPD, lowt, ltk
    while RQ and now - RQ[0][0] > win:
        RQ.popleft()
    qm = min((q for _, q in RQ))
    if SPD == 1.0:
        if qm >= lo:
            lowt = None
            return
        if lowt is None:
            lowt = now
        if now - lowt < 75 or now - ltk < 60:
            return
        SPD = SLOW
        lowt = None
        ltk = now
        RP[1] = now
        RP[0] = "reserve down to %.0fs; playing 3 percent slower, pitch unchanged, until it is back to %.0fs" % (qm, hi)
    elif qm >= hi:
        SPD = 1.0
        ltk = now
        RP[1] = now
        RP[0] = "reserve back to %.0fs; back to real speed" % qm

def dif(a, b):
    return (a - b + WR / 2) % WR - WR / 2

def clock_reset(q, p0, qend, offset, duration=None):
    """A source can restart PTS at zero for each ad. A discontinuity alone is not a clock change."""
    previous, _, stream = store_brk
    if previous is None or stream != cur or q["x"] == previous or p0 is None or qend is None:
        return False
    delta = dif(p0 + offset, qend)
    # Whole-second EXTINF may truncate almost a second. Allow that discrepancy
    # only when the new PTS actually advanced past the previous segment start.
    if duration and float(duration).is_integer() and delta > -duration:
        return abs(delta) > 1.0
    return abs(delta) > 0.25

def pests(p):
    if not p[1] & 64:
        return None
    af = p[3] >> 4 & 3
    if not af & 1:
        return None
    o = 5 + p[4] if af == 3 else 4
    if o + 14 > 188 or p[o:o + 3] != b"\x00\x00\x01":
        return None
    sid = p[o + 3]
    if not (192 <= sid <= 239 or sid == 189):
        return None
    fl = p[o + 7] & 192
    if not fl & 128:
        return None
    b = p[o + 14:o + 19] if fl == 192 and o + 19 <= 188 else p[o + 9:o + 14]
    return (sid, ((b[0] >> 1 & 7) << 30 | b[1] << 22 | b[2] >> 1 << 15 | b[3] << 7 | b[4] >> 1) / 90000.0)

def iskey(p):
    af = p[3] >> 4 & 3
    if af == 3 and p[4] and p[5] & 64:
        return True
    o = 5 + p[4] if af == 3 else 4
    b = bytes(p[o + 9 + p[o + 8]:])
    i = b.find(b"\x00\x00\x01")
    while 0 <= i < len(b) - 3:
        n = b[i + 3]
        if not n & 128 and (i + 4 < len(b) and b[i + 4] == 1 and (n >> 1 & 63 in (19, 20, 21, 32, 33)) or n & 31 in (5, 7)):
            return True
        i = b.find(b"\x00\x00\x01", i + 3)
    return False

def kfo(d, a, b):
    for j in range(a, b - 187, 188):
        p = d[j:j + 188]
        if p[0] == 71 and p[1] & 64:
            q = pests(p)
            if q and 224 <= q[0] <= 239 and iskey(p):
                return j
    return None

def avlead(d, k):
    q = pests(d[k:k + 188])
    vk = q[1] if q else None
    if vk is None:
        return 0.0
    for j in range(k, min(len(d), k + 188 * 3000) - 187, 188):
        p = d[j:j + 188]
        if p[0] == 71 and p[1] & 64:
            q = pests(p)
            if q and (192 <= q[0] <= 223 or q[0] == 189):
                return min(max(dif(vk, q[1]), 0.0), 1.0)
    return 0.0

def note(b):
    e = EI.get(ff.pid) if ff else None
    if not e or (e[3] is not None and e[4] is not None):
        return
    for j in range(0, len(b) - 187, 188):
        p = b[j:j + 188]
        if p[0] != 71 or not p[1] & 64:
            continue
        q = pests(p)
        if not q:
            continue
        if e[2] is None or dif(q[1], e[2]) < 0:
            e[2] = q[1]
        if 224 <= q[0] <= 239:
            if e[3] is None and iskey(p):
                e[3] = q[1]
        elif e[4] is None:
            e[4] = q[1]
        if e[3] is not None and e[4] is not None:
            return

def takeover_time(end, codec):
    from math import ceil

    # end counts playlist seconds. The old encoder flushes a final padded frame
    # and the next encoder timestamps its priming samples before its input.
    # Allow one output frame plus the encoder delay at 48 kHz, rounded up
    # to the millisecond used by -output_ts_offset. Move both tracks together.
    frame, delay = (1536, 256) if codec == "ac3" else (1024, 1024)
    return ceil(end * 1000 + (frame + delay) / 48) / 1000

def eofs(vk, av):
    e = EI.get(ff.pid) if ff else None
    if not e or e[2] is None or e[3] is None:
        return None
    return e[0] + dif(e[3], e[2]) + dif(vk, e[3]) * e[1] - av

def ffcmd(late_audio=False):
    # Some program segments put audio after the entire first video GOP. A short
    # probe then rejects the input and loses the first pictures after the ad.
    wide = late_audio and not TRANSCODE
    b = [FF, "-hide_banner", "-loglevel", "error", "-dts_delta_threshold", "86400", "-fflags", "+discardcorrupt",
         "-probesize", "5000000" if wide else "1000000", "-analyzeduration", "3000000" if wide else "1000000"]
    if not TRANSCODE:
        return b + ["-i", "pipe:0", "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-copyts"] + (["-output_ts_offset", "%.3f" % off] if off else []) + ["-f", "mpegts", "pipe:1"]
    # Decode Dolby at the provider's own levels: ffmpeg applies the stream's dynamic range compression by
    # default (drc_scale 1), a gain that rides the program up and down by several dB, heard as the sound going
    # quiet and coming back. A receiver playing the provider's Dolby directly does not do that.
    b += ["-drc_scale:a", "0"]
    h = hwpick()
    fr = frs(TC_FPS)
    g = str(int(round(2 * TC_FPS)))
    # Interlaced broadcast (1080i, 480i) is 25 or 29.97 frames of two fields, each its own moment: a 50/59.94
    # preset gets one frame per field (one per frame halved the motion and fps= doubled it, judder on sports),
    # a 25/29.97 preset one per frame. Decided by the preset: the source rate is unknown here and feeds differ.
    fld = TC_FPS > 40
    bm = "send_field" if fld else "send_frame"
    vf = "bwdif=mode=%s:deint=interlaced," % bm + ("setpts=PTS*%.4f," % SPA if SPA != 1.0 else "") + "fps=%s,scale=-2:%s:flags=fast_bilinear" % (fr, TC_HEIGHT)
    # A hand switch can cut a GOP before the B-frames following its last reference picture arrive.
    rc = ["-b:v", TC_VBITRATE, "-maxrate", TC_VBITRATE, "-bufsize", TC_BUFSIZE, "-g", g, "-bf", "0"]
    sp_ = "setpts=PTS*%.4f," % SPA if SPA != 1.0 else ""
    if h == "vaapi" and GPUDEC[0]:
        # Decode, deinterlace, frame rate, scale and encode all on the GPU; frames never touch the CPU.
        b += ["-hwaccel", "vaapi", "-hwaccel_device", "/dev/dri/renderD128", "-hwaccel_output_format", "vaapi"]
        # deinterlace_vaapi gives both frames of a pair the same captions, and doubled ones are unreadable: keep the first's.
        cc_ = "sidedata=mode=delete:type=A53_CC:enable='mod(n,2)'," if VIEWER and fld else ""
        vc = ["-vf", "deinterlace_vaapi=rate=%s:auto=1," % ("field" if fld else "frame") + cc_ + sp_ + "fps=%s,scale_vaapi=w=-2:h=%s:format=nv12" % (fr, TC_HEIGHT), "-c:v", "h264_vaapi"] + rc
    elif h == "nvenc" and GPUDEC[0]:
        b += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        vc = ["-vf", "bwdif_cuda=mode=%s:deint=interlaced," % bm + sp_ + "fps=%s,scale_cuda=w=-2:h=%s:format=nv12" % (fr, TC_HEIGHT), "-c:v", "h264_nvenc", "-preset", "p4"] + rc
    elif h == "vaapi":
        b += ["-vaapi_device", "/dev/dri/renderD128"]
        vc = ["-vf", vf + ",format=nv12,hwupload", "-c:v", "h264_vaapi"] + rc
    elif h == "nvenc":
        vc = ["-vf", vf + ",format=yuv420p", "-c:v", "h264_nvenc", "-preset", "p4"] + rc
    else:
        vc = ["-vf", vf + ",format=yuv420p", "-c:v", "libx264", "-preset", "veryfast"] + rc
    # Audio (see aslots): the feeder gives ffmpeg one fixed input per exact audio format and sends the provider's
    # chosen track, frame by frame, to the input of its format; every other input gets silence. ffmpeg mixes them
    # into one format for the whole DVR connection (AOUT: Dolby Digital 5.1 at 640k with the "Always send Dolby
    # Digital 5.1" setting, else AAC stereo at 192k). A codec switch, a 5.1/stereo ad or the audio moving to
    # another track never changes what ffmpeg decodes, so it never restarts or rebuilds a filter. During a
    # slowdown the audio timestamps are scaled from 0 like the video's (setpts=PTS*x).
    ac, an, lay = AOUT[0]
    ar = ["-c:a", ac, "-b:a", "640k" if ac == "ac3" else "192k", "-ac", str(an), "-ar", "48000", "-output_ts_offset", "%.3f" % (OFS[0]), "-f", "mpegts", "pipe:1"]
    if TC_ABITRATE:
        ar[3] = TC_ABITRATE
    tempo = ",asetpts=PTS*%.4f,atempo=%.6f" % (SPA, 1 / SPA) if SPA != 1.0 else ""
    slots = FEED.plan() if FEED else None
    if slots is None:   # not MPEG-TS (fMP4 HLS): ffmpeg takes the provider's audio itself
        return b + ["-i", "pipe:0", "-sn", "-dn"] + vc + ["-af", "aresample=async=1:min_hard_comp=0.1" + tempo] + ar
    # Each input corrects its own timing to 10 ms: silence comes in whole frames, so where it meets real audio
    # the two can sit up to a frame apart, which 0.1 s would leave in place (audio that much off the picture).
    rs = "aresample=async=1:min_hard_comp=0.01,aformat=sample_rates=48000:channel_layouts="
    if lay == "5.1":
        # Surround inputs mix as they are; stereo and mono inputs (ads, stereo channels) are mixed apart and upmixed
        # to 5.1 (dialog to the center, ambience to the surrounds), as a receiver's own upmixer (Neural:X, Dolby
        # Surround) would do with a stereo signal: it never gets the chance, because coax always sends 5.1.
        # The upmix holds back half its window (2048 samples, 43 ms); trimming them keeps both buses in step.
        # No generated bass channel (lfe=0): receivers play LFE 10 dB up, so an upmixed ad drove the sub hot; the
        # receiver's bass management still sends the mains' low bass to the sub.
        su = [x for x in slots if aslots.chans(x["key"]) >= 3 or x["fam"] == "pcm"]
        st = [x for x in slots if x not in su]
        fc = ";".join(["[0:i:%d]%s5.1[a%d]" % (x["pid"], rs, k) for k, x in enumerate(su)] +
                      ["[0:i:%d]%sstereo[b%d]" % (x["pid"], rs, k) for k, x in enumerate(st)])
        fc += ";" + "".join("[a%d]" % k for k in range(len(su))) + "amix=inputs=%d:normalize=0:duration=longest[su]" % len(su)
        fc += ";" + "".join("[b%d]" % k for k in range(len(st))) + "amix=inputs=%d:normalize=0:duration=longest,surround=chl_out=5.1:win_size=4096:overlap=0.5:lfe=0,atrim=start_sample=2048[st]" % len(st)
        fc += ";[su][st]amix=inputs=2:normalize=0:duration=longest" + tempo + "[ao]"
    else:
        fc = ";".join("[0:i:%d]%s%s[s%d]" % (x["pid"], rs, lay, k) for k, x in enumerate(slots))
        fc += ";" + "".join("[s%d]" % k for k in range(len(slots))) + "amix=inputs=%d:normalize=0:duration=longest" % len(slots) + tempo + "[ao]"
    return b + ["-i", "pipe:0", "-filter_complex", fc, "-map", "0:v:0?", "-map", "[ao]", "-sn", "-dn"] + vc + ar

def qset():
    # The encoder about to start holds the step this viewer is at (quality.py): never scaled up, half a second of buffer.
    global TC_HEIGHT, TC_FPS, TC_VBITRATE, TC_BUFSIZE, TC_ABITRATE
    k = VIEWER.step
    q = STEPS[k]
    QD[0], QD[1] = k, None
    TC_HEIGHT, TC_FPS = "'2*trunc(min(ih,%d)/2)'" % q["height"], q["fps"]
    TC_VBITRATE, TC_BUFSIZE, TC_ABITRATE = "%dk" % q["video"], "%dk" % (q["video"] // 2), "%dk" % q["audio"]
    log("quality: %s" % qtext(q))

def qtext(q):
    return "%dp%d, %.1f Mbps" % (q["height"], round(q["fps"]), q["kbps"] / 1000.0)

def qstep(now):
    # Called by the writer: another step is another encoder, started at the next keyframe as for the refill. The wait for
    # that keyframe is counted in video sent: a slow viewer holds the writer up.
    global LIMIT, STEPS, VIEWER
    if NEWLIM and not RP[0]:
        while NEWLIM:      # only the newest: each would be another encoder
            LIMIT = NEWLIM.pop(0)
        STEPS = quality.steps(LIMIT, *TCMAX, AOUT[0][0] == "ac3")   # the sound's format stays, whatever the limit
        VIEWER = VIEWER.moved(STEPS)
        RP[0], QD[1] = "the quality limit changed; now " + qtext(STEPS[VIEWER.step]), tout
    k = VIEWER.step
    if not RP[0] and k != QD[0]:
        RP[0] = "the viewer's connection is %s; now %s" % ("slow" if k > QD[0] else "keeping up", qtext(STEPS[k]))
        QD[1] = tout
    if RP[0] and QD[1] is not None and not SWP[0]:
        RP[1] = now - (tout - QD[1])

def rtgt():
    return dep or 3 * tgt

def remux(why=None, ofs=None, late_audio=False):
    global ff, SPA
    if SEGSTORE:
        # HLS serving: no remuxer at all (segments are stored at fetch time and served as-is;
        # the writer discards queue items). Pacing/feeds bookkeeping elsewhere is unaffected.
        return
    if why:
        log("restarting remuxer: " + why)
    old = ff
    if old is not None and TRANSCODE and GPUDEC[0] and old.poll() is not None and old.returncode != 0 and old.pid not in SK and mono() - FST[0] < 20 and gpufail(old):
        GPUDEC[0] = False
        log("transcode: GPU decoding failed on this stream, decoding on the CPU instead (encoding stays on the GPU)")
    if old is not None:
        FEL.pop(old.pid, None)
        FET.pop(old.pid, None)
    SPA = SPD
    RP[0] = None
    if VIEWER:
        qset()
    OFS[0] = ofs if ofs is not None else tout + 1.4 - ADJ[0]
    if old:
        EI.pop(old.pid, None)
    if old is not None and NB[0] == 0 and old.poll() is None:
        QF.add(old.pid)   # replaced before any input: its 'no input' errors are expected
        SK.add(old.pid)
    NB[0] = 0
    ff = sp.Popen(ffcmd(late_audio), stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE)
    FEL[ff.pid] = collections.deque(maxlen=20)
    FET[ff.pid] = threading.Thread(target=fferr, args=(ff,), daemon=True)
    FET[ff.pid].start()
    FST[0] = mono()
    ADJ[0] = 0.0
    EI[ff.pid] = [OFS[0], SPA, None, None, None]
    with fql:
        fq.append(ff)
        QN[ff.pid] = QD[0]
    if old:
        shut[old.pid] = mono()
        try:
            old.stdin.close()
        except Exception:
            pass
OWT = [mono()]
NUL = (b"G\x1f\xff\x10" + b"\xff" * 184) * 7

AQ = {"pid": None, "t0": 0.0, "a": None, "told": False, "ever": False, "n": 0, "next": 0.0}
SK = set()   # encoders coax itself killed (not a GPU decoding failure)

NB = [0]        # bytes sent to the running encoder
SV = [False]    # this process has fed video to the encoder (rwait's before-first-video cap keys off this, not
                # tout: tout is restored from the previous engine's state file on a resume)
AOUT = [("ac3", 6, "5.1") if DOLBY51 else ("aac", 2, "stereo")]   # output audio of this DVR connection
FEED = aslots.Feeder(ALANG, log, FF) if TRANSCODE else None
HEARD = None if TRANSCODE else aslots.OutputWatch(log)
# A quality limit (the hub's COAX_LIMIT): one Viewer picks the step from the writes to it.
LIMIT = quality.parse(os.environ.get("COAX_LIMIT")) if TRANSCODE else None
STEPS, VIEWER, NEWLIM = [], None, []
TCMAX = TC_HEIGHT, TC_FPS, TC_VBITRATE
if LIMIT:
    AOUT[0] = ("ac3", 6, "5.1") if DOLBY51 and quality.surround(LIMIT) else ("aac", 2, "stereo")
    STEPS = quality.steps(LIMIT, *TCMAX, AOUT[0][0] == "ac3")
    VIEWER = quality.Viewer(STEPS)
QD = [0, None]   # step of the newest encoder; the output clock when another was asked for
QN = {}          # encoder pid -> its step
INIT = [b""]     # fMP4: the init segment every encoder needs first

QF = set()   # encoders replaced before any input; their ffmpeg messages are dropped
DECN = re.compile(r"^\[(h264|hevc|mpeg2video|aac|ac3|eac3|mp2|mp3) @ 0x[0-9a-f]+\] |\[dec:[a-z0-9_]+ @ 0x[0-9a-f]+\] |^\s*Last message repeated")

FEL = {}   # encoder pid -> its last ffmpeg messages, to tell a GPU decoding failure from any other early exit
FET = {}   # encoder pid -> the thread reading them
GPUERR = re.compile(r"hwaccel|vaapi|va-api|cuda|cuvid|nvdec|hw ?device|hw_?frames|hwupload|hwdownload|hardware|device creation", re.I)
AUDERR = re.compile(r"matches no streams|binding filtergraph|Parsed_a[a-z]+_\d|Parsed_surround_\d|^\[fc#\d+ @|^\[aist#[^\]]*\].*error while opening decoder", re.I)

def gpufail(p):
    # An encoder that died early moves decoding to the CPU unless its last messages show an audio input or
    # filter that failed (a stream specifier matching nothing, an audio filter or decoder that could not start;
    # -filter_complex holds only audio, the video chain is in -vf) and no GPU error: those are not the GPU's
    # fault. An exit with no telling message still falls back, as before.
    t = FET.get(p.pid)
    if t is not None:
        t.join(1.0)   # it has exited: the rest of its messages are already in the pipe
    el = list(FEL.get(p.pid, ()))
    return any(GPUERR.search(s) for s in el) or not any(AUDERR.search(s) for s in el)

def fferr(p):
    # ffmpeg's own messages. A decoder joining a feed between keyframes reports the frames before the first
    # keyframe and its headers as errors: expected, so an encoder's first 10 s of decoder messages are dropped.
    # Later decoder errors mean damaged video or audio from the provider, summed up at most once a minute.
    t0 = mono()
    tl = t0
    n = 0
    try:
        for raw in iter(p.stderr.readline, b""):
            s = raw.decode("utf-8", "replace").rstrip()
            if not s:
                continue
            if p.pid in QF:
                continue
            if DECN.search(s):
                if mono() - t0 > 10:
                    n += 1
            else:
                # Only meaningful lines are kept for gpufail: a flood of decoder noise in the first seconds
                # evicted the startup GPU/audio error lines from the 20-line ring. (Dec 2026 review)
                el = FEL.get(p.pid)
                if el is not None:
                    el.append(s)
                sys.stderr.write(s + "\n")
                sys.stderr.flush()
            if n and mono() - tl >= 60:
                log("input: the provider sent damaged video or audio (%d decoder errors in the last minute); ffmpeg skipped it" % n)
                n = 0
                tl = mono()
        if n:
            log("input: the provider sent damaged video or audio (%d decoder errors); ffmpeg skipped it" % n)
    except Exception:
        pass

def silent(pid, b):
    # If the encoder sends video without sound (the audio track it plays vanished, or ffmpeg could not follow a
    # change in the provider's audio), it is restarted to pick up the audio again. If sound is still
    # missing, it tries again after 1, 2, 4 ... 10 minutes (not every 15 s); a feed that never had sound is left alone.
    # A slow viewer makes the pump wait: then it is counted in seconds of video sent, not on the clock.
    now = VIEWER.seen if VIEWER else mono()
    if AQ["pid"] != pid:
        AQ.update(pid=pid, t0=now, a=None, told=False)
    for j in range(0, len(b) - 187, 188):
        if b[j] == 71 and b[j + 1] & 64:
            af = b[j + 3] >> 4 & 3
            o = j + (5 + b[j + 4] if af == 3 else 4)
            if af & 1 and o + 4 <= j + 188 and b[o:o + 3] == b"\x00\x00\x01" and (192 <= b[o + 3] <= 223 or b[o + 3] == 189):
                AQ.update(a=now, ever=True, n=0, next=0.0)
                return False
    if AQ["told"] or not AQ["ever"] or now < AQ["next"] or now - AQ["t0"] < 15 or now - (AQ["a"] or AQ["t0"]) < 10:
        return False
    AQ.update(told=True, next=now + min(60 * 2 ** AQ["n"], 600), n=AQ["n"] + 1)
    SK.add(pid)
    return True

def pump():
    global skf
    ob = 0
    qp = None  # the encoder whose output VIEWER judges
    lw = mono()
    ka = None
    t0p = mono()
    kq = False
    stk = False
    wk = 0.0   # last stale-writer encoder kill (see below)
    while True:
        with fql:
            p = fq[0] if fq else None
            more = len(fq) > 1
        if p is None:
            time.sleep(0.05)
            continue
        r, _, _ = select.select([p.stdout], [], [], 0.25)
        if not r and mono() - max(wb, OWT[0] if VIEWER else 0.0) > 10 and mono() - wk > 10:
            # The writer is blocked feeding the CURRENT encoder (fq[0] is the old one draining; put() writes
            # to ff, the newest): put() has no timeout, so kill ff to unblock it with EPIPE and let remux
            # restart in-process instead of waiting for the hub's frozen-feed restart. (Dec 2026 review)
            wk = mono()
            if ff is not None and ff.poll() is None:
                SK.add(ff.pid)   # coax killed it: not a GPU decoding failure
                log("output: the encoder is not taking input; restarting it")
                try:
                    ff.kill()
                except Exception as exc:
                    log("output: could not kill the wedged encoder (%s)" % exc)
        if not r and mono() - rb >= RBT and (not stk):
            stk = True
            skf = True
            log("input: fetch loop stuck for %.0fs, stopping keepalive so the stream gets restarted" % (mono() - rb))
        elif stk and mono() - rb < RBT:
            stk = False
            skf = False
        if not r and mono() - lw > 2 and (not ob % 188) and (mono() - wb < 10) and (mono() - rb < RBT):
            try:
                os.write(1, NUL)
                lw2 = lw
                lw = mono()
            except OSError:
                bye()
            if ka is None:
                ka = lw2
                kq = mono() - t0p < 15   # the first encoder warming up at tune time: expected, not logged
                if not kq:
                    log("output: no video to send for 2s, sending keepalive packets so the stream stays open")
        if not r:
            if more and mono() - shut.get(p.pid, mono()) > 5:
                try:
                    p.kill()
                except Exception:
                    pass
            elif more or p.poll() is None:
                continue
        b = os.read(p.stdout.fileno(), 65536) if r else b""
        if b and HEARD:
            HEARD.see(p.pid, b, VIEWER.seen if VIEWER else mono())
        if b and TRANSCODE and silent(p.pid, b):
            log("output: the encoder has sent no audio for 10s while video flows; restarting it")
            try:
                p.kill()
            except Exception:
                pass
        if not b:
            if more:
                with fql:
                    fq.popleft()
                try:
                    p.wait(1)
                except Exception:
                    # Still alive after its stdout closed: popped, so killall could never reach it (a GPU-hung
                    # orphan would keep its contexts until the hub kills the process group). Kill it here.
                    try:
                        p.kill()
                    except Exception as exc:
                        log("output: could not kill a drained encoder that would not exit (%s)" % exc)
                shut.pop(p.pid, None)
                SK.discard(p.pid)   # prune with the reap: a recycled pid must not inherit a stale mark
                QF.discard(p.pid)
                b = b"\xff" * ((188 - ob % 188) % 188)
            elif p.poll() is not None:
                time.sleep(0.05)
            if not b:
                continue
        try:
            if VIEWER:
                if p.pid != qp:
                    qp = p.pid
                    VIEWER.encoder(QN.pop(qp, 0))
                qa, qz = quality.last_time(b, -ob % 188), len(b)
                qw = mono()
            while b:
                n = os.write(1, b)
                b = b[n:]
                ob += n
                OWT[0] = mono()
            INPUT.sent(p)
            if VIEWER:
                qw = mono() - qw
                VIEWER.sent(mono(), qw, qa, qz)
                if p.pid in shut:      # the viewer kept it waiting: no reason to cut its end off
                    shut[p.pid] += qw
            if ka is not None:
                if not kq or mono() - ka > 8:
                    inc("ka", mono() - ka)
                    log("output: video flowing again after %.1fs without video" % (mono() - ka))
                ka = None
            lw = mono()
        except OSError:
            bye()

def gone():
    try:
        pl = select.poll()
        pl.register(1, select.POLLOUT)
        return any((e & (select.POLLERR | select.POLLHUP) for _, e in pl.poll(0)))
    except Exception:
        return False

def put(b, revision=None):
    if SEGSTORE:
        return   # HLS serving: bytes were stored at fetch time; nothing reaches a remuxer
    if b:
        SV[0] = True
    if FEED:
        if NB[0] == 0 and FEED.wants_more(b):
            remux(ofs=OFS[0])   # this encoder has had nothing yet: build the one these bytes need (nobody sees
                                # it), on the same output timeline
        if FEED.missing and not RP[0]:
            RP[0] = "the provider's audio switched to %s; adding its input" % FEED.missing   # at the next keyframe
            RP[1] = mono()
        if FEED.dead() and not RP[0]:
            FEED.revive()   # the track is chosen again; the restart happens at the next keyframe
            RP[0] = "no audio reached the encoder for %d s; starting it again on the best track" % aslots.AUDIO_DEAD
            RP[1] = mono()
        b = (FEED.psi() if NB[0] == 0 else b"") + FEED.feed(b)   # a new encoder learns the audio inputs at once
    NB[0] += len(b)
    if TRANSCODE:
        note(b)
    try:
        INPUT.feeding(ff, revision)
        ff.stdin.write(b)
        ff.stdin.flush()
    except Exception as e:
        if gone():
            bye()
        remux("remuxer rejected data (%s)" % e)
        if FEED:
            b = FEED.psi(fresh=False) + b   # the same bytes again: only the tables, no new start
            NB[0] = len(b)
        try:
            INPUT.feeding(ff, revision)
            ff.stdin.write(b)
            ff.stdin.flush()
        except Exception:
            pass

def attrs(x):
    return {k: v.strip(chr(34)) for k, v in re.findall("([A-Z0-9-]+)=(\\\"[^\\\"]*\\\"|[^,]*)", x.split(":", 1)[1])}

def tsig(d):
    try:
        if not d or d[0] != 71:
            return None
        pmt = None
        for i in range(0, min(len(d), 188 * 600), 188):
            p = d[i:i + 188]
            if len(p) < 188 or p[0] != 71:
                return None
            if not p[1] & 64:
                continue
            pid = (p[1] & 31) << 8 | p[2]
            af = p[3] >> 4 & 3
            if af == 2:
                continue
            o = 5 + p[4] if af == 3 else 4
            o += 1 + p[o]
            sl = (p[o + 1] & 15) << 8 | p[o + 2]
            end = min(o + 3 + sl - 4, 188)
            if pid == 0 and p[o] == 0:
                for j in range(o + 8, end, 4):
                    if p[j] << 8 | p[j + 1]:
                        pmt = (p[j + 2] & 31) << 8 | p[j + 3]
                        break
            elif pid == pmt and p[o] == 2:
                j = o + 12 + ((p[o + 10] & 15) << 8 | p[o + 11])
                es = []
                while j + 5 <= end:
                    es.append((p[j], (p[j + 1] & 31) << 8 | p[j + 2]))
                    j += 5 + ((p[j + 3] & 15) << 8 | p[j + 4])
                return tuple(sorted((e for e in es if e[0] in AV)))
    except Exception:
        pass
    return None
PSK = None
nsk = 0
PHG = [None, False]   # first offline placeholder seen on this stream, and whether it was logged

def pts0(d):
    global PSK
    fb = None
    fv = None
    PSK = None
    try:
        for i in range(0, min(len(d), 188 * 2000), 188):
            p = d[i:i + 188]
            if len(p) < 188 or p[0] != 71:
                return None
            if not p[1] & 64:
                continue
            af = p[3] >> 4 & 3
            if af == 2:
                continue
            o = 5 + p[4] if af == 3 else 4
            if o + 14 <= 188 and p[o:o + 3] == bytes([0, 0, 1]) and (p[o + 3] >= 192) and (p[o + 3] <= 239) and p[o + 7] & 128:
                b = p[o + 9:o + 14]
                v = ((b[0] >> 1 & 7) << 30 | b[1] << 22 | b[2] >> 1 << 15 | b[3] << 7 | b[4] >> 1) / 90000.0
                if p[o + 3] >= 224:
                    fv = v if fv is None else fv
                elif fb is None:
                    fb = v
                if fv is not None and fb is not None:
                    break
    except Exception:
        pass
    if fv is not None and fb is not None:
        PSK = fv - fb
    if fv is None or fb is None:
        return fv if fv is not None else fb
    return fv if abs(fv - fb) > 5 else min(fv, fb)
keys = {}
warned = set()
DRMS = {}   # stream URL -> when it was last found DRM-protected
DRM_REST = 600   # a stream found DRM is no backup for 10 minutes, then it may be tried again (a provider can drop DRM)

def drms():
    """Stream URLs found DRM-protected within DRM_REST."""
    return {u for u, t in DRMS.items() if mono() - t < DRM_REST}

def drm(k):
    """A segment key coax cannot decrypt: anything but AES-128 with the plain (identity) key format."""
    return bool(k) and (k[0] != "AES-128" or k[3].lower() not in ("", "identity"))

def keypick(old, new, adjacent):
    """The key for the segments after a key line. Adjacent key lines of different KEYFORMATs are alternatives for the
    same segments: a usable AES-128 one beats a DRM one. One of the same format (no KEYFORMAT is identity) replaces
    the old key (RFC 8216), and METHOD=NONE (None) is no alternative, so a DRM line after either still counts."""
    fmt = lambda k: (k[3] or "identity").lower()  # noqa: E731
    return old if adjacent and old and new and fmt(old) != fmt(new) and drm(new) and not drm(old) else new

def drm_key(segs):
    """The DRM key of a playlist read when most of its segments need a license, else None. Most, not all: a DRM
    channel's clear ad inserts do not hide it. Not one: a short DRM stretch in a clear feed is passed through."""
    ks = [q["k"] for q in segs if drm(q["k"])]
    return ks[-1] if segs and 2 * len(ks) > len(segs) else None

def not_drm(fl, cur, drms):
    """The failover list without streams found DRM-protected (a probe cannot tell them from a live feed), the playing
    one kept, so a channel whose streams are all DRM rests instead of switching between them."""
    return [u for u in fl if u == cur or u not in drms] or [cur]

def tsok(q, d):
    if not q["m"] and d[:3] != b"ID3" and (not (d[:1] == b"G" and (len(d) < 189 or d[188] == 71))):
        raise ValueError("segment is not MPEG-TS (%d bytes)" % len(d))
    return d

MH = [0]   # master playlist hops in a row

def grab(r, lim, cap=0):
    # Read a response body within an overall deadline (the read timeout only limits each pause), so a provider
    # trickling bytes cannot hold the fetch loop while the reserve drains, and a live MPEG-TS body sent where a
    # playlist was expected cannot be read forever. Always closes the response, so no connection lingers.
    try:
        r.raise_for_status()
        end = mono() + lim
        b = bytearray()
        for c in r.iter_content(65536):
            b += c
            if cap and len(b) > cap:
                raise ValueError("response is not an m3u8 playlist (%d+ bytes)" % len(b))
            if mono() > end:
                raise ValueError("download still unfinished after %ds" % lim)
        return bytes(b)
    finally:
        r.close()

def fetch(q):
    h = {"Range": "bytes=%d-%d" % (q["b"][1], q["b"][1] + q["b"][0] - 1)} if q["b"] else {}
    d = grab(s.get(q["u"], headers=h, timeout=(3, 5), stream=True), max(3 * tgt, 30))
    k = q["k"]
    if not k:
        return tsok(q, d)
    if k[0] != "AES-128":
        if k[0] not in warned:
            log("unsupported encryption " + k[0] + ", passing through")
            warned.add(k[0])
        return d
    if k[1] not in keys:
        if len(keys) > 50:   # providers that rotate the key every segment
            keys.clear()
        keys[k[1]] = grab(s.get(k[1], timeout=(3, 5), stream=True), 30)
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    iv = int(k[2], 16).to_bytes(16, "big") if k[2] else q["s"].to_bytes(16, "big")
    c = Cipher(algorithms.AES(keys[k[1]]), modes.CBC(iv)).decryptor()
    d = c.update(d) + c.finalize()
    return tsok(q, d[:-d[-1]] if d and 0 < d[-1] <= 16 else d)
st = "/tmp/hlsloop-" + hashlib.md5(("ch" + chid if chid.isdigit() else src).encode("utf-8", "surrogatepass")).hexdigest() + re.sub("[^0-9~]", "", os.environ.get("COAX_SESSION", "")) + ".json"
# Optional HLS serving store (COAX_HLS_SERVE=1, set by the hub for opted-in direct-HLS lineups):
# fetched segment/init bytes are also written under COAX_SEGSTORE so coax can serve its own
# master+variant playlists over the loop's segments — the reserve/lead/failover loop above is
# unchanged, and subtitle renditions ride in the served master. Store failures never fail the loop.
SEGSTORE = os.environ.get("COAX_SEGSTORE", "") if os.environ.get("COAX_HLS_SERVE") == "1" else ""
store_id = [None]       # follows the window across warm restarts so ad dates stay with the same store
store_win = []          # [[outseq, duration], ...] newest last, mirrors the files on disk
store_init = [False]    # an init segment is currently stored
store_bad = [False]     # a store failure was already logged
store_next = [0]        # next coax-owned output seq (persisted as "outseq" beside the window)
store_src = [None]      # the stream the newest stored segment came from (None: not known, persisted as "ssrc")
store_held = []         # [(upstream seq, file name, duration, stream, break number)] fetched, on disk, not yet served: the reserve
store_hn = [0]          # counter for the held files' names (q<n>.ts)
store_dseq = [0]        # discontinuities that left the window (EXT-X-DISCONTINUITY-SEQUENCE, persisted as "dseq")
store_sx = [None]       # break number of the newest segment served (persisted as "sx")
store_brk = [None, None, None]   # break number of the newest segment fetched, what is added to the playlist's own numbers, stream
store_nos = {}          # path -> break number of the segments fetched lately (with the two above persisted as "brk")
store_mst = [None]      # (stream, its EXT-X-MEDIA lines, the address they are relative to): the session this process reads
tgt = 10                # playlist target duration (the fetch loop refreshes it per read)
store_ns = {}           # output seq -> the provider's number of the segment, for those in the window
store_lo = [None]       # the furthest output seq the served playlist started at (persisted as "from"): it never goes back
store_up = [()]         # (seq, duration) of the segments in the provider's playlist as last read
STORE_MAX = 30          # stored segments kept (the reserve window the server advertises)

def store_behind():
    """Seconds of the provider's playlist after the newest segment served (None: nothing served or read yet): how far a separate
    audio or subtitle track, which the server reads itself (app/renditions.py), has to be held back to go with the
    video. Never less than what is held: after a channel restart the numbers no longer compare."""
    if wlast is None or not store_win or not store_up[0]:
        return None
    return round(max(sum(d for n, d in store_up[0] if n > wlast), Qs[0], 0.0), 1)

def store_first():
    """The output seq the served playlist starts at while the source has separate audio, else None (the whole window). coax
    keeps segments longer than the source lists them, and a player that finds a section whole in the video but not in the
    audio waits for the rest of the sound for good (Kodi 21). Three segments at least."""
    if not (store_mst[0] and store_win and any("TYPE=AUDIO" in x and "URI=" in x for x in store_mst[0][1])):
        return store_lo[0]
    listed, at = {n for n, _d in store_up[0]}, len(store_win)
    while at and store_ns.get(store_win[at - 1][0]) in listed:
        at -= 1
    store_lo[0] = max(store_win[max(min(at, len(store_win) - 3), 0)][0], store_lo[0] or 0)
    return store_lo[0]

def store_put(name, data):
    """Write one file into the store; True only once it is on disk. A failure is logged once
    and reported, so callers advance the window/init flag only for files that exist."""
    try:
        os.makedirs(SEGSTORE, exist_ok=True)
        tmp = os.path.join(SEGSTORE, name + ".tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, os.path.join(SEGSTORE, name))
        return True
    except Exception as e:
        if not store_bad[0]:
            store_bad[0] = True
            log("segment store write failed (%s); HLS serving for this stream is off" % e)
        return False

def store_window_add(win, outseq, dur, keep=STORE_MAX, disc=False):
    """Append [outseq, dur] to a stored window ([outseq, dur, breaks] for a segment that does not continue the
    one before it), evicting the oldest past `keep`. Returns the evicted outseqs (their files go). Pure: the
    bookkeeping the tests drive without an engine."""
    win.append([outseq, dur, int(disc)] if disc else [outseq, dur])
    gone = []
    while len(win) > keep:
        gone.append(win.pop(0)[0])
    return gone

def store_gc(directory, keep_names):
    """Delete every file in the store dir that is not in keep_names (the previous process's
    leftovers included); best-effort, never raises. Returns what it removed."""
    gone = []
    try:
        names = os.listdir(directory)
    except OSError:
        return gone
    for name in names:
        if name in keep_names:
            continue
        try:
            os.remove(os.path.join(directory, name))
            gone.append(name)
        except OSError:
            pass
    return gone

def store_marks():
    return sum(e[2] for e in store_win if len(e) > 2)

def store_breaks(segs, new, stream):
    """Give each segment its break number ("x"): how many EXT-X-DISCONTINUITY come before it. A player goes by that number
    to pair the video with a separate audio track, so the served playlist says the source's own.
    The source can count from 0 again in each session it opens (Pluto does, Dec 23, 2026), and without an
    EXT-X-DISCONTINUITY-SEQUENCE its count drops as segments leave: then (store_brk[1] None) the count goes on from the last segments both have, and at another stream one break further."""
    no, shift, was = store_brk
    if no is None:
        shift = 0
    elif stream != was:
        shift = no + 1 - new[0]["x"] if new else None
    elif shift is None:
        known = [q for q in reversed(segs) if q["p"] in store_nos]
        both = next((q for q in known if q not in new), None)
        # After a restart the reserve is new again, though known; so is an ad that comes back at the same address, which must
        # not number the next segment below the last one served.
        fits = [k for k in (store_nos[q["p"]] - q["x"] for q in known) if new and new[0]["x"] + k >= (store_sx[0] or 0)]
        if both:
            shift = store_nos[both["p"]] - both["x"]
        elif fits:
            shift = min(fits)
        elif new:
            shift = no - new[0]["x"]
    if shift is None:
        return              # nothing new to number yet
    if no is not None and new and new[0]["x"] + shift - no > STORE_MAX:
        shift = no + 1 - new[0]["x"]    # a source that jumps in its count: one break
    store_brk[1] = shift
    for q in segs:
        q["x"] += shift

def store_fetched(q, stream):
    """Remember the break number of a segment just fetched, and its stream: until one of a new stream is, it is new."""
    if stream != store_brk[2]:
        store_nos.clear()
    store_brk[0], store_brk[2] = q["x"], stream
    store_nos.pop(q["p"], None)
    store_nos[q["p"]] = q["x"]
    while len(store_nos) > 30:
        del store_nos[next(iter(store_nos))]

def store_hold(n, dur, data, src=None, x=None):
    """Keep one fetched segment on disk, not yet in the served window: store_publish adds it when the writer
    reaches it. The segments held are the reserve. Channels DVR keeps only about 6 s of an HLS source (measured
    Dec 13, 2026 on a live direct-HLS stream, its own buffer_seconds 5.2 to 7.4) and plays at the newest segment
    of the playlist, so a window that advanced at fetch speed left no reserve at all. True once on disk."""
    if not SEGSTORE:
        return False
    store_hn[0] += 1
    name = "q%d.ts" % store_hn[0]
    if not store_put(name, data):
        return False
    store_held.append((n, name, dur, src, x))
    return True

def store_publish(n):
    """Move the held segment of upstream seq `n` into the served window, under the next coax-owned output seq.

    Output seqs are contiguous and ours, not the upstream's: a skipped upstream segment
    (105 fails, 106 stores) must not change 106's rendered MEDIA-SEQUENCE when the window
    slides past 104 later. Held segments before it never reached the writer (a handoff
    dropped them): their files go. Only a file that is on disk joins the window.

    A segment after one of another stream (a failover, a hand switch), or after a break the source itself marks (an
    ad), is marked: its timestamps, and maybe its format, do not continue the one before it, and the playlist must
    say so (EXT-X-DISCONTINUITY), once for each break so that the count stays the source's. A restart of
    this process that goes on with the same stream is no break: marked, Kodi waited for the same mark in the
    separate audio track, which has none, and its picture never came back."""
    if not SEGSTORE:
        return None
    at = next((i for i, held in enumerate(store_held) if held[0] == n), None)
    if at is None:
        return None     # never held (its write failed): the segments held after it stay for their own turn
    for held in store_held[:at]:
        try:
            os.remove(os.path.join(SEGSTORE, held[1]))
        except OSError:
            pass
    hit = store_held[at]
    del store_held[:at + 1]
    _n, name, dur, src, x = hit
    outseq = store_next[0]
    try:
        os.replace(os.path.join(SEGSTORE, name), os.path.join(SEGSTORE, "%d.ts" % outseq))
    except OSError:
        return None     # its file is gone (a new init cleared the store): the window keeps what it has
    store_next[0] = outseq + 1
    disc = 0
    if store_win:
        disc = max(int(src != store_src[0]), x - store_sx[0] if None not in (x, store_sx[0]) else 0)
        disc = disc if disc <= STORE_MAX else 1     # a source that jumps in its count
    elif x is not None:
        store_dseq[0] = max(store_dseq[0], x)
    store_src[0], store_sx[0] = src, x
    store_ns[outseq] = _n
    marks = store_marks() + disc
    gone = store_window_add(store_win, outseq, dur, disc=disc)
    store_dseq[0] += marks - store_marks()
    for old in gone:
        store_ns.pop(old, None)
        try:
            os.remove(os.path.join(SEGSTORE, "%d.ts" % old))
        except OSError:
            pass
    return outseq

def store_seg(n, dur, data, src=None, x=None):
    """Store one segment and serve it at once (hold, then publish): the output seq, or None."""
    return store_publish(n) if store_hold(n, dur, data, src, x) else None

def store_lead():
    """How far the served window may run ahead of real time: three target durations, what an HLS player starts
    behind the newest segment at most, and never under the 6 s Channels DVR holds. Fetched video past it waits
    as the reserve."""
    return max(3.0 * tgt, 6.0)

def store_init_put(data):
    if not SEGSTORE:
        return False
    ok = store_put("init.mp4", data)
    if ok:
        store_init[0] = True
    return ok

def store_reinit(data):
    """Publish a new init segment, then retire the old timeline. The fetch already succeeded
    in the caller, and the new init must be on disk before the old window goes: if storing it
    fails, the last good window keeps serving instead of an empty 503."""
    if not SEGSTORE:
        return False
    if not store_init_put(data):
        return False
    _store_reset_win()
    return True

def _store_reset_win():
    """Clear the stored window/listings after a new init is safely stored (init.mp4 stays)."""
    store_dseq[0] += store_marks()
    store_win.clear()
    store_ns.clear()
    del store_held[:]       # their files go with the old timeline (store_gc below)
    store_init[0] = True
    store_gc(SEGSTORE, {"init.mp4"})

def store_clear():
    if not SEGSTORE:
        return
    store_win.clear()
    del store_held[:]
    store_init[0] = False
    store_gc(SEGSTORE, set())

def store_reconcile(resumed_win, resumed_init, resumed_next, resumed_dseq=0, resumed_src=None, resumed_sx=None, resumed_brk=None, resumed_lo=None, resumed_ns=None, same=None, resumed_id=None):
    """Reconcile this process's store with its resumed state at startup: adopt the resumed
    window (files named by output seq, init flag as saved) and delete every other file, so
    segments left by earlier processes cannot grow the store past STORE_MAX unbounded.
    Without a resumed window everything on disk is stale and goes, and the output seqs start at the clock: a
    player still on the last session's playlist only takes a segment numbered past the one it has, so a count that
    began again at 0 froze its picture. shortcut: segments under a second long for a whole session would outrun the
    clock; carry the old count over too if a feed ever has them.
    resumed_src: the stream of the newest segment served, so going on with it is not marked as a break; resumed_sx: its
    break number; resumed_brk: (the number of the newest segment fetched, its stream, store_nos); resumed_lo, resumed_ns: store_lo and store_ns.
    same: (old, new) address of one stream, which another line's login changes: it is no other stream."""
    if not SEGSTORE:
        return
    if same and resumed_src == same[0]:
        resumed_src = same[1]
    if same and resumed_brk and resumed_brk[1] == same[0]:
        resumed_brk = [resumed_brk[0], same[1], resumed_brk[2]]
    try:
        win = [[int(e[0]), float(e[1])] + ([int(e[2])] if len(e) > 2 else []) for e in (resumed_win or [])]
    except (TypeError, ValueError, IndexError):
        win = []
    try:
        store_dseq[0] = int(resumed_dseq or 0)
    except (TypeError, ValueError):
        store_dseq[0] = 0
    try:
        nxt = int(resumed_next)
    except (TypeError, ValueError):
        nxt = 0
    nxt = max(nxt, max(e[0] for e in win) + 1 if win else int(time.time()))
    keep = {"%d.ts" % e[0] for e in win}
    if resumed_init:
        keep.add("init.mp4")
    gone = store_gc(SEGSTORE, keep)
    store_win[:] = win[-STORE_MAX:]
    store_init[0] = bool(resumed_init)
    store_next[0] = nxt
    store_src[0] = resumed_src if win else None
    if win and isinstance(resumed_sx, int) and resumed_brk:
        store_sx[0] = resumed_sx
        store_brk[:] = resumed_brk[0], None, resumed_brk[1]
        store_nos.update(resumed_brk[2])
    if win:
        store_lo[0] = resumed_lo
        store_ns.update((a, b) for a, b in resumed_ns or [])
    if win and isinstance(resumed_id, str) and resumed_id:
        store_id[0] = resumed_id
    else:
        store_id[0] = os.urandom(12).hex()
    if gone:
        log("segment store: removed %d stale file(s) from earlier runs" % len(gone))

last = None
rseen = None
seen = collections.deque(maxlen=30)
stalled = False
oend = None
rcur = None
wlast = None
wpart = None
rpart = None
dep = 0.0
wlead = 0.0
xgap = None
switch_state = None
written_date = None  # program date at the same boundary, when supplied
written_end = None   # provider video time after the last whole or part-sent segment
sl = threading.Lock()

def manual_depth(state, edge_time, target):
    # A direct HLS writer publishes segments without a transport clock.
    if state.get("oend") is None and not state.get("segs"):
        return None
    # Only the unsent queue can be replaced. The player already has its lead.
    queued = max(0.0, state.get("res", 0.0) - max(state.get("lead", 0.0), 0.0))
    # The display reserve rounds to tenths, enough to hide the first frame
    # sent from a segment. Qs tracks the remaining part at writer precision.
    queued = max(0.0, state.get("unsent", queued))
    if not state.get("final") and "loaded" in state:
        # A periodic save can precede the last write. Allow for playback up
        # to the restart, never for time spent fetching the new playlist.
        queued = max(0.0, queued - max(0.0, state["loaded"] - state["t"]))
    age = state.get("input_age")
    # Measure to the replacement edge observation, including restart time.
    # A missing input clock (e.g. backpressure) gives no evidence of a stall.
    if age is None:
        return queued
    elapsed = max(0.0, edge_time - state["t"])
    elapsed += max(0.0, age)
    # The edge advances by publications, not continuously. A fraction of
    # a publication period must not round a part-sent segment back in.
    return queued + (min(DEADT, elapsed) // target) * target

def switch_origin(state, now):
    # A replacement which never delivered has no queue of its own to measure.
    # Keep the original snapshot (including its first load time) through it.
    if state.get("pending"):
        return state["pending"]
    fields = ("oend", "res", "lead", "unsent", "final", "t", "input_age", "written_end", "written_date")
    return dict({k: state[k] for k in fields if k in state}, segs=bool(state.get("segs")), loaded=now)

def newer(o, x):
    # The hub moved this channel here from the other engine (a stream of the other format): that engine's state,
    # if it wrote last, else None. Only the output clock, audio format, player lead and the viewer's depth carry over.
    def rd(p):
        try:
            with open(p) as state_file:
                return json.load(state_file)
        except Exception:
            return None
    j, k = rd(x), rd(o)
    try:
        return j if time.time() - j["t"] < RSW and j["t"] > ((k or {}).get("t") or 0) else None
    except Exception:
        return None
XJ = newer(st, st.replace("/tmp/hlsloop-", "/tmp/tsloop-", 1)) if os.environ.get("COAX_NEWSTREAM") else None
resumed_store = None   # store_reconcile's arguments from the state file this process resumes, if it does
resumed_ads = [None, None]     # the stream whose ads were read, and what admarks.Marks kept of them
resumed_same = None    # (its address then, now) of the stream that goes on, when it is restarted on another line
try:
    j = XJ
    if not j:
        with open(st) as state_file:
            j = json.load(state_file)
    if XJ:
        xb = float(j.get("xb", 0.0)) if RST else 0.0
        pk = max(1, int(j.get("pk", 1)))
        wlead = max(j.get("lead", 0.0) - (time.time() - j["t"]), 0.0) if RST else 0.0
        # The output clock too (Dec 2026 review): tsloop's offset, and its output end (dl[prim] + off, its
        # qend) as our oend, so passthrough keeps one timeline across the switch instead of resetting it.
        off = float(j.get("off", 0.0) or 0.0)
        _dl, _prim = j.get("dl") or {}, j.get("prim")
        oend = (_dl[str(_prim)] + off) if _prim is not None and str(_prim) in _dl else None
        # Join only as deep as the viewer is behind live: the MPEG-TS engine's unsent reserve plus the time since it
        # wrote it. A cold start takes the whole playlist (about 60 s back) and replays what was already shown.
        xgap = max(float(j.get("res") or 0.0), 0.0) + max(time.time() - j["t"], 0.0)
        log("keeping the output clock of the MPEG-TS engine")
    elif time.time() - j["t"] < RSW and (j.get("src") == src or RST):
        last = j["last"] if j["hasseq"] else None
        rseen = set(j["seen"])
        seen.extend(j["seen"])
        off = j.get("off", 0.0)
        oend = j.get("oend")
        rcur = j.get("cur") if j.get("src") == src else None
        try:   # a restarted engine keeps the DRM rest (seconds since found); a bad entry never cuts the resume short
            for u, a in (j.get("drm") or {}).items():
                DRMS[u] = mono() - float(a) - max(time.time() - j["t"], 0.0)
        except Exception:
            pass
        wlast = last
        rpart = j.get("part")   # counted without the marks of ads
        resumed_ads = [j.get("cur"), j.get("ads") if j["hasseq"] else None]
        dep = j.get("dep") or 0.0
        xb = float(j.get("xb", 0.0)) if RST else 0.0   # a new DVR connection has no player lead yet
        pk = max(1, int(j.get("pk", 1)))
        rstk = bool(j.get("stk")) and RST
        wlead = max(j.get("lead", 0.0) - (time.time() - j["t"]), 0.0) if RST else 0.0
        if os.environ.get("COAX_NEWSTREAM"):
            switch_state = switch_origin(j, time.time())
        resumed_store = (j.get("segs") or [], bool(j.get("init")), j.get("outseq"), j.get("dseq"), j.get("ssrc"), j.get("sx"), j.get("brk"), j.get("from"), j.get("ns"))
        if RST and not os.environ.get("COAX_NEWSTREAM") and j.get("src") != src:
            resumed_ads[0] = src
            resumed_same = (j.get("cur"), src)   # the hub says it is the stream that played: only the login in its address changed
        log("resuming after an engine restart")
    if VIEWER and RST and time.time() - j["t"] < RSW and j.get("lim") == list(LIMIT):
        VIEWER = quality.Viewer(STEPS, *j["q"])   # the same viewer goes on where it was
    if time.time() - j["t"] < RSW and isinstance(j.get("aout"), list) and len(j["aout"]) == 3 and (j.get("lim") == (LIMIT and list(LIMIT)) or VIEWER and RST and not j.get("copy")):
        AOUT[0] = tuple(j["aout"])   # the same DVR connection keeps its audio format (engine restart, hand switch)
        if VIEWER:
            STEPS[:] = quality.steps(LIMIT, *TCMAX, AOUT[0][0] == "ac3")
except Exception:
    pass
hasseq = True
if SEGSTORE:
    # Adopt the resumed window (if any) and delete every other file a previous process left:
    # eviction alone only ever removes what this process tracked.
    try:
        store_reconcile(*(resumed_store or ([], False, 0)), same=resumed_same,
                        resumed_id=j.get("store_id") if resumed_store else None)
    except Exception as e:  # noqa: BLE001 - reconciliation must never stop the loop starting
        log("segment store reconcile failed (%s); continuing with an empty store" % e)
        store_win.clear()
        store_init[0] = False
        store_next[0] = int(time.time())
        store_id[0] = os.urandom(12).hex()

def marker(kind):
    log("ad marker %s [ref %s]" % (kind, ref(cur)))

MARKS = [resumed_ads[0], admarks.Marks(resumed_ads[1], marker), None]    # the stream whose ads are read, its admarks.Marks, and the last error

def save(final=False):
    try:
        part = wpart            # the writer changes it meanwhile
        with sl:
            with os.fdopen(os.open(st + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                accepted = INPUT.previous
                # INPUT.pause also clears previous. Only carry the old queue until first input.
                pending = switch_state if not ns else None
                json.dump({"pending": pending, "written_end": written_end, "written_date": written_date, "unsent": Qs[0], "final": final, "input_age": None if accepted is None else mono() - accepted, "res": round(Qs[0] + max(wlead, 0.0), 1), "last": wlast, "part": part and [part[0], MARKS[1].plain(*part)], "ads": MARKS[1].keep() if MARKS[0] == cur else None, "hasseq": hasseq, "seen": list(seen), "off": off, "oend": oend, "cur": cur, "src": src, "dep": dep, "lead": wlead, "xb": xb, "pk": pk, "stk": skf, "to": tout, "aout": list(AOUT[0]), **({} if TRANSCODE else {"copy": 1}), **({"lim": list(LIMIT), "q": [VIEWER.step, VIEWER.hold, VIEWER.failed]} if VIEWER else {}), "drm": {u: round(mono() - t, 1) for u, t in list(DRMS.items())}, "store_id": store_id[0], "store_mono": time.monotonic(), "segs": list(store_win), "from": store_first(), "ns": list(store_ns.items()), "init": store_init[0], "outseq": store_next[0], "dseq": store_dseq[0], "ssrc": store_src[0], "sx": store_sx[0], "brk": [store_brk[0], store_brk[2], dict(store_nos)] if store_brk[0] is not None else None, "mst": [*store_mst[0][1:], store_brk[1]] if store_mst[0] and store_mst[0][0] == cur and store_brk[2] in (None, cur) and store_brk[1] is not None else None, "tgt": tgt, "behind": store_behind() if SEGSTORE else None, "t": time.time()}, f)
            os.replace(st + ".tmp", st)
    except Exception:
        pass

def beat():
    while run:
        INPUT.report_reserve()
        save()
        time.sleep(1)

XC = re.compile("/(live|hls)/([^/]+)/([^/]+)/")

def same_line(a, b):
    """True when two stream addresses are one provider login: one connection there, so no request for the one
    while the other plays."""
    # /play/source/123.m3u8 looks like a short Xtream login. Only the provider knows which.
    if os.environ.get("COAX_FASTCHANNELS") == "1":
        return False
    def login(path):
        short = re.fullmatch(r"/([^/]+)/([^/]+)/\d+(?:\.(?:ts|m3u8))?/?", path, re.I)
        if short:
            return short.groups()
        match = XC.search(path)
        return match.group(2, 3) if match else None

    first, second = up.urlsplit(a), up.urlsplit(b)
    pair = login(first.path)
    return bool(pair and first.netloc == second.netloc and pair == login(second.path))

ROUTES = {}   # backup stream URL -> the SOCKS address coax says it must leave by ("" is direct)
RT = [os.environ.get("COAX_PROXY") or ""]   # the route this session leaves by now ("" is direct)
if "COAX_HOME_PROXY" in os.environ:
    ROUTES[src] = os.environ["COAX_HOME_PROXY"]   # the tuned stream's own route, for a failback coax did not list

# Never AV1 where Transcode in Settings is off (COAX_NO_AV1), not even in an engine that transcodes for another reason.
NO_AV1 = os.environ.get("COAX_NO_AV1") == "1"
AV1 = set(filter(None, os.environ.get("COAX_AV1", "").split("\n")))     # stream URLs found to be AV1, see unusual.restart

def feeds():
    if not chid.isdigit():
        return [src]
    try:
        rows = iapi("/internal/channels/%d/streams" % int(chid)) or []
        # The exit each backup must leave by, decided by coax per provider: failing over onto another provider's
        # stream also changes the address, because the route that suits the provider being played is not the one
        # this session tuned on. A row without the key means "keep the route this engine already runs on".
        pairs = [(hsu(x.get("url")), (x.get("socks") or "") if "socks" in x else None)
                 for x in rows if isinstance(x, dict) and x.get("url")]
    except Exception as x:
        log("could not read backup streams (%s)" % x)
        return [src]
    m = XC.search(src)
    if m:
        # A backup on the same host is played with this session's login; its route is keyed by the URL as played,
        # so the rewrite and the route travel together (a key on the URL before the rewrite was never found).
        pairs = [(XC.sub("/%s/%s/%s/" % (mm.group(1), m.group(2), m.group(3)), u, count=1)
                  if (mm := XC.search(u)) and up.urlsplit(u).netloc == up.urlsplit(src).netloc else u, r)
                 for u, r in pairs]
    for u, r in pairs:
        if r is not None:
            ROUTES[u] = r
    urls = [u for u, _ in pairs]
    only = any(isinstance(x, dict) and x.get("only") for x in rows)   # passthrough after the first video: no backups
    # The playing stream first (the engine's position), then coax's order: best first, blocked streams left
    # out. The tuned stream is added at the end only if coax left it out, so it is never forced to the front, and not
    # once it was found DRM: coax may have moved it to a DRM bridge, and a failback would leave that for the DRM again.
    here = globals().get("cur") or src
    out = [here]
    for u in urls:
        if u not in out and XC.sub("/", u) != XC.sub("/", here):
            out.append(u)
    if not only and src not in DRMS and src not in out and not any(XC.sub("/", src) == XC.sub("/", x) for x in out):
        out.append(src)
    return out[:1] + [u for u in out[1:] if u not in AV1]      # a probe cannot tell AV1 from a stream coax can play
if os.environ.get("COAX_NEWSTREAM"):
    # The hub switched this channel to another stream by hand: keep the output clock, start the new stream fresh.
    last = wlast = None
    rseen = None
    seen.clear()
    rpart = None
    rstk = False   # the old stream's stuck flag must not send the new one straight to a backup
    rcur = None    # nor its last failover stream: the hub's choice is what plays
cur = src
pend = bool(os.environ.get("COAX_NEWSTREAM"))   # a hand switch continues the output timeline like a failover
if os.environ.get("COAX_OUT_END"):
    # The hub showed its message meanwhile: the output goes on from the message's end, with a whole segment (the
    # part of one that was sent never reached the player).
    oend = float(os.environ["COAX_OUT_END"])
    pend, rpart, rstk = True, None, False
plost = False   # the pending continuation is over lost video on the same stream, not a new stream
fbad = {}
lpr = -1000000000.0
def mark(u):
    b = fbad.get(u, [0, 0])
    fbad[u] = [mono() + min(60 * 2 ** b[1], 600), b[1] + 1]
    return fbad[u][0] - mono()

BZ = [0]   # HTTP status of the last probe when the provider answered busy (429/503/509), else 0
BZN = {}   # busy answers in a row per backup
PR = [0.0]  # seconds probe() slept between its live-empty retries last time (handoff's budget excludes them)

def via(socks):
    # requests proxies for one route: a SOCKS address, or {} for direct (the same as a stream tuned direct)
    return {"http": "socks5h://%s" % socks, "https": "socks5h://%s" % socks} if socks else {}

def probe(u, socks=None):
    BZ[0] = 0
    PR[0] = 0.0
    try:
        # Through the route this backup will actually use, not the one the current stream is on: a stream that is
        # unreachable from its own exit must not look healthy, and one only reachable from its exit must not look
        # dead. `socks` is "" for direct, None when coax did not say (keep the engine's own route). The request
        # still goes through `s`, so it carries the provider's user agent and the 407 hook like every other fetch;
        # only the proxies are this backup's own, and the master playlist hop below uses the same ones.
        px = {} if socks is None else {"proxies": via(socks) or {"http": None, "https": None, "all": None}}
        # A bridge-backed feed answers a live-but-empty playlist while its tune starts
        # (~2-3s to first segments): one probe would mark a perfectly good preferred
        # feed bad and double its cooldown. Retry live-empty answers briefly.
        t0 = mono()
        for attempt in range(5):
            r = s.get(u, timeout=(2, 3), stream=True, **px)
            t = grab(r, 6, 2000000).decode("utf-8", "replace")
            if "#EXTM3U" not in t:
                return False
            if "#EXT-X-STREAM-INF" in t:
                v = [l.strip() for l in t.splitlines() if l.strip() and (not l.startswith("#"))]
                if not v:
                    return False
                r = s.get(up.urljoin(r.url, v[0]), timeout=(2, 3), stream=True, **px)
                t = grab(r, 6, 2000000).decode("utf-8", "replace")
            if "#EXTINF" in t:
                return "#EXT-X-ENDLIST" not in t
            # Bounded by the clock too: failback probes from the fetch loop, on the playing backup's reserve.
            if "#EXT-X-ENDLIST" in t or attempt == 4 or mono() - t0 > 8:
                return False
            PR[0] += 1
            time.sleep(1)
        return False
    except Exception as e:
        c = getattr(getattr(e, "response", None), "status_code", 0)
        BZ[0] = c if c in BUSY else 0
        return False

def rwait(ra, sent):
    # A provider's Retry-After, at most 30 s. Before the first video of a tune (nothing written yet) at most 10 s,
    # the top of the no-header schedule: a stream that is not up yet (an event before its start) is on screen
    # within 10 s of coming up instead of 30.
    return min(int(ra), 30 if sent else 10)

def cold_empty(empty, sent, first_err, now, window=15.0):
    # A bridge-backed feed answers a live-but-empty playlist while its tune starts (~2-3 s to first segments).
    # Before the first video, keep the steady 1 s poll instead of the 1,2,3... error backoff; only for a short
    # window, so an event not yet on the air is not polled at this cadence forever. Empty playlist is a local
    # parse condition (a 200 with no segments): it carries no Retry-After or HTTP status, so it never overrides
    # those schedules.
    return bool(empty and not sent and first_err is not None and now - first_err < window)

def rejoin(d, n):
    """Where a restarted engine goes on in segment n, the first it has: the offset, or None to leave the rest of it out."""
    global rpart
    part, rpart = rpart, None
    if not part or part[0] != n:
        return 0
    if d[:1] == b"G":
        at = ads().marked(n, part[1] - part[1] % 188)
        return at if at < len(d) else 0
    # fMP4 decodes only from a segment's start. Sent again, the encoder's clock goes on; passed through, the
    # provider's would step back.
    return 0 if TRANSCODE else None

def handoff(why, depth=None, fl=None, failback=False, take=None):
    global stalled, got, cur, media, last, lag, pend, rseen, bad, gap, fst, lsw, lpr, ost, plost, rpart
    fl = not_drm(fl or feeds(), cur, drms())   # every path: a probe cannot tell a DRM playlist from a live one
    if len(fl) < 2:
        if not stalled:
            ost = got
            if cur in AV1:
                log("this feed's failure is not held against it (AV1 video is not supported)")
            elif mono() - PXE[0] < 30:   # as on the failed line: the hub does not charge a switch for it
                log("this feed's failure is not held against it (provider proxy errors)")
            log(why + "; no backup stream on this channel, so staying on this feed")
        stalled = True
        got = mono()
        return
    if stalled and mono() - lpr < 30:
        got = mono()
        return
    lpr = mono()
    i0 = fl.index(cur) if cur in fl else 0
    nxt = None
    if not stalled and not failback:
        # During provider proxy errors the whole line hiccups; the hub then does not hold it against this stream.
        # A failback is not a failure: the stream being left is healthy and stays unmarked, ready again at once
        # if the preferred feed dies (CodeRabbit review, PR #48).
        log("stream %d of %d failed%s; not using it again for %.0fs [ref %s]" % (i0 + 1, len(fl), " (AV1 video is not supported)" if cur in AV1 else " during provider proxy errors" if mono() - PXE[0] < 30 else "", mark(cur), ref(cur)))
    cand = [u for u in fl if u != cur]  # coax lists the channel's streams best first (by score)
    cand = [u for u in cand if fbad.get(u, [0])[0] <= mono()] or sorted(cand, key=lambda u: fbad.get(u, [0])[0])
    busy = False
    spent = 0.0   # probe wall time, excluding probe()'s own live-empty retry sleeps: a bridge feed's cold-start
                  # retries (~4s of our sleeping) must not eat the budget and starve the next candidate (#48 review)
    if take is not None:
        if take not in cand:
            return          # the caller named this feed (failback, already probed): if it is not
                            # eligible now, stay on the playing stream instead of switching elsewhere
        nxt = take          # failback already probed this feed: do not probe it again here
    for u in cand:
        if nxt is not None:
            break
        if spent > 6:
            break
        t0 = mono()
        answered = probe(u, ROUTES.get(u))
        spent += max(0.0, mono() - t0 - PR[0])
        if answered:
            nxt = u
            BZN.pop(u, None)
            break
        BZN[u] = BZN.get(u, 0) + 1 if BZ[0] else 0
        if BZ[0] and BZN[u] <= (10 if cur in AV1 else 3):     # no feed to stay on: asked every 2 s
            # A busy answer (the provider may still count the stream just left) says nothing about the backup:
            # do not mark it bad, try the next one, and if none answers, ask again in a few seconds. A backup
            # that stays busy three rounds running is treated as not answering (normal backoff).
            log("backup stream %d of %d got a busy answer (HTTP %d); not held against it [ref %s]" % (fl.index(u) + 1, len(fl), BZ[0], ref(u)))
            busy = True
            continue
        log("backup stream %d of %d is not answering%s; not trying it again for %.0fs [ref %s]" % (fl.index(u) + 1, len(fl), " during provider proxy errors" if mono() - PXE[0] < 30 else "", mark(u), ref(u)))
    if nxt is None:
        if busy:
            lpr = mono() - (28 if cur in AV1 else 25)   # only busy answers: the next round comes in about 5 s, not 30
        if not stalled:
            ost = got
            log(why + "; no backup stream is answering right now, so staying on this feed")
        if not failback:
            stalled = True   # a failed failback confirmation leaves the healthy backup playing, unstalled,
            got = mono()     # and must not touch got (video really did arrive from the backup just now)
        return
    INPUT.switch()
    log(why + "; switching to stream %d of %d [ref %s]" % (fl.index(nxt) + 1, len(fl), ref(nxt)))
    inc("sw")
    was = stalled
    # A backup on another provider leaves by that provider's own route. Re-point here, before any fetch of the new
    # stream: the old stream is being abandoned in this same moment, so this never puts one provider on two
    # addresses at once, and it is the change that makes failing over actually reach the backup.
    # The comparison is with the route the session really uses now (RT), not with what ROUTES says about the old
    # stream, and the proxies are replaced rather than merged: updating with {} kept the old SOCKS proxy, so a
    # failover onto a direct route went on leaving by the VPN.
    if ROUTES.get(nxt) is not None and ROUTES.get(nxt) != RT[0]:
        socks = ROUTES.get(nxt)
        if socks:
            # As at startup: an inherited HTTP(S)_PROXY/ALL_PROXY is merged in per request and would win over the
            # session's proxies, so a session tuned direct would fetch this backup by that proxy, not its route.
            for _var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                         "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
                os.environ.pop(_var, None)
        s.proxies = via(socks)
        RT[0] = socks
        log("switching route to %s for this stream" % (socks or "direct"))
    cur = nxt
    gap = mono() - ost if was else gap + mono() - got if gap is not None else mono() - got if last is not None else None
    media = None
    last = None
    lag = None
    rseen = rpart = None
    seen.clear()
    bad.clear()
    pend = True
    plost = False
    stalled = False
    got = mono()
    if depth:
        gap = depth
    dq.clear()
    rq.clear()
    fst = lsw = mono()
    save()

def bye():
    global run
    run = 0
    save()
    killall()
    os._exit(0)

def killall():
    # Also called from the stop handler, which runs in the main thread: that thread may hold fql (starting a remuxer),
    # so never wait on it, or the engine hangs until the hub's SIGKILL and its last state goes unsaved.
    if fql.acquire(timeout=0.5):
        try:
            ps = list(fq)
        finally:
            fql.release()
    else:
        ps = list(fq)
    for p in ps:
        try:
            p.kill()
        except Exception:
            pass
def stop(*a):
    # Stopped by the hub (a hand switch, a retune, the viewer leaving): stop the remuxer first so nothing more is fed,
    # then record the output end. The writer saves at most 5 times a second, so without this a hand switch read an
    # output end up to 0.2 s old and the new stream's video stepped back in time at the splice. The end saved is
    # what the writer fed the remuxer; what the remuxer had not sent yet becomes a short forward gap (about 0.25 s
    # offline), never a step back. The handler runs in the main thread, which may already hold the state lock (a
    # handoff saving): never wait for it.
    killall()
    if sl.acquire(timeout=0.5):
        sl.release()
        save(final=True)
    os._exit(0)
for g in (15, 2, 1):
    signal.signal(g, stop)
if rcur:
    cur = hsu(rcur)
AVC = re.compile('CODECS="[^"]*av01')
bw = re.compile("(?<![A-Z-])BANDWIDTH=(\\d+)")
media = None
err = 0
gone_streak = 0
cold_n = 0   # handoffs before this tune's first video; never reset, since after video there are none
e0 = None
gap = xgap
fresh = mono()
lnew = mono()   # last time new segments appeared
got = mono()
ost = got
tgt = 10
lag = None
bad = set()
ids = {}
nid = 0
dead = 0
ph = 0
dq = collections.deque()
rq = collections.deque()
fst = mono()
lsw = -1000000000.0
nsl = 0
Q = collections.deque()
Qs = [0.0]
ql = threading.Lock()
moff = off
qend = oend
qduration = None

def switch_window(segs, depth, target):
    # Count whole segments backwards from this provider's edge. Its timestamps
    # and sequence numbers may be unrelated to the old provider's.
    start = len(segs)
    while start and (segs[start - 1]["d"] or target) <= depth:
        start -= 1
        depth -= segs[start]["d"] or target
    return segs[start:]

def dated_window(segs, queued, target, date):
    # Compare feeds, never wall time. A delayed feed can be live. Search
    # beyond the estimated depth, but never recover over a minute extra.
    if date is None or segs[-1].get("date") is None:
        return None
    edge = segs[-1]["date"] + (segs[-1]["d"] or target)
    remaining = queued + DEADT
    if not -DEADT <= edge - date <= remaining + 0.1:
        return None
    start = len(segs)
    for segment in reversed(segs):
        stamp = segment.get("date")
        if stamp is None:
            break
        duration = segment["d"] or target
        tolerance = min(0.1, duration * 0.05)
        # An inconsistent timeline cannot prove which video was sent.
        if duration <= 0 or abs(stamp + duration - edge) > tolerance:
            return None
        if duration > remaining:
            break
        if stamp >= date - tolerance:
            start -= 1
        remaining -= duration
        edge = stamp
    return segs[start:]

def switch_skip(candidates, queued, target, boundary, first):
    # Allow small EXTINF rounding errors, capped at 100 ms. Never project
    # the probe's clock across a discontinuity.
    if boundary is not None and first is not None:
        for i, segment in enumerate(candidates):
            if segment.get("x") != candidates[0].get("x"):
                break
            duration = segment["d"] or target
            tolerance = min(0.1, duration * 0.05)
            if abs(dif(first, boundary)) <= tolerance:
                return i
            first += duration
        else:
            if candidates and abs(dif(first, boundary)) <= tolerance:
                return len(candidates)
    # No shared boundary. Replace only whole segments from the unsent queue.
    return len(candidates) - len(switch_window(candidates, queued, target))

def join(segs):
    global dep
    n = max(1, min(max(3, int(-(-60 // max(tgt, 1)))), len(segs)))
    dep = n * tgt
    return segs[-n:]

def clcap():
    dp = dep or 3 * tgt
    return max(min(CL, dp * 2 / 3), dp - 2 * tgt)

STALL_MIN = 12.0   # two 6 s segments: a playlist that starts with 2 s segments may still publish every 6 to 10 s

def cushlim():
    dp = dep or 3 * tgt
    return max(min(3 * tgt, dp - min(CL + xb, clcap())), 2 * tgt, STALL_MIN)

def watch():
    global xb, pk, lj
    if not chid.isdigit():
        return
    e = os.environ.get
    w = requests.Session()
    base = cdvr
    if not base:
        log("viewer buffer: off (no Channels DVR address in coax Settings)")
        return
    dev = None
    num = None
    tmap = -1000000000.0
    seen = None
    t0 = mono()
    fails = 0
    said = set()
    tj = -1000000000.0
    jerr = set()
    jfail = False
    og = None
    jt = None
    try:
        os.makedirs("/data/cache", exist_ok=True)
        JF = "/data/cache" if os.access("/data/cache", os.W_OK) else "/tmp"
    except Exception:
        JF = "/tmp"
    JF += "/hlsloop-jobs-%s.json" % chid
    try:
        for f_ in os.listdir(os.path.dirname(JF)):
            p_ = os.path.join(os.path.dirname(JF), f_)
            if f_.startswith(("hlsloop-jobs-", "tsloop-jobs-")) and time.time() - os.path.getmtime(p_) > 86400:
                os.remove(p_)
    except Exception:
        pass

    def say(k, m):
        if k not in said:
            said.add(k)
            log("viewer buffer: " + m)

    def ext(rj):
        nonlocal og, jfail
        jw = requests.Session()
        try:
            with ql:
                rv = min(Qs[0] + max(wlead, 0.0), rtgt() + tgt)
            ad = min(int(rv + PM), 180)
            now_ = time.time()
            if og is None or rj - set(og):     # new here: another engine can have extended it
                og = dict(jobs_load(os.path.dirname(JF)), **(og or {}))

            def wog():
                nonlocal og
                og = {a: b for a, b in og.items() if time.time() - b[1] < 86400}
                tf = JF + ".%d.tmp" % os.getpid()
                with open(tf, "w") as f:
                    json.dump(og, f)
                os.replace(tf, JF)
            for jb in jw.get(base + "/dvr/jobs", timeout=5).json() or []:
                jid = str(jb.get("ID") or "")
                if jid not in rj:
                    continue
                t1 = float(jb.get("Time") or 0)
                du = float(jb.get("Duration") or 0)
                if jid not in og:
                    og[jid] = [du, now_]
                    wog()
                nd = int(og[jid][0] + ad)
                if now_ < t1 + du - 30 and nd > du + 10:
                    try:
                        jb["Duration"] = nd
                        jw.put(base + "/dvr/jobs/" + up.quote(jid), json=jb, timeout=5).raise_for_status()
                        log("recording: %s on ch %s extended by %ds on top of its own padding (%ds for this stream running behind, %ds for the provider running behind the broadcast)" % (jb.get("Name") or jid, jb.get("Channel") or num, nd - int(og[jid][0]), int(rv), int(PM)))
                    except Exception as x:
                        if jid not in jerr:
                            jerr.add(jid)
                            log("recording: could not extend %s (%s)" % (jb.get("Name") or jid, str(x)[:80]))
            jfail = False
        except Exception as x:
            if not jfail:
                jfail = True
                log("recording: could not check or extend recordings (%s); will keep trying quietly" % str(x)[:80])
    recd = None
    try:
        uids = [str(iapi("/internal/channels/%d" % int(chid))["uuid"])]
    except Exception as x:
        say("db", "off (could not read this channel from coax: %s)" % x)
        return

    maps = {}   # channel uuid -> its (Channels DVR source, number): viewers of another channel can read this stream too

    def nm(l):
        x = re.sub("\\\"[^\\\"]*\\\"", "", l)
        return x.split(",", 1)[1].strip() if "," in x else ""
    while run:
        try:
            try:
                ch = iapi("/internal/channels/%d" % int(chid))
                now_for = [str(u) for u in [ch["uuid"]] + (ch.get("shared") or [])]
            except Exception as x:
                now_for = uids
                say("who", "could not ask coax which channels this stream is for (%s); keeping the last answer" % str(x)[:80])
            if now_for != uids:
                uids, tmap = now_for, -1000000000.0
            if mono() - tmap > 300:
                tmap = mono()
                num = dev = None
                maps = {}
                st = w.get(base + "/settings", timeout=5).json()
                for k, v in st.items():
                    mm = re.fullmatch("m3u\\.src\\.(.+)\\.url", k)
                    if not mm or "/output/m3u" not in str(v):
                        continue
                    t = w.get(v, timeout=20).text.splitlines()
                    ent = [(nm(t[i]), t[i + 1].strip()) for i in range(len(t) - 1) if t[i].startswith("#EXTINF")]
                    hit = {u: i for u in uids if u not in maps for i, (n, x) in enumerate(ent) if u in x}
                    if not hit:
                        continue
                    d = "M3U-" + mm.group(1)
                    for tr in range(6):
                        cl = w.get(base + "/devices/%s/channels" % d, timeout=10).json()
                        if len(cl) == len(ent) and all((str(c.get("GuideName", "")).strip() == n for c, (n, x) in zip(cl, ent))):
                            break
                        if tr == 0:
                            log("viewer buffer: Channels DVR source %s is out of date, refreshing it" % d)
                            w.post(base + "/providers/m3u/sources/%s/refresh" % up.quote(mm.group(1)), timeout=30)
                        time.sleep(1)
                    else:
                        say("drift" + d, "Channels DVR source %s still does not match the playlist after a refresh" % d)
                        continue
                    for u, i in hit.items():
                        maps[u] = (d, str(cl[i]["GuideNumber"]))
                        dev, num = maps.get(uids[0]) or maps[u]     # now: a source after this one can fail
                        say("map" + d + maps[u][1], "this stream is Channels DVR %s ch %s" % maps[u])
                    if len(maps) == len(uids):
                        break
                if num is None:
                    say("nomap", "off for now (this channel is not in a Channels DVR source that matches the playlist)")
            if num is None:
                time.sleep(30)
                continue
            k = nk = 0   # viewers behind the stream; nk: those of the other channels past each one's first, which joined in coax
            also = False
            nr = 0
            rj = set()
            act = w.get(base + "/dvr/activity", timeout=3).json()
            for x in act.get("streams") or []:
                tu = x.get("tuner") or {}
                on = (tu.get("device_id"), str(tu.get("channel")))
                if on == (dev, num):
                    k = max(k, int(tu.get("readers") or 1))
                elif on in maps.values():
                    nk += max(int(tu.get("readers") or 1) - 1, 0)
                    also = True
            for x in act.get("recordings") or []:
                tu = x.get("tuner") or {}
                if (tu.get("device_id"), str(tu.get("channel"))) in maps.values() and x.get("state") == "recording":
                    nr += 1
                    rj.add(str(x.get("job_id") or ""))
            rj.discard("")
            if bool(nr) != recd:
                recd = bool(nr)
                log("recording: Channels DVR is %srecording this channel" % ("" if recd else "not "))   # the hub reads it
            if rj and mono() - tj > 30 and (not (jt and jt.is_alive())):
                tj = mono()
                jt = threading.Thread(target=ext, args=(set(rj),), daemon=True)
                jt.start()
            if also:
                k = max(k, 1) + nk
            if k or nr:
                seen = mono()
            elif seen is None and mono() - t0 > 90:
                say("unseen", "waiting (ch %s not playing in Channels DVR yet)" % num)
                time.sleep(30)
                continue
            if k and k > pk:
                room = max(clcap() - CL - xb, 0.0)
                add = min(JB * (k - pk), room)
                xb += add
                lj = mono()
                log("viewer buffer: %d viewers on Channels DVR ch %s, sent the new viewer a %.0fs head start (lead now %.0fs, reserve %.0fs)" % (k, num, add, CL + xb, (dep or 3 * tgt) - CL - xb) + ("" if add >= JB * (k - pk) else ", reserve at its floor"))
            if k:
                pk = k
            dp = dep or 3 * tgt
            if xb > JB and mono() - lj > 120 and (dp - CL - xb < RF):
                xb = max(JB, xb - 0.02)
                if xb == JB or dp - CL - xb >= RF:
                    log("viewer buffer: reserve rebuilt to %.0fs" % (dp - CL - xb))
            fails = 0
        except Exception as x:
            fails += 1
            if fails == 3:
                log("viewer buffer: Channels DVR not reachable (%s); checking again less often" % str(x)[:80])
            if not base and mono() - t0 > 120:
                time.sleep(28)
            elif fails >= 3:
                time.sleep(min(5 * (fails - 2), 30))   # a hung DVR is not polled every 2 s
        time.sleep(2)

def stat():
    low = False
    t0 = mono()
    while run:
        time.sleep(5)
        try:
            with ql:
                qs = Qs[0]
            dp = dep or 3 * tgt
            if ns and (not low) and (qs < 2):
                low = True
                log("reserve: empty, video now arrives only as fast as the provider publishes it")
            elif low and qs >= dp / 2:
                low = False
                log("reserve: refilled to %.0fs" % qs)
            if mono() - t0 >= 600:
                t0 = mono()
                with CK:
                    c = dict(CNT)
                    CNT.clear()
                log("status: %s stream, reserve %.0fs, client lead %.1fs, extra lead for shared viewers %.0fs, viewers %d; last 10 min: %d playlist retries, %d catch-ups, %d switches, %.0fs keepalive%s" % ("main" if cur == src else "backup", qs, wlead, xb, pk, c.get("pe", 0), c.get("cu", 0), c.get("sw", 0), c.get("ka", 0), FEED.health() if FEED else ""))
        except Exception:
            pass

def tix(d):
    # Byte offset to the newest video timestamp sent so far, from the segment's first video timestamp (pacing), and
    # that first video timestamp (for the output end of a part of a segment, see partend).
    out = []
    b = None
    m = 0.0
    for i in range(0, len(d) - 187, 188):
        p = d[i:i + 188]
        if p[0] != 71 or not p[1] & 64:
            continue
        af = p[3] >> 4 & 3
        if af == 2:
            continue
        o = 5 + p[4] if af == 3 else 4
        if o + 14 <= 188 and p[o:o + 3] == bytes([0, 0, 1]) and (224 <= p[o + 3] <= 239) and p[o + 7] & 128:
            q = p[o + 9:o + 14]
            t = ((q[0] >> 1 & 7) << 30 | q[1] << 22 | q[2] >> 1 << 15 | q[3] << 7 | q[4] >> 1) / 90000.0
            if b is None:
                b = t
            m = max(m, (t - b + WR / 2) % WR - WR / 2)
            out.append((i, m))
    return out, b

def partend(it, x):
    # Output end after the first x bytes of a queued segment: its start as pts0() read it (it[4], the earlier of its
    # audio and video), plus the video's lead over that start, plus the video sent. The index counts from the first
    # video timestamp, so without the lead a part of a segment ended early by the audio's head start (about 0.05 s)
    # and a hand switch stepped the new stream's video back in time.
    if not it[6]:
        return it[4] + off + it[2] * x / max(len(it[1]), 1)
    return it[4] + off + (dif(it[7], it[4]) if it[7] is not None else 0.0) + tpos(it[6], x, it[2])

def tpos(ix, x, dur):
    if x >= ix[-1][0] if ix else True:
        return dur if not ix or x >= ix[-1][0] + 188 else min(ix[-1][1], dur)
    lo, hi = (0, len(ix) - 1)
    while lo < hi:
        md = (lo + hi + 1) // 2
        if ix[md][0] <= x:
            lo = md
        else:
            hi = md - 1
    return min(ix[lo][1], dur) if ix[lo][0] <= x else 0.0

FMTU = [None]
ADAPT = None if TRANSCODE else os.environ.get("COAX_ADAPT")   # the preset for a stream in a format players cannot decode

def ads():
    if MARKS[0] != cur:
        MARKS[:] = [cur, admarks.Marks(observe=marker), None]
    return MARKS[1]

def adplaylist(L, segs):
    try:
        ads().playlist(L, [{"n": q["n"], "d": q["d"] or tgt} for q in segs])
    except Exception as x:
        if MARKS[2] != str(x):      # said once, not for each playlist
            MARKS[2] = str(x)
            log("could not read the ad tags of this playlist (%s)" % x)

def admark(d, n):
    """The segment with the pictures of announced ads marked for coax's players."""
    try:
        if TRANSCODE:
            ads().scan(d)
            return d
        return ads().put(bytes(d), n)
    except Exception as x:
        if MARKS[2] != str(x):
            MARKS[2] = str(x)
            log("could not mark the ads of segment %d (%s)" % (n, x))
        return d

LOOK = [None, None]     # the stream looked at, and its unusual.Look until that knows

def adapt(d):
    """Before a stream's first bytes are passed on."""
    global wlast, wpart
    if LOOK[0] != cur:
        LOOK[:] = [cur, unusual.Look() if ADAPT or NO_AV1 else None]
    if LOOK[1]:
        try:
            what = LOOK[1].see(d)
        except Exception as x:
            log("could not read the stream's program table (%s); passing it through" % x)
            what = ""
        if what is not None:
            LOOK[1] = None
        if what == "AV1":
            if NO_AV1:
                AV1.add(cur)
                raise unusual.Unsupported("AV1 video is not supported")
        elif what and ADAPT and not SV[0]:
            killall()
            if last is None:
                wlast = wpart = None    # the stream before a failover: the backup counts its segments on its own
            save()
            unusual.restart(what, ADAPT, log, list(fq), AV1, RT[0])

def fmtnote(u, d, dur):
    # Describe the first segment of each stream played, for the Status card's "From provider" line.
    if u == FMTU[0]:
        return
    FMTU[0] = u

    def go():
        try:
            import fmtprobe
            f = fmtprobe.describe(FF, bytes(d), dur)
            if f:
                log("provider format: " + json.dumps(f, ensure_ascii=False))
        except Exception as x:
            log("could not read the provider format (%s)" % x)
    threading.Thread(target=go, daemon=True).start()

def enq(it):
    with ql:
        Q.append((it, INPUT.revision))
        Qs[0] += it[2] if it[0] == "seg" else 0

def writer():
    global wlast, wpart, oend, off, wlead, wb, tout, written_end, written_date
    takeover = False
    lead = wlead
    reserve = inputclock.HlsReserve(log)
    t = mono()
    cpr = None
    cpt = mono()
    cbv = None
    cbt = mono()
    sv = 0.0
    while run:
        try:
            now = mono()
            wb = now
            lead = max(lead - (now - t), 0.0)
            t = now
            wlead = lead
            if ff is not None and ff.poll() is not None:
                remux("remuxer exited")
                time.sleep(1)
                continue
            with ql:
                it, revision = Q[0] if Q else (None, None)
                qs = Qs[0]
                if TRANSCODE:
                    RQ.append((now, qs))
                if it is None:
                    Qs[0] = 0.0
            # A short depletion and refill can both fall between stat() polls.
            if ns:
                if not SEGSTORE:
                    INPUT.reserve(now, qs if it is not None else 0.0, lead)
                reserve.observe(qs if it is not None else 0.0, lead, dep or 3 * tgt)
            if it is None:
                time.sleep(0.05)
                continue
            if SEGSTORE and it[0] == "seg":
                # HLS serving: the segment is on disk since it was fetched; here it joins the served window, at
                # real-time pace. What waits in the queue is the reserve, as for MPEG-TS output, so the reserve
                # figure and every rule that reads it (ended playlist, no new video, slow feed) mean the same.
                if lead >= store_lead():
                    time.sleep(0.02)
                    continue
                with ql:
                    Q.popleft()
                    Qs[0] -= it[2]
                if store_publish(it[3]) is not None:    # not served (its write failed): the window did not advance
                    written_date = it[8] + it[2] if it[8] is not None else None
                    lead += it[2]
                wlast = it[3]
                wpart = None
                save()
                continue
            if it[0] != "seg":
                with ql:
                    Q.popleft()
                if it[0] == "remux":
                    if len(it) > 4 and it[4] == "new":
                        AQ.update(ever=False, n=0, next=0.0)   # a new stream: the silent-audio guard judges it on its own
                        if FEED:
                            takeover = SV[0]   # a fresh engine (hand switch) has no encoder to drain
                            FEED.reset()   # and its audio tracks and clock are read afresh
                    if it[3] is not None:
                        off = it[3]
                    if TRANSCODE:
                        RP[0] = it[1]
                        RP[1] = mono()
                        SWP[0] = True
                    else:
                        remux(it[1], late_audio=len(it) > 4 and it[4] == "late_audio")
                else:
                    if VIEWER:
                        INIT[0] = it[1]
                    put(it[1])
                continue
            dp = rtgt()
            cb = max(CL, 255868 * it[2] / max(len(it[1]), 1) + 0.5)
            cbv = cb if cbv is None else min(cb, cbv + 0.02 * (now - cbt))
            cbt = now
            cl = min(max(cbv, TC_LEAD if TRANSCODE else 0.0) + xb, clcap())
            with ql:
                rmx = any((x[0] == "remux" for x, _ in list(Q)[1:5]))
            if rmx and qs > 4.0:
                cl = max(cl, min(4.0, clcap()))
            if cpr is not None and cl < cpr:
                cl = max(cl, cpr - 0.1 * (now - cpt))
            cpr = cl
            cpt = now
            if lead >= cl and (qs <= dp - cl + tgt or (TRANSCODE and lead >= cl)) and (not (TRANSCODE and qs > 2 and (mono() - OWT[0] > 0.7) and (lead < clcap()))):
                time.sleep(0.02)
                continue
            if TRANSCODE and mono() - fst > 90:
                dp_ = dep or 3 * tgt
                rstep(now, qs, dp_ * 0.5, dp_ * 0.75, 1.5 * tgt)
            d = it[1]
            if it[6] is None:
                it[6], it[7] = tix(d)
            k = min(65424, max(len(d) // 100 // 188 * 188, 188), len(d) - it[5])
            e = it[5] + k
            cd = (it[2] if e >= len(d) else tpos(it[6], e, it[2])) - tpos(it[6], it[5], it[2]) if it[6] else it[2] * k / max(len(d), 1)
            queued = cd = max(cd, 0.0)
            sent = True
            if VIEWER:
                qstep(now)
            if RP[0]:
                k_ = kfo(d, it[5], e) if now - RP[1] < 10 else it[5]
                if VIEWER and FEED.bypass:
                    k_ = None if it[5] else 0   # fMP4: an encoder can only start with a segment, after its init
                if k_ is not None:
                    if FEED:
                        FEED.learn(d)   # the new encoder is built for the audio this stream really has
                    if k_ > it[5]:
                        # Only bytes sent to an encoder earn output time. A
                        # switch consumes the prefix from the queue either way.
                        cp_ = max(tpos(it[6], k_, it[2]) - tpos(it[6], it[5], it[2]) if it[6] else it[2] * (k_ - it[5]) / max(len(d), 1), 0.0)
                        cd = max(cd - cp_, 0.0)
                        if not SWP[0]:
                            put(d[it[5]:k_], revision)
                            lead += cp_ * SPA
                            tout += cp_ * SPA
                    w_ = RP[0]
                    av_ = avlead(d, k_) if now - RP[1] < 10 else 0.0
                    q_ = pests(d[k_:k_ + 188])
                    o_ = eofs(q_[1], av_) if q_ and 224 <= q_[0] <= 239 and (not SWP[0]) else None
                    SWP[0] = False
                    if o_ is not None and abs(o_ - (tout + 1.4 - av_)) > 3:
                        o_ = None
                    if o_ is not None:
                        tout = o_ + av_ - 1.4
                        remux(w_, o_)
                    elif takeover:
                        # Anchor the earliest track here. Subtracting the new
                        # feed's audio lead would overlap the previous feed.
                        start = takeover_time(tout, AOUT[0][0])
                        remux(w_, start + 1.4)
                        tout = start + av_   # saved time follows the first picture
                        takeover = False
                    else:
                        ADJ[0] = av_
                        remux(w_)
                    if VIEWER and FEED.bypass:
                        put(INIT[0])
                    put(d[k_:e], revision)
                elif SWP[0]:
                    sent = False
                    cd = 0.0
                else:
                    put(d[it[5]:e], revision)
            else:
                put(d[it[5]:e], revision)
            if sent:
                written_end = it[7] + it[2] if it[7] is not None else None
                written_date = it[8] + it[2] if it[8] is not None else None
            it[5] += k
            wpart = [it[3], it[5]]
            lead += cd * SPA
            tout += cd * SPA
            with ql:
                Qs[0] -= queued
            if it[4] is not None and it[5] < len(d):
                # Output end so far, part of a segment included: a hand switch continues the timeline from here.
                oend = partend(it, it[5])
            if it[5] >= len(d):
                with ql:
                    Q.popleft()
                wlast = it[3]
                wpart = None
                if it[4] is not None:
                    oend = it[4] + off + it[2]
            if wpart is None or now - sv > 0.2:   # at each segment end, else at most 5 times a second
                save()
                sv = now
        except Exception as e:
            log("writer error (%s)" % e)
            time.sleep(1)
try:
    j_ = XJ
    if not j_:
        with open(st) as state_file:
            j_ = json.load(state_file)
    if time.time() - j_["t"] < RSW and (j_.get("src") == src or RST):
        tout = float(j_.get("to", 0.0))
        if VIEWER and j_.get("copy") and oend is not None:
            tout = oend - 1.4   # a limit set while it passed through: the encoder goes on where the provider's own clock was
except Exception:
    pass
if os.environ.get("COAX_OUT_END"):
    tout = oend - 1.4
if VIEWER:
    quality.listen(NEWLIM)
# The first heartbeat writes state. Restore the output clock and initialize the queue first.
threading.Thread(target=beat, daemon=True).start()
remux()
threading.Thread(target=pump, daemon=True).start()
threading.Thread(target=writer, daemon=True).start()
threading.Thread(target=watch, daemon=True).start()
threading.Thread(target=stat, daemon=True).start()
if rstk:
    handoff("the previous process got stuck reading this feed")
while not gone():
    rb = mono()
    if cur in AV1:
        # Never opened again: on a line for one connection that would keep the backup from being reached.
        handoff("AV1 video is not supported")
        if stalled:
            rb = mono() + 2
            time.sleep(2)
        continue
    try:
        r = s.get(media or cur, timeout=(5, 10), stream=True)
        L = [x.strip() for x in grab(r, 30, 2000000).decode("utf-8", "replace").splitlines() if x.strip()]
        if not L or not L[0].startswith("#EXTM3U"):
            raise ValueError("response is not an m3u8 playlist")
        v = [(int(m.group(1)) if (m := bw.search(x)) else 0, L[i + 1]) for i, x in enumerate(L[:-1]) if x.startswith("#EXT-X-STREAM-INF")]
        if NO_AV1:
            v = [(b, u) for b, u in v if not any(L[i + 1] == u and AVC.search(x) for i, x in enumerate(L[:-1]))] or v
        if v:
            MH[0] += 1
            if MH[0] > 3:   # a master playlist that never leads to a media playlist
                MH[0] = 0
                media = None
                raise ValueError("master playlist does not lead to a media playlist")
            media = up.urljoin(r.url, max(v)[1])
            store_brk[1] = None   # maybe a new session at the source, with its own count of breaks
            store_mst[0] = (cur, [x for x in L if x.startswith("#EXT-X-MEDIA:")][:200], r.url)
            continue
        MH[0] = 0
        if "#EXT-X-ENDLIST" in L:
            ph += 1
            if PHG[0] is None:
                PHG[0] = mono()
            # An ended playlist is often a passing provider hiccup (it follows proxy errors), not an offline slate.
            # Stay on this stream while the reserve covers it. Call it an offline placeholder (which blocks the
            # stream) only when it has lasted a full minute; a shorter one only moves playback, it blocks nothing.
            held = mono() - PHG[0]
            if not stalled and Qs[0] + max(wlead, 0.0) > 15:
                if not PHG[1]:
                    PHG[1] = True
                    log("provider sent an ended playlist; staying on this stream while the reserve lasts (%.0fs)" % Qs[0])
                rb = mono() + 2
                time.sleep(2)
                continue
            c0 = cur
            if held >= 60 and mono() - PXE[0] >= 30:   # not while the provider is still answering proxy errors
                handoff("provider is serving an offline placeholder")
            else:
                handoff("provider sent an ended playlist and the reserve ran low")
            if cur != c0:   # switched: the next stream starts its own minute. Still here: keep counting.
                PHG[0] = None
                PHG[1] = False
            z = 5 if stalled else 0
            rb = mono() + z
            time.sleep(z)
            continue
        PHG[0] = None
        PHG[1] = False
        if media is None:
            store_brk[1] = None
            store_mst[0] = (cur, [], r.url)     # no master playlist, so no separate tracks: said, or a player waits for them
        media = r.url
        seq = 0
        brk = 0
        hasseq = False
        tgt = 10
        segs = []
        key = None
        mp = None
        br = None
        pe = {}
        dur = 0.0
        px = ""
        program_date = None
        for x in L:
            pkey, px = px.startswith("#EXT-X-KEY:"), x
            if x.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                seq = int(x[22:])
                hasseq = True
            elif re.fullmatch("#EXT-X-DISCONTINUITY-SEQUENCE:[0-9]{1,12}", x):
                brk += int(x[30:])
            elif x == "#EXT-X-DISCONTINUITY":
                brk += 1
                program_date = None
            elif x.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                try:
                    stamp = datetime.fromisoformat(x.split(":", 1)[1].strip())
                    program_date = stamp.timestamp() if stamp.tzinfo else None
                except (ValueError, OverflowError, OSError):
                    program_date = None
            elif x.startswith("#EXT-X-TARGETDURATION:"):
                tgt = max(float(x[22:]), 1)
            elif x.startswith("#EXT-X-KEY:"):
                a = attrs(x)
                k = None if a.get("METHOD", "NONE") == "NONE" else (a.get("METHOD"), up.urljoin(r.url, a.get("URI", "")), a.get("IV"), a.get("KEYFORMAT") or "")
                key = keypick(key, k, pkey)
            elif x.startswith("#EXT-X-MAP:"):
                mp = up.urljoin(r.url, attrs(x)["URI"])
            elif x.startswith("#EXT-X-BYTERANGE:"):
                br = x[17:]
            elif x.startswith("#EXTINF:"):
                try:
                    dur = float(x[8:].split(",")[0])
                except ValueError:
                    dur = 0.0
            elif not x.startswith("#"):
                u = up.urljoin(r.url, x)
                pth = up.urlsplit(u).path
                b = None
                if br:
                    ln, _, of = br.partition("@")
                    ln = int(ln)
                    of = int(of) if of else pe.get(pth, 0)
                    pe[pth] = of + ln
                    b = (ln, of)
                segs.append(dict(n=seq, s=seq, u=u, p=pth + ("@%d" % b[1] if b else ""), k=key, m=mp, b=b, d=dur, x=brk, date=program_date))
                if program_date is not None:
                    program_date = program_date + dur if dur > 0 else None
                seq += 1
                br = None
                dur = 0.0
        if not segs:
            raise ValueError("empty playlist")
        dk = drm_key(segs)
        if dk:
            # FairPlay, Widevine, PlayReady and SAMPLE-AES need a license coax does not have: what it would send is noise.
            if cur not in drms():
                log("stream is DRM-protected (%s%s), which coax cannot decrypt [ref %s]" % (dk[0], ", " + dk[3] if dk[3] else "", ref(cur)))
            DRMS[cur] = mono()
            c0 = cur
            # Not the DRM-protected wording: the hub reads that one as the drm problem.
            handoff("this feed needs a DRM license")
            z = 5 if cur == c0 else 0
            rb = mono() + z
            time.sleep(z)
            continue
        if not hasseq:
            for q in segs:
                if q["p"] not in ids:
                    ids[q["p"]] = nid
                    nid += 1
                q["n"] = ids[q["p"]]
            if len(ids) > 300:
                ids = {k: v for k, v in ids.items() if v > nid - 100}
            if rseen:
                last = max([q["n"] for q in segs if q["p"] in rseen], default=None)
        rseen = None
        adplaylist(L, segs)
        if not any(x.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:") for x in L):
            store_brk[1] = None
        store_up[0] = tuple((q["n"], q["d"] or tgt) for q in segs)
        err = 0
        e0 = None
        dead = 0
        w = min(max(tgt / 2, 1), 5)
        depth = None
        if last is None:
            depth = manual_depth(switch_state, time.time(), tgt) if switch_state and not ns else None
            if depth is not None:
                queued = manual_depth(dict(switch_state, input_age=None), time.time(), tgt)
                new = dated_window(segs, queued, tgt, switch_state.get("written_date"))
                if new is None:
                    # Probe the newest when even that segment may overlap.
                    new = switch_window(segs, depth, tgt) or segs[-1:]
                else:
                    # An empty dated window waits for the next publication.
                    depth = None
            else:
                new = join(segs) if gap is None else segs[-max(1, min(len(segs), int(-(-gap // max(tgt, 1))))):]
            lag = None
        elif segs[-1]["n"] < last:
            if not {q["p"].rsplit("/", 1)[-1] for q in segs} & {x.rsplit("/", 1)[-1] for x in seen} or last - segs[-1]["n"] > 50 or (lag is not None and mono() - lag > 4 * tgt):
                log("provider restarted the channel, rejoining at the live edge")
                ads().anew()
                adplaylist(L, segs)
                store_brk[1] = None
                bad.clear()
                k_ = [i for i, q in enumerate(segs) if q["p"] in seen]
                new = segs[k_[-1] + 1:] if k_ else segs[-max(2, min(len(segs), int(-(-(mono() - got) // max(tgt, 1))))):]
                lag = None
                pend = True
                plost = False
                last = last if new else segs[-1]["n"]
            else:
                if lag is None:
                    lag = mono()
                    log("edge server is behind, waiting for it to catch up")
                new = []
                media = None
                w = 1
        else:
            new = [q for q in segs if q["n"] > last]
            lag = None
            gap = None
            if new and hasseq and new[0]["n"] > last + 1:
                # Segments left the playlist before they could be fetched (a long outage): that video is gone.
                # Continue the output timeline across the hole, as a switch does, instead of a frozen picture.
                log("lost %d segments that left the provider playlist; keeping timestamps continuous" % (new[0]["n"] - last - 1))
                pend = True
                plost = True
        store_breaks(segs, new, cur)
        lim = max(cushlim(), DEADT)
        since = mono() - lnew
        if new:
            fresh = mono()
            lnew = fresh
            # Logged only when it mattered: a long gap that used up over half the reserve or left it under 15 s.
            # A shorter gap is routine provider jitter that the reserve hides completely.
            left = Qs[0] + max(wlead, 0.0)
            if last is not None and since > max(3 * tgt, 15) and (since > 0.5 * (left + since) or left < 15):
                log("playlist stale %ds before new video arrived; reserve down to %ds" % (since, left))
        if mono() - got > lim or (mono() - got > cushlim() and Qs[0] + max(wlead, 0.0) < 10.0):
            handoff("no new video for %ds" % (mono() - got))
            if not stalled:
                continue
        elif not new and mono() - fresh > 0.6 * cushlim():
            media = None   # re-resolve the playlist; a short gap is routine, so it is logged above only if long
            fresh = mono()
            continue
        if not new and mono() - fresh > 0.8 * tgt:
            w = min(w, max(tgt / 10, 0.5))
        bat = sum((q["d"] or tgt) for q in new)
        if Qs[0] > QMAX:
            INPUT.pause()
            # The writer is not keeping up (a wedged encoder or a stalled DVR socket): stop fetching more segments
            # instead of growing the queue without bound at stream bitrate. Playback speed resumes as the queue drains.
            if QMAX not in warned:
                warned.add(QMAX)
                log("playback is behind what has been fetched (more than %.0fs queued); reading it at playback speed" % QMAX)
            while Qs[0] > QMAX - 5 and (not gone()):
                rb = mono()   # the pause is deliberate: keep the pump's stuck-fetch watchdog from firing on it
                time.sleep(0.2)
            if gone():
                continue
        if last is not None and len(new) > 1 and bat > since + 2 * tgt:
            # Two or three segments at a refresh are normal with short segments, and a stall's backlog is logged
            # as the stall. Only video arriving well ahead of the time since the last new segment is a burst.
            log("catching up %d segments: the provider sent %.0fs of video at once after %.0fs" % (len(new), bat, since))
            inc("cu")
        skip = 0
        for index, q in enumerate(new):
            n = q["n"]
            if index < skip:
                last = n
                seen.append(q["p"])
                continue
            d = None
            rb = mono()
            for t in range(2):
                try:
                    d = fetch(q)
                    break
                except Exception as e:
                    d = None
                    if getattr(getattr(e, "response", None), "status_code", 0) == 410:
                        if not stalled and not gone_streak:
                            raise  # first 410 goes straight to handoff
                        log("segment %d: HTTP 410 Gone" % n)
                        break  # no media since handoff: keep the normal missing-segment skip path
                    log("segment %d: %s" % (n, provider_error.detail(e)))
                    if getattr(getattr(e, "response", None), "status_code", 0) in BUSY:
                        rb = mono() + 2
                        time.sleep(2)
            if depth is not None and not index:
                boundary = switch_state.get("written_end")
                first = tix(d)[1] if d and boundary is not None else None
                skip = switch_skip(new, queued, tgt, boundary, first)
                if skip:
                    # Record even a fully overlapping playlist. The ordinary
                    # stale-feed timer still runs while we wait for publication.
                    last = n
                    seen.append(q["p"])
                    continue
            if d is None:
                if n in bad and sum((o["n"] > n for o in new)) >= 2:
                    log("skipped segment %d" % n)
                    last = n
                    pend = True   # its video is gone: continue the output timeline across the hole
                    plost = True
                    continue
                bad.add(n)
                media = None
                w = 1
                break
            if q["m"] != cmap:
                # Fetch the new init first: only once it is in hand (and stored, in store
                # mode) does the old timeline go — a failed fetch keeps the last good window.
                # Through grab() (overall deadline, always closed), as for key downloads.
                i_content = grab(s.get(q["m"], timeout=(3, 5), stream=True), 30)
                adapt(i_content)
                if cmap is not None:
                    enq(["remux", "new init segment", 0, None])
                    sig = None
                    store_reinit(i_content)   # store the new init, then retire the old window
                else:
                    store_init_put(i_content)
                enq(["init", i_content, 0])
                cmap = q["m"]
            d = admark(d, n)
            p0 = pts0(d)
            if PSK is not None and 3 < abs(PSK) < WR - 60:
                nsk += 1
                if nsk == 1:
                    log("audio and video are %.1fs apart in this feed; %s" % (PSK, "holding it back" if qend is not None else "passing it through (nothing playing yet)"))
                if nsk >= 2 and mono() - lpr >= 30:
                    handoff("audio and video are %.0fs apart in this feed" % abs(PSK))
                    if not stalled:
                        nsk = 0
                        break
                if nsk * (q["d"] or tgt) < (30 if qend is not None else 0.1):
                    last = n
                    bad.discard(n)
                    seen.append(q["p"])
                    continue
            elif nsk:
                nsk = 0
                pend = True
                log("audio and video back in step; rejoining smoothly")
            if not pend and not SEGSTORE and not TRANSCODE and clock_reset(q, p0, qend, moff, qduration):
                # Passthrough copies timestamps. Restart at the preceding segment's end before
                # ffmpeg clamps a backwards jump to one tick per frame and loses the ad clock.
                moff = qend - p0
                enq(["remux", "continuing across an HLS timestamp reset (offset %.3fs)" % moff, 0, moff]
                    + (["late_audio"] if PSK is None else []))
                sig = None
            if pend and p0 is not None:
                pend = False
                lost, plost = plost, False
                if qend is not None:
                    moff = qend - p0
                    enq(["remux", ("keeping timestamps continuous across lost video (offset %.1fs)" if lost else "continuing on the new stream timeline seamlessly (offset %.1fs)") % moff, 0, moff] + ([] if lost else ["new"]))
                    sig = None
                    cmap = None
            g = tsig(d)
            if g and FEED:
                # Transcoding: the audio feeder takes any change in the provider's audio tracks without a restart;
                # only a change in the video stream needs a new encoder.
                g = tuple(e for e in g if e[0] in (1, 2, 27, 36)) or None
            if g and sig and (g != sig):
                enq(["remux", "stream layout changed", 0, None])
                cmap = None
            if g:
                sig = g
            o = rejoin(d, n)
            if o is None:
                last = wlast = n
                bad.discard(n)
                seen.append(q["p"])
                continue
            adapt(d)
            store_fetched(q, cur)
            store_hold(n, q["d"] or tgt, d, cur, q["x"])   # before it is queued: the writer serves it from the store
            INPUT.accepted(mono(), cushlim(), Qs[0])
            enq(["seg", d, q["d"] or tgt, n, p0, o, None, None, q.get("date")])
            fmtnote(cur, d, q["d"] or tgt)
            dq.append((mono(), q["d"] or tgt))
            ns += 1
            last = n
            bad.discard(n)
            gone_streak = 0
            seen.append(q["p"])
            gap = None
            got = mono()
            if stalled:
                log("this feed delivers new video, no longer stuck")   # the hub reads it
            stalled = False
            ph = 0
            if p0 is not None:
                qduration = q["d"] or tgt
                qend = p0 + moff + qduration
        now = mono()
        SW = max(300.0, 30 * tgt)
        if cur in fbad and last is not None and (not stalled) and (now - fst > 120) and (now - got < 2 * tgt):
            fbad.pop(cur, None)
        # Failback: the hub tuned us on src (its best-ranked feed — HDHomeRun, then
        # FastChannels, then IPTV); once an earlier failure's cooldown on src has expired
        # and we're happily playing a backup, try src again instead of staying demoted
        # forever (feeds() puts the playing stream first, so nothing else re-selects it).
        # Only when feeds() still lists src: coax left it out when it is blocked, disabled,
        # or (in passthrough after the first video) the playing stream is the only one a
        # decoder may be switched to. Reading feeds() first also refreshes src's route.
        # Probe first; a failed probe re-marks src with backoff, so this cannot flap.
        # Never on the line the backup is playing on: a line is one connection, and asking for src's playlist there
        # is a second one (a 509, or the provider ends the stream being watched). That leaves the failback for what
        # it was built for, a preferred feed on another source, and the backup stays until the next tune.
        if cur != src and last is not None and not stalled and fbad.get(src, [0])[0] <= now and not same_line(src, cur) \
                and now - got < 2 * tgt and Qs[0] > 30 and now - globals().get("_fb_try", 0) > 60:
            # Qs[0] > 30: the probe runs in this fetch loop, and a bridge feed's cold-start retries can hold it
            # for ~15s; only spend that while the reserve is deep enough to cover it (#48 review).
            globals()["_fb_try"] = now
            fb_feeds = feeds()
            if src not in fb_feeds:
                pass            # coax excludes src now: no probe, no switch
            elif probe(src, ROUTES.get(src)):
                log("preferred stream %s is answering again; failing back" % ref(src))
                handoff("preferred stream recovered", fl=[src] + [u for u in fb_feeds if u != src], failback=True, take=src)
            else:
                mark(src)
        with ql:
            qs = Qs[0]
        rq.append((now, qs + max(wlead, 0.0)))
        while dq and now - dq[0][0] > SW:
            dq.popleft()
        while rq and now - rq[0][0] > SW:
            rq.popleft()
        if not stalled and last is not None and (now - fst > SW) and rq:
            dp = dep or 3 * tgt
            rt = (sum((x[1] for x in dq)) + tgt) / SW
            lost = dp - max(wlead, 0.0) - qs
            drop = max((x[1] for x in rq)) - (qs + max(wlead, 0.0))
            if rt >= 1.0 and drop < 0.05 * SW:
                nsl = 0
            if rt < 0.75 and lost > cushlim() and (drop >= 0.1 * SW) and (now - lsw > 300 * 2 ** nsl):
                lsw = now
                nsl = min(nsl + 1, 4)
                why = "provider is delivering %.2fx real time and the reserve fell %.0fs to %.0fs" % (rt, drop, qs)
                fl = feeds()
                if len(fl) > 1:
                    handoff(why, lost, fl)
                    continue
                if mono() - PXE[0] < 30:
                    log("this feed's failure is not held against it (provider proxy errors)")
                log(why + "; no backup stream on this channel, so staying on this feed")
        rb = mono() + w
        time.sleep(w)
    except unusual.Unsupported:
        err = 0
        e0 = media = None
    except Exception as e:
        if e0 is None:
            e0 = mono()
        rs = getattr(e, "response", None)
        c = getattr(rs, "status_code", 0)
        if c == 410:
            # Two live playlists can both point at expired segments. Only delivered media
            # clears this backoff, since a successful playlist probe proves no video.
            gone_streak += 1
        # A 404 before this tune's first video is a stream that is not there: no reserve and no viewer's place
        # to keep, so no waiting out the clock (41 s of keepalive beside a working backup, Dec 25, 2026).
        # Any other HTTP error gets COLDT of retries first (FastChannels' HTTP 500 at the tune, Dec 11). Not a busy
        # answer or a proxy error, which are the line's, and not a failed connection, which names no stream.
        # Not on a serving session (SEGSTORE): put() never sets SV there, so "before the first video" cannot be told.
        # An empty playlist gets COLDV: a DRM bridge whose source fails answers one until its tune gives up, and
        # Channels DVR gives up after 12 s (HGTV East took 18 s beside a working backup, Dec 26, 2026).
        cold = not SV[0] and not SEGSTORE
        empty = isinstance(e, ValueError) and "empty playlist" in str(e).lower()
        nf = cold and (c == 404 or (c >= 400 and c != 407 and c not in BUSY and mono() - e0 > COLDT)
                       or (empty and mono() - e0 > COLDV))
        if c == 410 or nf or mono() - got > max(cushlim(), DEADT) or (mono() - got > cushlim() and Qs[0] + max(wlead, 0.0) < 10.0):
            handoff("HTTP 410 Gone" if c == 410 else "HTTP 404 Not Found" if nf and c == 404 else "feed unreachable for %ds" % (mono() - e0))
            if not stalled:
                # Failed handoffs already wait below. Pace only repeated successful switches.
                # The same for streams whose probe answers but whose playlist does not, before the first video.
                cold_n += bool(nf)
                n = gone_streak if c == 410 else cold_n if nf else 0
                if n > 1:
                    time.sleep(min(n - 1, 5))
                err = 0
                e0 = None
                continue
        err += 1
        media = None
        ra = rs.headers.get("Retry-After", "") if rs is not None else ""
        dl = rwait(ra, SV[0]) if ra.isdigit() else min(2 * err, 10) if c in BUSY else min(err, 5)
        if cold_empty(empty, SV[0], e0, mono()):
            dl = 1
        if not stalled:
            dl = max(0.5, min(dl, max(cushlim(), DEADT) - (mono() - got)))
        log("playlist error (%s); retry %d in %ds" % (provider_error.detail(e), err, dl))
        inc("pe")
        rb = mono() + dl
        time.sleep(dl)
bye()

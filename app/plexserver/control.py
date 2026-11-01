"""The two control videos the Coax Movies and Coax TV Shows libraries need inside the coax-plex container.

Plex keeps a library only while it holds a video, and those two libraries are what an account is granted to see
coax's movie or TV libraries. coax makes one 5-second black clip with its own ffmpeg and puts it where the coax-plex
container reads /control-media (the same folder is mounted into coax at CONTROL_DIR), once: an existing file is
never touched. Nothing here is fatal; coax runs on without them and logs why.
"""
import logging
import os
import shutil
import subprocess

log = logging.getLogger("coax.plex")

CONTROL_DIR = os.environ.get("COAX_PLEX_CONTROL", "/plex-control")
MOVIE = os.path.join("movies", "Coax Control.mp4")
EPISODE = os.path.join("tv", "Coax Control", "Season 01", "Coax Control - S01E01.mp4")
FFMPEG = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=30", "-f", "lavfi", "-i",
          "anullsrc=r=48000:cl=stereo", "-t", "5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
          "-shortest", "-y"]


def ensure(root=CONTROL_DIR, run=subprocess.run):
    """Make the movie and the episode under root if they are missing. Returns the files made."""
    if not os.path.isdir(root):
        log.warning("Plex: %s is not mounted, so the control videos cannot be made (see the compose file)", root)
        return []
    wanted = [os.path.join(root, rel) for rel in (MOVIE, EPISODE)]
    missing = [path for path in wanted if not os.path.isfile(path) or os.path.getsize(path) == 0]
    if not missing:
        return []
    made = []
    try:
        for path in missing:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        first = missing[0]
        tmp = first + ".tmp.mp4"
        run(FFMPEG + [tmp], check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(tmp, first)
        made.append(first)
        for path in missing[1:]:
            shutil.copyfile(first, path + ".tmp")
            os.replace(path + ".tmp", path)
            made.append(path)
        log.info("Plex: control videos made in %s", root)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Plex: control videos not made in %s: %s", root, exc)
    return made

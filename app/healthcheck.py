"""The container's health check (the Dockerfile's HEALTHCHECK): asks coax's /healthz on the port set in Settings,
read from /data/config.json (7780 when there is none yet)."""
import json
import sys
import urllib.request

DEFAULT_PORT = 7780


def port(path="/data/config.json"):
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)["server"]["port"]
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_PORT
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 65536 else DEFAULT_PORT


def main():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port(), timeout=4) as resp:
            return 0 if resp.status == 200 else 1
    except OSError:
        return 1


if __name__ == "__main__":
    sys.exit(main())

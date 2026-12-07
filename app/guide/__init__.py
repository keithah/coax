"""Guide data for coax: Gracenote station IDs, XMLTV refresh, and lineup output.

Modules:
  gracenote  Channels DVR station search and matching suggestions
  xmltv      download, filter and rewrite XMLTV sources into per-lineup files
  output     M3U text and XMLTV file path for a lineup
"""

import re
import urllib.parse

# Where guide caches live. Tests point this at a temporary directory.
CACHE_DIR = "/data/cache"

_URL = re.compile(r"[a-z][a-z0-9+.-]*://.*", re.I)      # to the end of the line: a URL in an M3U can have spaces
_LOGIN = re.compile(r"://[^/?#]*@|[?&](?:username|password)=[^&]", re.I)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def cache_dir():
    return CACHE_DIR


def check_id(value, what="id"):
    """Return `value` as a string if it is safe to use in a file name, else raise ValueError."""
    text = str(value if value is not None else "")
    if not _SAFE_ID.match(text):
        raise ValueError(f"invalid {what}: {text!r}")
    return text


def no_url(text):
    """The text without URLs. A stream without a name in its M3U is named by its URL, login included."""
    return _URL.sub("", text).strip() if "://" in text else text


class Logins:
    """Keeps stream URLs and the logins of a config's provider lines out of the guide indexes and the Guide page."""

    def __init__(self, config):
        lines = [line for p in config.get("providers") or [] for line in p.get("lines") or [] if isinstance(line, dict)]
        pairs = [(str(line.get("username") or ""), str(line.get("password") or "")) for line in lines]
        self._paths = ["/%s/%s/" % pair for pair in pairs if all(pair)]
        self._secrets = sorted({s for pair in pairs for s in pair} - {""})
        # A short one can be in any word: it counts only as a whole part of the URL.
        self._parts = re.compile("|".join(
            re.escape(s) if len(s) >= 6 else r"(?<![^/?&=:@])%s(?![^/?&=:@#])" % re.escape(s) for s in self._secrets))

    def text(self, text):
        """The text without URLs, and "" when a login is left in it."""
        text = no_url(text or "")
        return "" if any(p in text for p in self._paths) or ("=" in text and _LOGIN.search(text)) else text

    def link(self, url):
        """The address of a picture, "" when it has a login in it."""
        url = url or ""
        forms = [url, urllib.parse.unquote(url), urllib.parse.unquote_plus(url)] if "%" in url or "+" in url else [url]
        for form in forms:
            if (("@" in form or "=" in form) and _LOGIN.search(form)) or (
                    any(s in form for s in self._secrets) and self._parts.search(form)):
                return ""
        return url

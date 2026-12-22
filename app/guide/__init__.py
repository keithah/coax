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

# To the end of the line: a URL in an M3U can have spaces. The scheme starts at the first letter of a run of scheme
# characters (group 1 keeps what is before it). Tried only where a run starts, so a long run without "://" is scanned
# once, not once per letter.
_URL = re.compile(r"(?<![a-z0-9+.-])([0-9+.-]*)[a-z][a-z0-9+.-]*://.*", re.I)
_LOGIN = re.compile(r"://[^/?#]*@|[?&](?:username|password)=[^&]", re.I)
# The names net.secrets_of takes as a login. Not in _LOGIN: a "token=" that is not the provider's can be a CDN's own.
_QUERY_LOGIN = re.compile(r"[?&](?:(username|user)|password|pass|token|api_key)=([^&#]*)", re.I)
_USERINFO = re.compile(r"[^/?#]*://([^/?#]*)@")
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
    return _URL.sub(r"\1", text).strip() if "://" in text else text


def _url_logins(url):
    """The (username, password) pairs in the address of a playlist or guide. By pattern: the address can be broken."""
    query = _QUERY_LOGIN.findall(url)
    pairs = [(u, p) for u in [v for name, v in query if name] or [""] for p in [v for name, v in query if not name] or [""]]
    userinfo = _USERINFO.match(url)
    if userinfo:
        pairs.append(tuple(userinfo[1].partition(":")[::2]))
    # A "+" in an address can be a space or itself.
    return [(decode(u), decode(p)) for u, p in pairs for decode in (urllib.parse.unquote, urllib.parse.unquote_plus)]


def _forms(text):
    """The text, and as an address decodes it."""
    if "%" in text or "+" in text:
        return [text, urllib.parse.unquote(text), urllib.parse.unquote_plus(text)]
    return [text]


class Logins:
    """Keeps stream URLs and the logins of a config's providers (on their lines, in their playlist and guide addresses)
    out of the guide indexes and the Guide page."""

    def __init__(self, config):
        providers = config.get("providers") or []
        lines = [line for p in providers for line in p.get("lines") or [] if isinstance(line, dict)]
        pairs = [(str(line.get("username") or ""), str(line.get("password") or "")) for line in lines]
        pairs += [pair for p in providers for key in ("m3u_url", "xmltv_url") for pair in _url_logins(p.get(key) or "")]
        self._paths = ["%s/%s" % pair for pair in dict.fromkeys(pairs) if all(pair)]
        # Whole parts of a path, also at its end: "/<user>/<password>/1.ts", "Cats <user>/<password>".
        self._path = re.compile(r"(?<![\w-])(?:%s)(?![\w-])" % "|".join(map(re.escape, self._paths)))
        self._secrets = sorted({s for pair in pairs for s in pair} - {""})
        # A short one can be in any word: it counts only as a whole part of the URL.
        self._parts = re.compile("|".join(
            re.escape(s) if len(s) >= 6 else r"(?<![^/?&=:@])%s(?![^/?&=:@#])" % re.escape(s) for s in self._secrets))
        # For free text (text()): only a long password standing alone counts — a short one, or
        # one merely inside a longer word ("somepassage"), is ordinary text, not a login. Never a
        # username alone: one such as "Sports" would blank every title with that word.
        long_secrets = sorted({password for _, password in pairs if len(password) >= 6})
        self._long_parts = re.compile(r"(?<![\w/-])(?:%s)(?![\w/-])" % "|".join(map(re.escape, long_secrets))) \
            if long_secrets else None

    def text(self, text):
        """The text without URLs, and "" when a login is left in it, also an encoded one or an encoded URL."""
        text = no_url(text or "")
        for form in _forms(text):
            if "://" in form or (any(p in form for p in self._paths) and self._path.search(form)) \
                    or ("=" in form and _LOGIN.search(form)) \
                    or (self._long_parts is not None and self._long_parts.search(form)):
                return ""
        return text

    def link(self, url):
        """The address of a picture, "" when it has a login in it."""
        url = url or ""
        for form in _forms(url):
            if (("@" in form or "=" in form) and _LOGIN.search(form)) or (
                    any(s in form for s in self._secrets) and self._parts.search(form)):
                return ""
        return url

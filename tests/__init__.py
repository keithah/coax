"""No test reads a web page: the readers of Sherdog, TrillerTV and FloRacing get their pages from the test that wants them."""
from app.guide import events as _events


def _no_web(url, timeout=0):
    raise OSError("no network in tests")


_events._web_text = _no_web

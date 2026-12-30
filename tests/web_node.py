"""Run web scripts under Node with dependencies supplied by the test."""
import re
import shutil
import subprocess
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "app" / "web"
PAGES = WEB / "pages"
NODE = shutil.which("node") or shutil.which("/usr/local/bin/node")


def source(page):
    return (PAGES / page).read_text(encoding="utf-8")


def script_source(page):
    """Remove ES module declarations so the caller can inject stubs."""
    return re.sub(r"^import .*$|^export ", "", source(page), flags=re.M)


def run_node(script, *, timeout=30):
    # Send the script on stdin. Linux refuses one argument over 128 KB.
    out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=timeout)
    if out.returncode:
        raise AssertionError(out.stderr)
    return out.stdout


def run_page(case, page, test):
    script = """
const assert = require("node:assert/strict");
const document = {addEventListener() {}, removeEventListener() {}};
const timers = [];
const setTimeout = fn => timers.push(fn);
const newDraft = options => ({...options}), logoHtml = () => "";
""" + script_source("../ui.js") + """
(async () => {
""" + script_source(page + ".js") + "\n" + test + """
})().then(() => console.log("finished"), error => {
    console.error(error);
    process.exitCode = 1;
});
"""
    result = run_node(script, timeout=10)
    # Node exits successfully with a pending promise if the event loop empties.
    case.assertIn("finished", result.splitlines(), f"{page} test did not finish")

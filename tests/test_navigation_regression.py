"""Exercise page handlers with Node and jsdom when available."""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "needs Node")
class NavigationRegression(unittest.TestCase):
    def run_page(self, page, test):
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
let JSDOM;
try { ({ JSDOM } = require("jsdom")); } catch { process.exit(77); }
const { document, KeyboardEvent } = new JSDOM("<main></main>").window;
const read = file => fs.readFileSync("app/web/" + file + ".js", "utf8")
    .replace(/^import .*$/gm, "").replace(/^export /gm, "");
const timers = [];
const setTimeout = fn => timers.push(fn);
const newDraft = () => ({}), logoHtml = () => "";
eval(read("ui") + "\n{\n" + read("pages/" + process.argv[1]) + "\n" + process.argv[2] + "\n}");
"""
        result = subprocess.run(["node", "-e", script, page, test], capture_output=True,
                                cwd=Path(__file__).resolve().parents[1], text=True)
        if result.returncode == 77:
            self.skipTest("needs jsdom")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_filters_belong_to_the_visit(self):
        self.run_page("channels", """
root = document.querySelector("main");
wireDrag = renderCatalogList = shellInert = () => {};
let draws = 0;
renderRows = loadCatalog = () => draws++;
for (const visit of ["leave", "return", "stay"]) {
    root.innerHTML = '<input data-ch-q><input id="catQ"><div id="catList"></div>';
    S = freshState();
    wireFrame();
    for (const input of root.querySelectorAll("input")) {
        input.value = "sports";
        input.oninput();
    }
    if (visit !== "stay") unmount();
    if (visit === "return") S = freshState();
    timers.splice(0).forEach(run => run());
    assert.equal(draws, visit === "stay" ? 2 : 0);
    if (S) assert.equal(S.cat.q, visit === "stay" ? "sports" : "");
}
""")

    def test_guide_grid_and_keys(self):
        self.run_page("guide", """
root = document.querySelector("main");
const rows = ["A", "B"].map(key => ({key, name: key, plays: true,
    programs: [{start: 0, stop: 1800, title: key}]}));
S = {grid: {rows, start: 0, stop: 1800}, narrow: {matches: false},
     info: {zone: "UTC"}, channelWidth: CHANNEL.base};
root.innerHTML = gridHtml();
root.addEventListener("keydown", onResizeKey, true);
root.addEventListener("keydown", onGridKey);
enterCell();
const handle = $(".gd-resize"), programs = $$(".gd-prog");
const press = key => document.activeElement.dispatchEvent(new KeyboardEvent("keydown", {key, bubbles: true}));
handle.focus();
press("ArrowRight");
assert.equal(+handle.getAttribute("aria-valuenow"), CHANNEL.base + CHANNEL.step);
programs[0].focus();
press("ArrowDown");
assert.equal(document.activeElement, programs[1]);
press("ArrowLeft");
assert(document.activeElement.matches(".gd-act"));
press("ArrowRight");
assert.deepEqual($$('button[tabindex="0"]'), [programs[1]]);
const grid = $('[role="grid"]');
assert(!grid.contains(handle));
assert.deepEqual([...grid.children], $$('.gd-row[role="row"]'));
""")

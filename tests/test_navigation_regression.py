"""Exercise page handlers with Node and small DOM stubs."""
from pathlib import Path
import shutil
import subprocess
import unittest


def run_page(case, page, test):
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const document = {addEventListener() {}, removeEventListener() {}};
const read = file => fs.readFileSync("app/web/" + file + ".js", "utf8")
    .replace(/^import .*$/gm, "").replace(/^export /gm, "");
const timers = [];
const setTimeout = fn => timers.push(fn);
const newDraft = () => ({}), logoHtml = () => "";
eval(read("ui") + "\n(async () => {\n" + read("pages/" + process.argv[1]) + "\n" + process.argv[2] + "\n})();");
"""
    result = subprocess.run(["node", "-e", script, page, test], capture_output=True,
                                cwd=Path(__file__).resolve().parents[1], text=True)
    case.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(shutil.which("node"), "needs Node")
class NavigationRegression(unittest.TestCase):
    def test_filters_belong_to_the_visit(self):
        run_page(self, "channels", """
const channel = {}, catalog = {}, list = {addEventListener() {}};
root = {querySelector: sel => ({"[data-ch-q]": channel, "#catQ": catalog, "#catList": list})[sel]};
wireDrag = renderCatalogList = shellInert = () => {};
let draws = 0;
renderRows = loadCatalog = () => draws++;
for (const visit of ["leave", "return", "stay"]) {
    S = freshState();
    wireFrame();
    for (const input of [channel, catalog]) {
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

    def test_catalog_ignores_late_responses(self):
        run_page(self, "channels", """
const pending = [], normalizePage = page => page;
const api = {streams: () => new Promise((resolve, reject) => pending.push({resolve, reject}))};
let draws = 0;
renderCatalogList = () => draws++;
shellInert = () => {};
for (const leave of [false, true]) {
    S = freshState();
    S.cat.open = true;
    const old = loadCatalog();
    const stale = pending.shift();
    if (leave) {
        unmount();
        S = freshState();
    } else {
        S.cat.q = "new";
        const current = loadCatalog();
        pending.shift().resolve({items: ["new"], total: 1});
        await current;
        assert.deepEqual(S.cat.items, ["new"]);
    }
    const before = draws;
    if (leave) stale.reject(new Error("late failure"));
    else stale.resolve({items: ["old"], total: 1});
    await old;
    assert.equal(draws, before);
    assert.deepEqual(S.cat.items, leave ? [] : ["new"]);
    assert(!S.cat.error);
}
""")

    def test_guide_grid_and_keys(self):
        run_page(self, "guide", """
const rows = ["A", "B"].map(key => ({key, name: key, plays: true,
    programs: [{start: 0, stop: 1800, title: key}]}));
S = {grid: {rows, start: 0, stop: 1800}, narrow: {matches: false},
     info: {zone: "UTC"}, channelWidth: CHANNEL.base};
const html = gridHtml();
const grid = html.match(/<div [^>]*role="grid"[^>]*>/)[0];
assert(html.indexOf("gd-resize") >= 0 && html.indexOf("gd-resize") < html.indexOf(grid));
const markup = rows.map(row => rowHtml(row, 0, shownStop()));
assert(markup.every(row => row.startsWith('<div class="gd-row" role="row">')));
assert(html.includes(grid + markup.join("") + "</div>"));

const handle = {matches: sel => sel === ".gd-resize", setAttribute(k, v) { this[k] = v; }};
const lines = markup.map(row => {
    const buttons = row.match(/<button [^>]*>/g).map(tag => ({
        matches: sel => sel === ".gd-table button" || tag.includes(sel.slice(1)),
        closest(sel) { return sel === ".gd-row" ? line : this; },
        setAttribute(k, v) { this[k] = v; },
        focus() { document.activeElement = this; },
        getBoundingClientRect: () => ({left: 0, right: 10}),
    }));
    const line = {
        querySelectorAll: sel => buttons.filter(b => sel === "button" || b.matches(sel)),
        querySelector: sel => line.querySelectorAll(sel)[0],
    };
    return line;
});
lines[0].nextElementSibling = lines[1];
const buttons = lines.flatMap(line => line.querySelectorAll("button"));
const stops = () => buttons.filter(b => b.tabindex === "0");
const programs = lines.map(line => line.querySelector(".gd-prog"));
root = {querySelector: sel => ({
    ".gd-resize": handle, ".gd-table .gd-prog": programs[0],
    '.gd-table button[tabindex="0"]': stops()[0],
})[sel]};
enterCell();
assert.deepEqual(stops(), [programs[0]]);
const press = key => {
    const event = {key, target: document.activeElement, preventDefault() {}, stopPropagation() {}};
    if (event.target === handle) onResizeKey(event);
    else onGridKey(event);
};
document.activeElement = handle;
press("ArrowRight");
assert.equal(+handle["aria-valuenow"], CHANNEL.base + CHANNEL.step);
programs[0].focus();
press("ArrowDown");
assert.equal(document.activeElement, programs[1]);
press("ArrowLeft");
assert(document.activeElement.matches(".gd-act"));
press("ArrowRight");
assert.deepEqual(stops(), [programs[1]]);
""")

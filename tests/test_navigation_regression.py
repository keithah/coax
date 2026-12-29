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
const newDraft = options => ({...options}), logoHtml = () => "";
const test = eval(read("ui") + "\n(async () => {\n" + read("pages/" + process.argv[1]) + "\n" + process.argv[2] + "\n})();");
test.then(() => console.log("finished"), error => {
    console.error(error);
    process.exitCode = 1;
});
"""
    result = subprocess.run(["node", "-e", script, page, test], capture_output=True,
                            cwd=Path(__file__).resolve().parents[1], text=True, timeout=10)
    case.assertEqual(result.returncode, 0, result.stderr)
    # Node exits successfully with a pending promise if the event loop empties.
    case.assertIn("finished", result.stdout.splitlines(), f"{page} test did not finish")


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

    def test_abandoned_mount_reads_do_not_change_next_visit(self):
        run_page(self, "channels", """
const matchMedia = () => ({addEventListener() {}, removeEventListener() {}});
const normalizeGroups = name => ({groups: [{name}], selected: new Set([name])});
const drafts = [], groups = [], calls = [];
const api = {
    suggestions: () => new Promise(resolve => drafts.push(resolve)),
    getGroups: () => new Promise(resolve => groups.push(resolve)),
};
const tick = () => new Promise(resolve => setImmediate(resolve));
reload = async () => {
    S.channelsLoaded = true;
    S.channels = [{id: 1}];
    S.providers = [{id: "p"}];
    return true;
};
saveDraft = shellInert = () => {};
renderFrame = () => calls.push("frame");
renderCatalogFilters = () => calls.push("filters");
offerUnsaved = () => calls.push("offer");
watchAutoMatch = () => calls.push("watch");
loadCatalog = () => calls.push("catalog");

// Leave one visit waiting for suggestions and another waiting for groups.
const abandoned = mount({});
await tick();
unmount();
const second = mount({});
await tick();
drafts[1]({rev: 2});
await second;
unmount();

calls.length = 0;
const current = mount({});
await tick();
drafts[2]({rev: 3});
await current;
groups[1]("Sports");
await tick();
assert.deepEqual(calls, ["frame", "frame", "offer", "watch", "filters", "catalog"]);

calls.length = 0;
drafts[0]({rev: 1, pending: {1: {guide: {cands: []}}}});
await abandoned;
groups[0]("Old");
await tick();
assert.deepEqual(calls, []);
assert.equal(draft.rev, 3);
assert.equal(S.pending.size, 0);
assert.deepEqual(S.cat.groups, [{name: "Sports", provider: "p"}]);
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

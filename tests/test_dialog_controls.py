"""Accessible names and focus targets in settings and dialogs."""

import unittest

from tests.web_browser import chromium, fixture
from tests.web_node import NODE, run_page


class DialogControls(unittest.TestCase):
    @unittest.skipUnless(NODE, "needs Node")
    def test_catalog_logo_recovers_only_an_unambiguous_local_station(self):
        run_page(self, "channels", """
let items, requests = 0;
const normalizePage = page => page;
const api = {streams: async params => {
    requests++;
    assert.deepEqual(params, {provider: "test", q: "KXYZ", all_groups: 1, limit: 100});
    return {items, total: items.length};
}};
const stream = {name: "[Local] IND-KXYZ", provider: "test", stream_id: "7", logo: "https://bad.example/icon"};
const other = {name: "KXYZ TV", provider: "test", stream_id: "8", logo: "HTTPS://ok.example/icon", tvg_id: "12KXYZ.us"};
const row = {dataset: {idx: "0", k: refKey(stream)}};
const span = {closest: () => row, isConnected: true, replaceChildren(img) { this.image = img; }};
const img = {dataset: {}};
S = freshState();
S.cat.open = true;
S.cat.items = [stream];
items = [stream, other, {...other, provider: "unrelated"}, {...other, tvg_id: "KXYZ2.us"}];
await recoverCatalogLogo(S, span, img);
assert.equal(requests, 1);
assert.equal(span.image.src, other.logo);
assert.equal(stream.logo, "https://bad.example/icon");
const setPageBox = () => {}, rangeKeys = (_, anchor, key) => [key];
const list = {classList: {toggle() {}}, querySelector() {}};
root = {querySelector: selector => selector === "#catList" ? list : null};
toggleCatalogRow(row, false);
assert.ok(list.innerHTML.includes(other.logo));
assert.ok(!list.innerHTML.includes(stream.logo));
span.image = null;
await recoverCatalogLogo(S, span, {dataset: {}});
assert.equal(span.image, null);
assert.equal(requests, 1);
toggleCatalogRow(row, false);
assert.ok(list.innerHTML.includes(stream.logo));
assert.ok(!list.innerHTML.includes(other.logo));
await recoverCatalogLogo(S, span, {dataset: {}});
assert.equal(span.image, null);
assert.equal(requests, 1);
items = [other, {...other, stream_id: "9", logo: "https://ambiguous.example/icon"}];
S = freshState();
S.cat.open = true;
S.cat.items = [{...stream}];
await recoverCatalogLogo(S, span, {dataset: {}});
assert.equal(span.image, null);
items = [other];
S = freshState();
S.cat.open = true;
S.cat.items = [{...stream}];
const pending = recoverCatalogLogo(S, span, {dataset: {}});
await Promise.resolve();
S = freshState();
await pending;
assert.equal(span.image, null);
assert.equal(requests, 3);
""")

    @unittest.skipUnless(NODE, "needs Node")
    def test_catalog_station_lookups_share_a_queue_and_drop_old_rows(self):
        run_page(self, "channels", """
const normalizePage = page => page;
const requests = [];
let release;
const api = {streams: async ({provider, q}) => {
    requests.push([provider, q]);
    if (requests.length === 1) await new Promise(resolve => {release = resolve});
    return {items: [{provider, stream_id: "9", tvg_id: q+".us", logo: "https://img.example/"+provider}], total: 1};
}};
S = freshState();
S.cat.open = true;
function fail(i, provider, call) {
    const stream = {provider, stream_id: String(i), name: "IND-"+call, logo: "https://broken.example/"+i};
    S.cat.items[i] = stream;
    const row = {dataset: {idx: i, k: refKey(stream)}};
    const span = {closest: () => row, isConnected: true, replaceChildren(img) { this.image = img; }};
    return recoverCatalogLogo(S, span, {dataset: {}}).then(() => span.image?.src);
}
const first = fail(0, "a", "KXYZ"), same = fail(1, "a", "KXYZ");
const dropped = fail(2, "a", "WXYZ"), other = fail(3, "b", "KXYZ");
await new Promise(resolve => setImmediate(resolve));
assert.deepEqual(requests, [["a", "KXYZ"]]);
delete S.cat.items[2];
release();
assert.deepEqual(await Promise.all([first, same, dropped, other]),
    ["https://img.example/a", "https://img.example/a", undefined, "https://img.example/b"]);
assert.equal(await fail(0, "a", "KXYZ"), "https://img.example/a");
assert.deepEqual(requests, [["a", "KXYZ"], ["b", "KXYZ"]]);
assert.equal(await fail(2, "a", "WXYZ"), "https://img.example/a");
assert.equal(requests.length, 3);
""")

    @unittest.skipUnless(NODE, "needs Node")
    def test_failed_station_lookup_can_retry_but_partial_matches_are_unsafe(self):
        run_page(self, "channels", """
const normalizePage = page => page;
const requests = [];
const api = {streams: async ({provider, q}) => {
    requests.push(q);
    if (requests.length === 1) throw new Error("busy");
    return {items: [{provider, tvg_id: q+".us", logo: "https://img.example/"+q}],
            total: q === "KABC" ? 2 : 1};
}};
S = freshState();
S.cat.open = true;
S.cat.items = ["KXYZ", "WXYZ", "KABC"].map(call => ({provider: "a", name: "IND-"+call}));
const lookup = call => stationLogos(S, "a", call);
const [failed, same, next] = await Promise.all([lookup("KXYZ"), lookup("KXYZ"), lookup("WXYZ")]);
assert.deepEqual(failed, []);
assert.deepEqual(same, []);
assert.equal(next[0].logo, "https://img.example/WXYZ");
assert.deepEqual(requests, ["KXYZ", "WXYZ"]);
assert.deepEqual(await lookup("KABC"), []);
assert.equal((await lookup("KXYZ"))[0].logo, "https://img.example/KXYZ");
assert.deepEqual(requests, ["KXYZ", "WXYZ", "KABC", "KXYZ"]);
""")

    def dvr_outputs(self, browser, width=1280, **responses):
        page = browser.new_page(viewport={"width": width, "height": 844})
        page.set_default_timeout(6000)
        page.route("**/*", fixture)
        for path, response in responses.items():
            page.route(f"**/api/dvr/{path}?*", lambda route, _request, get=response: route.fulfill(json=get()))
        page.goto("http://coax.test/")
        page.evaluate("""async () => (await import('/pages/settings.js')).mount(document.querySelector('main'))""")
        page.click("#sTab-outputs")

        def refresh(section, path=None, body=None, status=200):
            if path:
                page.route(f"**/api/dvr/{path}?*", lambda route: route.fulfill(status=status, json=body), times=1)
            # Simulate a pending refresh without moving keyboard focus.
            page.locator(f'[data-dvradmin-refresh="{section}"]').evaluate("button => button.click()")

        return page, refresh

    def confirm_with_keyboard(self, page):
        button = page.locator("#modalRoot .modal-backdrop:not(.closing) [data-ok]")
        # Let the modal's first frame set focus before pressing Enter on the confirm button.
        button.evaluate("() => new Promise(resolve => requestAnimationFrame(() => resolve()))")
        button.press("Enter")

    def assert_focused(self, target):
        self.assertTrue(target.evaluate("el => el === document.activeElement"))

    def test_dvr_pending_confirmation_and_write_survive_refresh(self):
        with chromium() as browser:
            backup = {"backups": [{"name": "one.zip"}]}
            page, refresh = self.dvr_outputs(browser, backups=lambda: backup)
            delete = page.locator('[data-dvract="backup-delete"]')
            delete.press("Enter")
            dialog = page.locator("#modalRoot [role=dialog]")
            dialog.wait_for()
            refresh("backups", "backups", {**backup, "last_backup": "While confirming"})
            page.get_by_text("While confirming", exact=True).wait_for()
            self.assertEqual(delete.get_attribute("aria-disabled"), "true")
            dialog.get_by_text("Cancel", exact=True).press("Enter")
            dialog.wait_for(state="detached")
            self.assert_focused(delete)
            self.assertIsNone(delete.get_attribute("aria-disabled"))

            pending = []
            page.route("**/api/dvr/maintenance/scan?*", lambda route: pending.append(route))
            scan = page.locator('[data-action="scan"]')
            with page.expect_request("**/api/dvr/maintenance/scan?*"):
                scan.press("Enter")
            refresh("maintenance", "frames", {"count": 37})
            page.get_by_text("37 frames detected").first.wait_for()
            self.assert_focused(scan)
            self.assertEqual(scan.get_attribute("aria-disabled"), "true")
            scan.press("Enter")
            delete.focus()
            pending[0].fulfill(json={})
            page.locator('[data-action="scan"]:not([aria-disabled])').wait_for()
            self.assertEqual(len(pending), 1)
            self.assert_focused(delete)

    def test_dvr_cancel_upload_returns_to_refresh_when_the_picker_is_hidden(self):
        with chromium() as browser:
            page, refresh = self.dvr_outputs(browser, backups=lambda: {"backups": []})
            picker = page.locator('[data-dvrf="file"]')
            picker.set_input_files({"name": "chosen.zip", "mimeType": "application/zip", "buffer": b"qa"})
            page.locator('[data-dvract="backup-upload"]').press("Enter")
            dialog = page.locator("#modalRoot [role=dialog]")
            dialog.wait_for()
            refresh("backups", "backups", {"error": "offline"}, 503)
            picker.wait_for(state="hidden")
            dialog.get_by_text("Cancel", exact=True).press("Enter")
            dialog.wait_for(state="detached")
            self.assert_focused(page.locator('[data-dvradmin-refresh="backups"]'))
            self.assertEqual(picker.evaluate("el => el.files[0]?.name"), "chosen.zip")

    def test_dvr_full_render_preserves_pending_backup_actions(self):
        with chromium() as browser:
            page, _ = self.dvr_outputs(browser, backups=lambda: {"backups": [{"name": "one.zip"}]})
            for action, path in (("create", "create"), ("upload", "restore/upload")):
                with self.subTest(action=action):
                    pending = []
                    url = f"**/api/dvr/backups/{path}?*"
                    page.route(url, lambda route: pending.append(route))
                    button = page.locator(f'[data-dvract="backup-{action}"]')
                    if action == "upload":
                        page.locator('[data-dvrf="file"]').set_input_files(
                            {"name": "chosen.zip", "mimeType": "application/zip", "buffer": b"qa"})
                    with page.expect_request(url):
                        button.press("Enter")
                        if action == "upload":
                            self.confirm_with_keyboard(page)
                    page.evaluate("""async () => (await import('/pages/settings.js')).redrawSettings()""")
                    self.assertEqual(button.get_attribute("aria-disabled"), "true")
                    button.press("Enter")
                    pending[0].fulfill(status=503, json={"error": "offline"})
                    page.locator(f'[data-dvract="backup-{action}"]:not([aria-disabled])').wait_for()
                    self.assertEqual(len(pending), 1)
                    self.assert_focused(button)
                    if action == "upload":
                        picker = page.locator('[data-dvrf="file"]')
                        self.assertEqual(picker.evaluate("el => el.files[0]?.name"), "chosen.zip")
                        page.evaluate("document.body.dataset.role = 'manager'")
                        page.evaluate("""async () => (await import('/pages/settings.js')).redrawSettings()""")
                        self.assertEqual(picker.count(), 0)

    def test_dvr_pending_rename_keeps_later_edits_and_only_blocks_its_client(self):
        with chromium() as browser:
            clients = [{"id": name, "hostname": name, "connected": True} for name in ("a", "b")]
            page, _ = self.dvr_outputs(browser, clients=lambda: {"clients": clients})
            pending = []
            page.route("**/api/dvr/clients/rename?*", lambda route: pending.append(route))
            page.locator('[data-dvrclient="a"]').press("Enter")
            page.locator('[data-dvrf="key"]').wait_for()
            alias = page.locator('[data-dvrf="alias"]')
            alias.fill("Sent")
            rename = page.locator('[data-dvract="rename"]')
            with page.expect_request("**/api/dvr/clients/rename?*"):
                rename.press("Enter")
            alias.fill("Later edit")
            alias.evaluate("el => el.setSelectionRange(1, 3)")
            page.evaluate("""async () => (await import('/pages/settings.js')).redrawSettings()""")
            self.assert_focused(alias)
            self.assertEqual(alias.evaluate("el => [el.value, el.selectionStart, el.selectionEnd]"),
                             ["Later edit", 1, 3])
            self.assertEqual(rename.get_attribute("aria-disabled"), "true")
            clients[0]["hostname"] = "Saved"
            pending[0].fulfill(json={})
            page.locator('[data-dvrstats="a"]:text-is("Saved")').wait_for()
            self.assertEqual(alias.input_value(), "Later edit")
            self.assert_focused(alias)
            with page.expect_request("**/api/dvr/clients/rename?*"):
                rename.press("Enter")
            page.locator('[data-dvrclient="b"]').press("Enter")
            page.locator('[data-dvrclienteditor="b"] [data-dvrf="key"]').wait_for()
            self.assertIsNone(rename.get_attribute("aria-disabled"))
            pending[1].fulfill(json={})

    def test_dvr_restore_closes_the_editor_and_focuses_client_refresh(self):
        with chromium() as browser:
            names = iter(["Before", "After"])
            page, refresh = self.dvr_outputs(
                browser, backups=lambda: {"backups": [{"name": "one.zip"}]},
                clients=lambda: {"clients": [{"id": "a", "hostname": next(names), "connected": True}]})
            pending = []
            page.route("**/api/dvr/backups/restore?*", lambda route: pending.append(route))
            restore = page.locator('[data-dvract="backup-restore"]')
            restore.press("Enter")
            refresh("backups", "backups", {"last_backup": "Changed", "backups": [{"name": "one.zip"}]})
            page.get_by_text("Changed", exact=True).wait_for()
            with page.expect_request("**/api/dvr/backups/restore?*"):
                self.confirm_with_keyboard(page)
            self.assert_focused(restore)
            page.locator('[data-dvrclient="a"]').press("Enter")
            page.locator('[data-dvrf="key"]').wait_for()
            page.locator('[data-dvrf="alias"]').focus()
            pending[0].fulfill(json={"ok": True})
            page.locator('[data-dvrstats="a"]:text-is("After")').wait_for()
            self.assertEqual(page.locator("[data-dvrclienteditor]").count(), 0)
            self.assert_focused(page.locator('[data-dvradmin-refresh="clients"]'))

    def test_closed_and_covered_dialogs_do_not_reclaim_focus(self):
        with chromium() as browser:
            page, _ = self.dvr_outputs(browser)
            page.evaluate("""async () => {
                const {confirmDialog, openModal} = await import('/ui.js');
                confirmDialog({title: 'First', message: 'Confirm?'});
                document.querySelector('[data-ok]').click();
                confirmDialog({title: 'Second', message: 'Confirm?'});
                openModal({title: 'Third', body: '<input id="top">'});
                await new Promise(resolve => requestAnimationFrame(() => setTimeout(resolve, 60)));
            }""")
            self.assert_focused(page.locator("#top"))

    def test_dvr_keyboard_actions_restore_focus(self):
        with chromium() as browser:
            clients = iter([[{"id": "a", "hostname": name, "connected": True}] for name in ("One", "Renamed")] + [[]])
            backups = iter([[{"name": "one.zip"}], []])
            frames = iter([15, 29])
            page, _ = self.dvr_outputs(
                browser, clients=lambda: {"clients": next(clients)}, backups=lambda: {"backups": next(backups)},
                frames=lambda: {"count": next(frames)})
            page.get_by_text("15 frames detected").first.wait_for()

            def activate(action, path, confirm=False):
                button = page.locator(f'[data-dvract="{action}"]' if action != "scan" else '[data-action="scan"]')
                with page.expect_request(f"**/api/dvr/{path}?*") as sent:
                    button.press("Enter")
                    if confirm:
                        self.confirm_with_keyboard(page)
                self.assertEqual(sent.value.method, "POST")
                return button

            with self.subTest(action="scan"):
                scan = activate("scan", "maintenance/scan")
                page.get_by_text("29 frames detected").first.wait_for()
                self.assert_focused(scan)
            with self.subTest(action="delete"):
                delete = activate("backup-delete", "backups/delete", confirm=True)
                delete.wait_for(state="detached")
                self.assert_focused(page.locator('[data-dvradmin-refresh="backups"]'))
            page.locator('[data-dvrclient="a"]').press("Enter")
            page.locator('[data-dvrf="key"]').wait_for()
            with self.subTest(action="rename"):
                page.locator('[data-dvrf="alias"]').fill("Renamed")
                rename = activate("rename", "clients/rename")
                page.locator('[data-dvrstats="a"]:text-is("Renamed")').wait_for()
                self.assert_focused(rename)
            with self.subTest(action="remove"):
                activate("remove", "clients/remove", confirm=True)
                page.locator('[data-dvrclient="a"]').wait_for(state="detached")
                self.assert_focused(page.locator('[data-dvradmin-refresh="clients"]'))

    def test_dvr_stats_link_tracks_the_client_when_its_name_changes(self):
        with chromium() as browser:
            names = iter(["Den", "Room 1"])
            page, refresh = self.dvr_outputs(browser, clients=lambda: {
                "clients": [{"id": "a", "hostname": next(names), "connected": True}]})
            link = page.locator('[data-dvrstats="a"]')
            link.focus()
            refresh("clients")
            page.locator('[data-dvrstats="a"]:text-is("Room 1")').wait_for()
            self.assert_focused(link)
            self.assertEqual(link.get_attribute("href"), "#/dvr?device=Room%201")

    def test_dvr_settings_keep_client_focus_and_selected_backup_after_redraw(self):
        with chromium() as browser:
            for width in (390, 1440):
                with self.subTest(width=width):
                    names = iter(["Two", "Updated", "Refreshed", "Refreshing"])
                    backups = iter(["first", "second", "third"])
                    page, refresh = self.dvr_outputs(browser, width,
                        clients=lambda: {"clients": [{"id": "a", "hostname": "One"}, {"id": "b", "hostname": next(names)}]},
                        backups=lambda: {"backups": [{"name": next(backups)}]})
                    page.click("#dvrAdminClients summary")
                    page.keyboard.press("Tab")
                    page.keyboard.press("Tab")
                    self.assert_focused(page.locator('[data-dvrclient="a"]'))
                    page.keyboard.press("Tab")
                    stats = page.locator('[data-dvrstats="b"]')
                    self.assert_focused(stats)
                    self.assertEqual(stats.get_attribute("href"), "#/dvr?device=Two")
                    page.keyboard.press("Tab")
                    second = page.locator('[data-dvrclient="b"]')
                    self.assert_focused(second)
                    page.keyboard.press("Enter")
                    page.locator('[data-dvrclienteditor="b"] [data-dvrf="key"]').wait_for()
                    self.assertTrue(second.is_visible())
                    self.assert_focused(second)
                    alias = page.locator('[data-dvrclienteditor="b"] [data-dvrf="alias"]')
                    alias.fill("Unsaved")
                    alias.evaluate("input => input.setSelectionRange(1, 4, 'backward')")
                    # Trigger both redraws without moving keyboard focus onto the refresh button.
                    refresh("clients")
                    page.locator('[data-dvrstats="b"]:text-is("Updated")').wait_for()
                    self.assertEqual(alias.input_value(), "Unsaved")
                    self.assert_focused(alias)
                    self.assertEqual(alias.evaluate("s => [s.selectionStart, s.selectionEnd, s.selectionDirection]"),
                                     [1, 4, "backward"])
                    button = page.locator('[data-dvradmin-refresh="clients"]')
                    button.press("Enter")
                    page.locator('[data-dvrstats="b"]:text-is("Refreshed")').wait_for()
                    self.assert_focused(button)
                    self.assertEqual(alias.input_value(), "Unsaved")
                    # Move into search before the pending response replaces the card.
                    button.evaluate("""button => {
                        button.click();
                        const input = document.querySelector("#dvrAdminClientSearch");
                        input.focus();
                        input.value = "Ref";
                        input.dispatchEvent(new Event("input", {bubbles: true}));
                        input.setSelectionRange(1, 2);
                    }""")
                    page.locator('[data-dvrstats="b"]:text-is("Refreshing")').wait_for()
                    search = page.locator("#dvrAdminClientSearch")
                    self.assertEqual(search.evaluate("s => [s === document.activeElement, s.value, s.selectionStart, s.selectionEnd]"),
                                     [True, "Ref", 1, 2])
                    picker = page.locator('#dvrAdminBackups input[type=file]')
                    picker.set_input_files({"name": "chosen.db", "mimeType": "application/octet-stream", "buffer": b"qa"})
                    page.click('[data-dvradmin-refresh="backups"]')
                    page.locator("#dvrAdminBackups").get_by_text("second", exact=True).wait_for()
                    self.assertEqual(picker.evaluate("input => input.files[0]?.name"), "chosen.db")
                    self.assertEqual(page.locator('[data-dvradmin-refresh="backups"]:focus').count(), 1)
                    picker.focus()
                    refresh("backups")
                    page.locator("#dvrAdminBackups").get_by_text("third", exact=True).wait_for()
                    self.assert_focused(picker)
                    self.assertEqual(picker.evaluate("input => input.files[0]?.name"), "chosen.db")
                    page.route("**/api/dvr/frames?*", lambda route: route.fulfill(json={"count": 42}))
                    page.route("**/api/dvr/trash?*", lambda route: route.fulfill(json=[{"name": "Archived show"}]))
                    for section, text in (("maintenance", "42 frames detected"), ("trash", "Archived show")):
                        button = page.locator(f'[data-dvradmin-refresh="{section}"]')
                        button.press("Enter")
                        page.get_by_text(text).first.wait_for()
                        self.assert_focused(button)
                    page.route("**/api/dvr/frames?*", lambda route: route.fulfill(json={"count": 43}))
                    action = page.locator('[data-dvract="maint"]').nth(1)
                    action.focus()
                    refresh("maintenance")
                    page.get_by_text("43 frames detected").first.wait_for()
                    self.assert_focused(action)
                    page.close()

    def test_dvr_refresh_failure_and_retry_keep_a_safe_focus_target(self):
        with chromium() as browser:
            clients = {"clients": [{"id": "a", "hostname": "One"}]}
            page, refresh = self.dvr_outputs(browser, clients=lambda: clients,
                                             backups=lambda: {"backups": [{"name": "one.zip"}]})

            picker = page.locator("#dvrAdminBackups input[type=file]")
            picker.wait_for()
            original = picker.element_handle()
            with page.expect_file_chooser() as opening:
                picker.click()
            chooser = opening.value
            for selector, label in (('a[download]', "Download"), ('[data-dvract="backup-delete"]', "Delete")):
                target = page.locator("#dvrAdminBackups " + selector)
                target.focus()
                refresh("backups", "backups", {"last_backup": label + " done", "backups": [{"name": "one.zip"}]})
                page.get_by_text(label + " done", exact=True).wait_for()
                self.assert_focused(target)
            self.assertTrue(original.evaluate("el => el.isConnected"))
            delete = page.locator('[data-dvract="backup-delete"]')
            delete.focus()
            refresh("backups", "backups", {"backups": []})
            delete.wait_for(state="detached")
            self.assert_focused(page.locator('[data-dvradmin-refresh="backups"]'))
            chooser.set_files({"name": "chosen.zip", "mimeType": "application/zip", "buffer": b"qa"})
            picker.focus()
            refresh("backups", "backups", {"error": "offline"}, 503)
            picker.wait_for(state="hidden")
            self.assert_focused(page.locator('[data-dvradmin-refresh="backups"]'))
            refresh("backups", "backups", {"backups": []})
            picker.wait_for()
            self.assertTrue(original.evaluate("el => el.isConnected"))
            self.assertEqual(picker.evaluate("el => el.files[0]?.name"), "chosen.zip")
            page.evaluate("document.body.dataset.role = 'manager'")
            refresh("backups", "backups", {"backups": [{"name": "manager.zip"}]})
            page.get_by_text("manager.zip", exact=True).wait_for()
            self.assertEqual(page.locator("[data-backup-actions]").count(), 0)
            refresh("backups", "backups", {"backups": [{"name": "next.zip"}]})
            page.get_by_text("next.zip", exact=True).wait_for()
            self.assertEqual(page.locator("[data-backup-actions]").count(), 0)
            page.evaluate("document.body.dataset.role = 'admin'")
            refresh("backups", "backups", {"backups": []})
            picker.wait_for()
            self.assertEqual(picker.evaluate("el => el.files.length"), 0)

            summary = page.locator("#dvrAdminClients summary")
            summary.click()
            refresh("clients", "clients", {"clients": [{"id": "a", "hostname": "Renamed"}]})
            page.get_by_text("Renamed", exact=True).wait_for()
            self.assert_focused(summary)
            row = page.locator('[data-dvrclient="a"]')
            row.press("Enter")
            page.locator('[data-dvrclienteditor="a"] [data-dvrf="key"]').wait_for()
            alias = page.locator('[data-dvrclienteditor="a"] [data-dvrf="alias"]')
            alias.fill("Draft")
            refresh("clients", "clients", {"error": "offline"}, 503)
            alias.wait_for(state="detached")
            self.assert_focused(page.locator('[data-dvradmin-refresh="clients"]'))
            refresh("clients", "clients", clients)
            alias.wait_for()
            self.assertEqual(alias.input_value(), "Draft")
            row.focus()
            refresh("clients", "clients", {"clients": []})
            row.wait_for(state="detached")
            self.assert_focused(page.locator('[data-dvradmin-refresh="clients"]'))

    def test_focused_client_moves_offline_and_early_alias_edits_survive(self):
        with chromium() as browser:
            states = iter([{"id": "a", "hostname": "Active TV", "connected": True},
                           {"id": "a", "hostname": "Offline TV"}])
            page, refresh = self.dvr_outputs(browser, clients=lambda: {"clients": [next(states)]})
            row = page.locator('[data-dvrclient="a"]')
            row.focus()
            refresh("clients")
            page.get_by_text("Offline TV", exact=True).wait_for()
            self.assert_focused(row)
            row.evaluate("""row => {
                row.click();
                const alias = document.querySelector('[data-dvrf="alias"]');
                alias.focus();
                alias.value = "Early edit";
                alias.setSelectionRange(3, 3);
                alias.dispatchEvent(new Event("input", {bubbles: true}));
            }""")
            page.locator('[data-dvrf="key"]').wait_for()
            alias = page.locator('[data-dvrf="alias"]')
            self.assertEqual(alias.input_value(), "Early edit")
            self.assertEqual(alias.evaluate("s => [s.selectionStart, s.selectionEnd]"), [3, 3])
            self.assert_focused(alias)
            page.route("**/api/dvr/clients/a/settings?*", lambda route: route.fulfill(status=503, json={"error": "gone"}))
            page.locator('[data-dvract="setting"]').evaluate("""button => {
                button.click();
                document.querySelector('[data-dvrf="value"]').focus();
            }""")
            page.locator('[data-dvrf="key"]').wait_for(state="detached")
            self.assert_focused(page.locator('[data-dvradmin-refresh="clients"]'))

    def test_catalog_image_error_reaches_the_station_lookup(self):
        with chromium() as browser:
            page = browser.new_page()
            page.route("**/*", fixture)
            page.route("https://images.test/missing", lambda route: route.fulfill(status=404, body=""))
            page.route("https://images.test/station", lambda route: route.fulfill(
                content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" width="12" height="8"/>'))
            page.route("**/api/**", lambda route: route.fulfill(json={
                "total": 1, "items": [{"provider": "test", "stream_id": "8", "tvg_id": "KXYZ.us",
                                       "logo": "https://images.test/station"}]}))
            page.goto("http://coax.test/")
            page.evaluate("""async () => (await import('/pages/channels.js')).testCatalog({
                name: "IND-KXYZ", provider: "test", stream_id: "7", logo: "https://images.test/missing"
            })""")
            page.wait_for_function("""() => document.querySelector('#catList .cat-row img')?.naturalWidth === 12""",
                                   timeout=5000)
            self.assertEqual(page.locator("#catList .cat-row img").get_attribute("src"), "https://images.test/station")

    def test_rendered_dialog_labels(self):
        with chromium() as browser:
            page = browser.new_page()
            page.route("**/*", fixture)
            for kind, count in (("xtream", 10), ("m3u", 8)):
                page.goto("http://coax.test/")
                page.evaluate("""async type => {
                    const {editModal} = await import('/pages/providers.js');
                    editModal({name:"QA", type, lines:[{}, {}]});
                }""", kind)
                fields = page.locator("#fLines input[data-f]")
                self.assertEqual(fields.count(), count)
                self.assertTrue(fields.evaluate_all("""fields => fields.every(el =>
                    el.id && el.labels.length === 1 && el.labels[0].textContent.trim() &&
                    document.querySelectorAll('#' + CSS.escape(el.id)).length === 1)"""))
            page.goto("http://coax.test/")
            page.evaluate("async () => (await import('/pages/channels.js')).testGuide()")
            self.assertEqual(page.locator("#xmSrc").get_attribute("aria-label"), "XMLTV source")

    @unittest.skipUnless(NODE, "needs Node")
    def test_catalog_row_is_the_only_interactive_checkbox(self):
        run_page(self, "channels", r"""
const setPageBox = () => {}, rangeKeys = (_, anchor, key) => [key];
const list = {classList: {toggle() {}}, querySelector() {}};
root = {querySelector: selector => selector === "#catList" ? list : null};
S = freshState();
S.cat.items = [{provider: "p", stream_id: 7, name: "News"}];
S.cat.total = 1;
renderCatalogList();
for (const checked of [false, true, false]) {
    const [, row, key, body] = list.innerHTML.match(/<div ([^>]*data-k="([^"]*)"[^>]*)>([\s\S]*?)<\/div>/);
    assert.match(row, /role="checkbox"/);
    assert.match(row, /tabindex="0"/);
    assert(row.includes('aria-checked="' + checked + '"'));
    const inputs = body.match(/<input [^>]*>/g);
    assert.equal(inputs.length, 1);
    assert.match(inputs[0], /type="checkbox"/);
    assert.match(inputs[0], /\bdisabled\b/);
    assert.match(inputs[0], /aria-hidden="true"/);
    assert.equal(/\bchecked\b/.test(inputs[0]), checked);
    toggleCatalogRow({dataset: {k: key}}, false);
}
""")

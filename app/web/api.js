// Every server endpoint the UI uses lives here, so a route change is a one-line fix.
// Responses are normalized loosely (the UI accepts a bare array or an object wrapper).

const enc = encodeURIComponent;
const dvrPath = (path, dvr) => dvr ? `${path}?dvr=${enc(dvr)}` : path;

function qs(params) {
  const parts = [];
  for (const [k, v] of Object.entries(params || {})) {
    if (v === undefined || v === null || v === "") continue;
    if (Array.isArray(v)) v.forEach((x) => parts.push(`${enc(k)}=${enc(x)}`));
    else parts.push(`${enc(k)}=${enc(v)}`);
  }
  return parts.length ? `?${parts.join("&")}` : "";
}

export const routes = {
  config: () => "/api/config",
  eventLeagues: () => "/api/event-leagues",
  providers: () => "/api/providers",
  provider: (id, force) => `/api/providers/${enc(id)}${qs({ force: force ? 1 : "" })}`,
  providerTestDraft: () => "/api/providers/test",
  providersReorder: () => "/api/providers/reorder",
  providerTest: (id) => `/api/providers/${enc(id)}/test`,
  providerRefresh: (id) => `/api/providers/${enc(id)}/refresh?wait=1`,
  providerSources: (id) => `/api/providers/${enc(id)}/sources`,
  providerGroups: (id) => `/api/providers/${enc(id)}/groups`,
  providerVod: (id, refresh) => `/api/providers/${enc(id)}/vod${refresh ? "?refresh=1" : ""}`,
  providerVodSync: (id) => `/api/providers/${enc(id)}/vod/sync`,
  // {provider, group, q, offset, limit, all_groups}
  streams: (p) => `/api/catalog/streams${qs(p)}`,
  channels: () => "/api/channels",
  channel: (id) => `/api/channels/${enc(id)}`,
  channelStreams: (id) => `/api/channels/${enc(id)}/streams`,
  channelsBulkAdd: () => "/api/channels/bulk-add",
  channelsBulkUpdate: () => "/api/channels/bulk-update",
  channelsBulkDelete: () => "/api/channels/bulk-delete",
  channelsReorder: () => "/api/channels/reorder",
  channelsStreamOrders: () => "/api/channels/stream-orders",
  lineupView: () => "/api/lineupview",
  channelsAutonumber: () => "/api/channels/auto-number",
  channelsApply: () => "/api/channels/apply",
  automatchStart: () => "/api/automatch/start",
  automatchJob: (result) => `/api/automatch/job${result ? "?result=1" : ""}`,
  suggestions: () => "/api/suggestions",
  ondemand: () => "/api/ondemand",
  ondemandTitles: (p) => `/api/ondemand/titles${qs(p)}`,
  ondemandDraft: () => "/api/ondemand/draft",
  ondemandSave: () => "/api/ondemand/save",
  ondemandAddAll: () => "/api/ondemand/add-all",
  ondemandPreview: () => "/api/ondemand/preview",
  plexStatus: () => "/api/plex/status",
  plexConnect: () => "/api/plex/connect",
  plexConnectPoll: (pin) => `/api/plex/connect/${enc(pin)}`,
  plexDisconnect: () => "/api/plex/disconnect",
  jellyfinStatus: () => "/api/jellyfin/status",
  jellyfinSync: () => "/api/jellyfin/sync",
  jellyfinConnect: () => "/api/jellyfin/connect",
  jellyfinConnectPoll: (id) => `/api/jellyfin/connect/${enc(id)}`,
  jellyfinDisconnect: () => "/api/jellyfin/disconnect",
  jellyfinCheck: () => "/api/jellyfin/check",
  jellyfinRemove: () => "/api/jellyfin/remove",
  embyStatus: () => "/api/emby/status",
  embySync: () => "/api/emby/sync",
  embyCheck: () => "/api/emby/check",
  embyRemove: () => "/api/emby/remove",
  guide: () => "/api/guide",
  guideSources: () => "/api/guide/sources",
  guidePlex: () => "/api/guide/plex",
  guideZap2it: () => "/api/guide/zap2it",
  guideZap2itProviders: (p) => `/api/guide/zap2it/providers${qs(p)}`,
  // Both take the filters {q, source, collection, favorites, hd, all_groups} and {offset, limit}; on/off ones are 1 or "".
  // The grid also {start} or {day, time}, and {hours}.
  guideGrid: (p) => `/api/guide/grid${qs(p)}`,
  guideAirings: (p) => `/api/guide/airings${qs(p)}`,
  guideAiring: (p) => `/api/guide/airing${qs(p)}`,
  guideAdd: (p) => `/api/guide/add${qs(p)}`,
  guideBackupTargets: (p) => `/api/guide/backup-targets${qs(p)}`,
  // Sports page (read-only): the sport, country and league tree; a league's teams and games; a team's games, next 7 days.
  sports: () => "/api/sports",
  sportsLeague: (key) => `/api/sports/league${qs({ key })}`,
  sportsTeam: (key) => `/api/sports/team${qs({ key })}`,
  // offseason: leagues and sports with no games in the 14 days listed too
  sportsSearch: (q, offseason, all) => `/api/sports/search${qs({ q, offseason: offseason ? 1 : null, all: all ? 1 : null })}`,
  sportsFilter: () => "/api/sports/filter",
  sportsDay: (date, sport, offseason) => `/api/sports/day${qs({ date, sport, offseason: offseason ? 1 : null })}`,
  sportsBrowse: (sport, offseason) => `/api/sports/browse${qs({ sport, offseason: offseason ? 1 : null })}`,
  sportsPin: () => "/api/sports/pin",
  sportsGuide: () => "/api/sports/guide",
  sportsRecord: () => "/api/sports/record",
  sportsLimit: () => "/api/sports/limit",
  guideWatch: (row) => `/api/guide/watch${qs({ row })}`,
  // The browser player (pages/watch.js): {row, provider and stream_id or device and number, wid, format} for the stream; a watch's state and its stop by wid.
  watch: (p) => `/api/watch${qs(p)}`,
  // {state: "playing" | "ended", reason, how, source: {video, height, fps, audio}}; 404 for an unknown wid
  watchState: (wid) => `/api/watch/${enc(wid)}`,
  watchStop: (wid) => `/api/watch/${enc(wid)}/stop`,
  // {row, provider and stream_id or device and number}: a one-entry .m3u for VLC
  watchM3u: (p) => `/api/watch.m3u${qs(p)}`,
  gracenoteSearch: (q, local, deep) => `/api/gracenote/search${qs(local ? { q, local: 1 } : deep ? { q, deep: 1 } : { q })}`,
  gracenoteSuggest: (p) => `/api/gracenote/suggest${qs(p)}`,
  tvLineups: () => "/api/gracenote/tv-lineups",
  gracenoteBulkSuggest: () => "/api/gracenote/bulk-suggest",
  xmltvIds: (provider, q, limit = 200, context = "") => `/api/xmltv/ids${qs({ provider, q, limit, context })}`,
  lineups: () => "/api/lineups",
  lineup: (id) => `/api/lineups/${enc(id)}`,
  lineupDvr: (id) => `/api/lineups/${enc(id)}/dvr`,
  lineupDvrSync: (id) => `/api/lineups/${enc(id)}/dvr/sync`,
  lineupJellyfin: (id) => `/api/lineups/${enc(id)}/jellyfin`,
  lineupJellyfinSync: (id) => `/api/lineups/${enc(id)}/jellyfin/sync`,
  lineupJellyfinRemove: (id) => `/api/lineups/${enc(id)}/jellyfin/remove`,
  lineupEmby: (id) => `/api/lineups/${enc(id)}/emby`,
  lineupEmbySync: (id) => `/api/lineups/${enc(id)}/emby/sync`,
  lineupEmbyRemove: (id) => `/api/lineups/${enc(id)}/emby/remove`,
  jellyfinLiveSync: () => "/api/jellyfin/live/sync",
  embyLiveSync: () => "/api/emby/live/sync",
  lineupCollections: (id) => `/api/lineups/${enc(id)}/collections`,
  lineupMatch: (id) => `/api/lineups/${enc(id)}/match`,
  collectionMode: () => "/api/collections/mode",
  status: () => "/api/status",
  egress: () => "/api/egress",
  egressTest: () => "/api/egress/test",
  egressEndpointTest: () => "/api/egress/endpoint/test",
  egressApply: () => "/api/egress/apply",
  network: () => "/api/network",
  backups: () => "/api/backups",
  backup: (name) => `/api/backups/${encodeURIComponent(name)}`,
  log: (since, limit = 500) => `/api/log${qs({ since, limit })}`,
  // Output URLs (not JSON) shown on the Lineups page.
  outputM3u: (lineup) => `/output/m3u/${enc(lineup)}.m3u`,
  livetvM3u: (lineup) => `/livetv/${enc(lineup)}.m3u`,
  outputXmltv: (lineup) => `/output/xmltv/${enc(lineup)}.xml`,
  hdhr: (lineup) => `/hdhr/${enc(lineup)}`,
};

export class ApiError extends Error {
  constructor(message, status, body) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

// One fetch pipeline for request() and postFormData(): same timeout abort, same
// network-failure wording, same JSON-or-text parsing, same 401 sign-in redirect and
// same error shape. Callers differ only in the init they build (and their default timeout).
async function send(url, init, timeout) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  let res;
  let text;
  try {
    res = await fetch(url, { ...init, signal: ctrl.signal, cache: "no-store" });
    text = await res.text();   // timeout covers the body too: a trickling answer still aborts
  } catch (e) {
    const msg = e.name === "AbortError" ? "The server took too long to answer." : "Could not reach the coax server.";
    throw new ApiError(msg, 0, null);
  } finally {
    clearTimeout(timer);
  }
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = text; }
  }
  if (res.status === 401 && !url.startsWith("/api/auth/")) {
    // Signed out (or the session ended): the sign-in page brings the browser back here afterwards.
    location.href = "/login.html?next=" + encodeURIComponent(location.pathname + location.hash);
  }
  if (!res.ok) {
    const msg = (data && typeof data === "object" && (data.error || data.message)) || (typeof data === "string" && data.slice(0, 200)) || `${res.status} ${res.statusText}`;
    throw new ApiError(msg, res.status, data);
  }
  return data;
}

async function request(method, url, body, { timeout = 30000 } = {}) {
  return send(url, {
    method,
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  }, timeout);
}

const get = (u, o) => request("GET", u, undefined, o);
const post = (u, b, o) => request("POST", u, b === undefined ? {} : b, o);
const put = (u, b, o) => request("PUT", u, b, o);
const del = (u, o) => request("DELETE", u, undefined, o);

// Multipart POST (the backup restore upload): same pipeline as post() (shared send()),
// but the FormData body goes as-is — no JSON Content-Type — so the browser sets the
// multipart content type and boundary itself.
async function postFormData(url, formData, { timeout = 600000 } = {}) {
  return send(url, { method: "POST", body: formData }, timeout);
}

// Accept [..] or {key: [..]} or {items: [..]}.
export function list(data, key) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") {
    if (key && Array.isArray(data[key])) return data[key];
    for (const k of ["items", "results", "data"]) if (Array.isArray(data[k])) return data[k];
  }
  return [];
}

export const api = {
  me: () => get("/api/auth/me"),
  account: () => get("/client/v1/me"),
  testMail: (body) => post("/api/mail/test", body, { timeout: 90000 }),
  logout: () => post("/api/auth/logout", {}),
  users: () => get("/api/users"),
  addUser: (name, password, role) => post("/api/users", { name, password, role }),
  deleteUser: (name) => del(`/api/users/${encodeURIComponent(name)}`),
  newAppPassword: (name) => post(`/api/users/${encodeURIComponent(name)}/app-password`, {}),
  revokeAppPassword: (name) => del(`/api/users/${encodeURIComponent(name)}/app-password`),
  setUserPin: (name, pin) => put(`/api/users/${encodeURIComponent(name)}/pin`, { pin }),
  clearUserPin: (name) => del(`/api/users/${encodeURIComponent(name)}/pin`),
  saveUser: (id, fields) => put(`/api/users/${encodeURIComponent(id)}`, fields),
  addProfile: (id, name) => post(`/api/users/${encodeURIComponent(id)}/profiles`, { name }),
  saveProfile: (id, pid, fields) => put(`/api/users/${encodeURIComponent(id)}/profiles/${encodeURIComponent(pid)}`, fields),
  deleteProfile: (id, pid) => del(`/api/users/${encodeURIComponent(id)}/profiles/${encodeURIComponent(pid)}`),
  devices: () => get("/api/devices"),
  userDevices: (id) => get(`/api/devices?user=${encodeURIComponent(id)}`),
  revokeDevice: (id) => del(`/api/devices/${encodeURIComponent(id)}`),
  renameDevice: (id, name) => put(`/api/devices/${encodeURIComponent(id)}`, { name }),
  invites: () => get("/api/invites"),
  addInvite: (fields) => post("/api/invites", fields),
  deleteInvite: (id) => del(`/api/invites/${encodeURIComponent(id)}`),
  emailInvite: (id) => post(`/api/invites/${encodeURIComponent(id)}/email`, {}, { timeout: 90000 }),   // as testMail
  audit: (limit = 500) => get(`/api/audit?limit=${limit}`),
  tunnel: () => get("/api/tunnel"),
  saveTunnel: (body) => put("/api/tunnel", body),
  testTunnel: (body) => post("/api/tunnel/test", body),
  connectTunnel: (body) => post("/api/tunnel/connect", body),
  homeHttps: () => get("/api/home-https"),
  saveHomeHttps: (hostname) => put("/api/home-https", { hostname }),
  getConfig: () => get(routes.config()),
  eventLeagues: () => get(routes.eventLeagues()),
  putConfig: (cfg) => put(routes.config(), cfg),

  listProviders: async () => list(await get(routes.providers()), "providers"),
  createProvider: (p) => post(routes.providers(), p),
  getSources: (id) => get(routes.providerSources(id)),
  saveSources: (id, body) => put(routes.providerSources(id), body),
  reorderProviders: (ids) => post(routes.providersReorder(), { ids }),
  updateProvider: (id, p) => put(routes.provider(id), p),
  deleteProvider: (id, force = false) => del(routes.provider(id, force)),
  testDraft: (p) => post(routes.providerTestDraft(), p, { timeout: 60000 }),
  testProvider: (id) => post(routes.providerTest(id), {}, { timeout: 60000 }),
  refreshProvider: (id) => post(routes.providerRefresh(id), { wait: true }, { timeout: 300000 }),
  getGroups: (id) => get(routes.providerGroups(id), { timeout: 120000 }),
  setGroups: (id, groups, eventGroups, { dryRun = false, tvOnlyChanges } = {}) =>
    put(routes.providerGroups(id) + (dryRun ? '?dry_run=1' : ''), {
      groups, event_groups: eventGroups, tv_only_changes: tvOnlyChanges,
    }),
  getVod: (id, refresh = false) => get(routes.providerVod(id, refresh), { timeout: 600000 }),
  setVod: (id, picks) => put(routes.providerVod(id), picks, { timeout: 600000 }),
  syncVod: (id) => post(routes.providerVodSync(id), {}),

  streams: (params) => get(routes.streams(params)),

  listChannels: async () => list(await get(routes.channels()), "channels"),
  getChannel: (id) => get(routes.channel(id)),
  createChannel: (c) => post(routes.channels(), c),
  updateChannel: (id, c) => put(routes.channel(id), c),
  setFeedDisabled: (id, b) => post(`${routes.channel(id)}/feed`, b),
  switchFeed: (id, b) => post(`${routes.channel(id)}/switch`, b, { timeout: 45000 }),
  unblockFeed: (id, b) => post(`${routes.channel(id)}/unblock`, b),
  stopStream: (b) => post("/api/status/stop", b),
  dvrMonitor: () => get("/api/dvr/monitor", { timeout: 10000 }),
  dvrStopPlayback: (key) => post("/api/dvr/monitor/stop", { key }),
  dvrJob: (op, id) => post(`/api/dvr/jobs/${op}`, { id }),
  dvrHistory: (p) => get(`/api/dvr/history?${new URLSearchParams(p)}`),
  // Channels DVR admin reads (app.dvradmin via the h_dvradm_* routes): on-demand per click, no caching.
  dvrBackups: (dvr) => get(dvrPath("/api/dvr/backups", dvr), { timeout: 15000 }),
  dvrClients: (dvr) => get(dvrPath("/api/dvr/clients", dvr), { timeout: 15000 }),
  dvrClientSettings: (cid, dvr) => get(dvrPath(`/api/dvr/clients/${enc(cid)}/settings`, dvr), { timeout: 15000 }),
  dvrTrash: (dvr) => get(dvrPath("/api/dvr/trash", dvr), { timeout: 15000 }),
  dvrMissing: (dvr) => get(dvrPath("/api/dvr/missing", dvr), { timeout: 15000 }),
  dvrFrames: (dvr) => get(dvrPath("/api/dvr/frames", dvr), { timeout: 15000 }),
  // DVR admin writes: the buttons in Settings > Outputs (settings.js dvrAdminAct), admins only.
  // guide-force runs with the server's 30 s refresh timeout; other actions can take longer still, so the
  // browser budget (75 s) must outlast the server's or a started action reads as failed.
  dvrMaintenance: (action, body = {}, dvr) => post(dvrPath(`/api/dvr/maintenance/${action}`, dvr), body, { timeout: 75000 }),
  dvrRenameClient: (cid, alias, dvr) => post(dvrPath("/api/dvr/clients/rename", dvr), { cid, alias }, { timeout: 15000 }),
  dvrRemoveClient: (cid, dvr) => post(dvrPath("/api/dvr/clients/remove", dvr), { cid, confirm: true }, { timeout: 15000 }),
  // value null = restore default/inherit (DELETE upstream); "" = set empty (bare PUT). JSON.stringify keeps both.
  dvrSetClientSetting: (cid, key, value, dvr) => post(dvrPath("/api/dvr/clients/setting", dvr), { cid, key, value }, { timeout: 15000 }),
  // Copy/reset write once per currently-set key (up to the 134-key catalog), so their budget has to cover
  // N sequential DVR writes, not one.
  dvrCopyClientSettings: (src, dst, dvr) => post(dvrPath("/api/dvr/clients/copy", dvr), { src, dst }, { timeout: 300000 }),
  dvrResetClientSettings: (cid, dvr) => post(dvrPath("/api/dvr/clients/reset", dvr), { cid }, { timeout: 300000 }),
  dvrSetSidebar: (cid, items, dvr) => post(dvrPath("/api/dvr/clients/sidebar", dvr), { cid, items }, { timeout: 15000 }),
  dvrSetChannelCollections: (cid, slugs, dvr) => post(dvrPath("/api/dvr/clients/channelcollections", dvr), { cid, slugs }, { timeout: 15000 }),
  // Backup writes. Create can zip the whole database (core timeout 120 s); a restore bounces
  // the DVR and polls until it answers (core up to 300 s), hence the long timeouts. Download
  // is a plain href for an <a download>, not a fetch.
  dvrBackupCreate: (dvr) => post(dvrPath("/api/dvr/backups/create", dvr), {}, { timeout: 150000 }),
  dvrBackupDownloadURL: (name, dvr) => `/api/dvr/backups/download?name=${enc(name)}${dvr ? `&dvr=${enc(dvr)}` : ""}`,
  dvrBackupDelete: (name, dvr) => post(dvrPath("/api/dvr/backups/delete", dvr), { name, confirm: true }, { timeout: 15000 }),
  dvrBackupRestore: (name, dvr) => post(dvrPath("/api/dvr/backups/restore", dvr), { name, confirm: true }, { timeout: 330000 }),
  dvrBackupUpload: (formData, dvr) => postFormData(dvrPath("/api/dvr/backups/restore/upload", dvr), formData),
  deleteChannel: (id) => del(routes.channel(id)),
  setChannelStreams: (id, streams, mode = "replace") => post(routes.channelStreams(id), { streams, mode }),
  bulkAdd: (body) => post(routes.channelsBulkAdd(), body),
  bulkUpdate: (ids, set) => post(routes.channelsBulkUpdate(), { ids, set }),
  bulkDelete: (ids) => post(routes.channelsBulkDelete(), { ids }),
  reorder: (ids) => post(routes.channelsReorder(), { ids }),
  lineupView: () => get(routes.lineupView(), { timeout: 60000 }),
  // items: [{id, was: [ref], streams: [ref]}], ref {provider, stream_id}; {updated: [ids], stale: [ids]}
  streamOrders: (items) => post(routes.channelsStreamOrders(), { items }),
  autonumber: (body) => post(routes.channelsAutonumber(), body),
  // Auto-match runs as a background job (start + poll): {channel_id: {guide: [...], backups: [...]}}
  automatchStart: (ids) => post(routes.automatchStart(), { ids }),
  automatchJob: (result = false) => get(routes.automatchJob(result), { timeout: 10000 }),
  suggestions: () => get(routes.suggestions()),
  saveSuggestions: (draft) => put(routes.suggestions(), draft),

  ondemand: () => get(routes.ondemand(), { timeout: 60000 }),
  ondemandTitles: (p) => get(routes.ondemandTitles(p), { timeout: 60000 }),
  ondemandDraft: () => get(routes.ondemandDraft()),
  saveOndemandDraft: (d) => put(routes.ondemandDraft(), d),
  ondemandSave: (b) => post(routes.ondemandSave(), b, { timeout: 60000 }),
  ondemandAddAll: (b) => post(routes.ondemandAddAll(), b, { timeout: 60000 }),
  ondemandPreview: (b) => post(routes.ondemandPreview(), b, { timeout: 60000 }),
  plexStatus: () => get(routes.plexStatus()),
  // {pin_id, auth_url}: a plex.tv sign-in for the user to finish in a new tab
  plexConnect: () => post(routes.plexConnect(), {}, { timeout: 30000 }),
  // {state: "waiting" | "done" | "error", message}
  plexConnectPoll: (pin) => get(routes.plexConnectPoll(pin), { timeout: 30000 }),
  // {message}: Coax leaves the Plex account (plex.tv device removed) and stops serving until the next Connect
  plexDisconnect: () => post(routes.plexDisconnect(), {}, { timeout: 30000 }),
  // {enabled, reachable, libraries, files, last_sync, error}
  // Status makes one upstream read (5 s for Jellyfin/Emby reachability); the browser budget outlasts it.
  jellyfinStatus: () => get(routes.jellyfinStatus(), { timeout: 75000 }),
  jellyfinSync: () => post(routes.jellyfinSync(), {}),
  // {id, code}: a Quick Connect code to enter in a Jellyfin app
  jellyfinConnect: (url) => post(routes.jellyfinConnect(), { url }, { timeout: 30000 }),
  // {state: "waiting" | "done" | "error", message, user}
  jellyfinConnectPoll: (id) => get(routes.jellyfinConnectPoll(id), { timeout: 30000 }),
  jellyfinDisconnect: () => post(routes.jellyfinDisconnect(), {}),
  // {ok, message}
  jellyfinCheck: () => post(routes.jellyfinCheck(), {}, { timeout: 30000 }),
  jellyfinRemove: () => post(routes.jellyfinRemove(), {}, { timeout: 600000 }),
  // Emby: the same as Jellyfin, without Quick Connect
  embyStatus: () => get(routes.embyStatus(), { timeout: 75000 }),
  embySync: () => post(routes.embySync(), {}),
  embyCheck: () => post(routes.embyCheck(), {}, { timeout: 30000 }),
  embyRemove: () => post(routes.embyRemove(), {}, { timeout: 600000 }),
  // {channels: [{id, guide: {...}, streams: [...]}]}
  applyChannels: (channels) => post(routes.channelsApply(), { channels }, { timeout: 60000 }),

  guide: () => get(routes.guide()),
  // {dvr, own: [source rows], fastchannels, events, no_guide, xmltv_none, lineups}: where each listed channel's guide comes from
  guideSources: () => get(routes.guideSources()),
  // {enabled, connected, region, stations, matched: [{id, name, station}], suggested: [...], different, none, waiting}
  guidePlex: () => get(routes.guidePlex()),
  guideZap2it: () => get(routes.guideZap2it()),
  guideZap2itProviders: (p) => get(routes.guideZap2itProviders(p)),
  guideGrid: (p) => get(routes.guideGrid(p)),
  sports: () => get(routes.sports()),
  sportsLeague: (key) => get(routes.sportsLeague(key)),
  sportsTeam: (key) => get(routes.sportsTeam(key)),
  // {leagues: [{key, name, sport, country, games}], teams: [{key, name, sport, country, league_names}]}, 50 of each at most
  // all: past the page's filter (the filter's own pickers)
  sportsSearch: (q, offseason, all) => get(routes.sportsSearch(q, offseason, all)),
  // {filter: {sports|regions|countries|leagues|teams: {mode: all|only|never, items}}, names: {key: {name, sport, country}}, sports, regions, countries: [{country, region}]}
  sportsFilter: () => get(routes.sportsFilter()),
  // one change on the server's current filter: {dimension, mode} or {dimension, item, on}; 200 {filter}
  sportsFilterSave: (change) => post(routes.sportsFilter(), change),
  sportsLimitSave: (limit) => post(routes.sportsLimit(), { limit }),
  // {date, sport, days: [{date, games}] x14, leagues: [{key, name, country, kind, logo, in_guide, games}], sports: [{sport, pinned, games}], counter: {used, limit}}
  sportsDay: (date, sport, offseason) => get(routes.sportsDay(date, sport, offseason)),
  // {sport, countries: [{country, leagues: [{key, name, kind, in_guide, games, teams: [{key, name, logo, in_guide, games}]}]}]}
  sportsBrowse: (sport, offseason) => get(routes.sportsBrowse(sport, offseason)),
  sportsPin: (sport, pinned) => post(routes.sportsPin(), { sport, pinned }),
  // a league or team pinned first on the Sports page (page only): 200 {favorites: [{kind, key}]}
  sportsFavorite: (kind, key, pinned) => post(routes.sportsPin(), { kind, key, pinned }),
  // 200 {guide, counter}; 409 {error, window, count} when a local day would pass the limit
  // sessions: for a motorsport league, those of practice, sprint, qualifying, race it is followed for
  sportsGuide: (kind, key, on, sessions) => post(routes.sportsGuide(), sessions ? { kind, key, on, sessions } : { kind, key, on }),
  // 200 {record: null | {state: held, scheduled or failed, error}, counter}; 409 like sportsGuide; 502 when a cancel cannot reach Channels DVR
  sportsRecord: (key, on) => post(routes.sportsRecord(), { key, on }),
  guideAirings: (p) => get(routes.guideAirings(p)),
  // {row, start, title, subtitle, ...filters, q}: one of guideAirings' items, or a program of the grid; 404 when gone
  guideAiring: (p) => get(routes.guideAiring(p)),
  // {provider, stream_id}: {name, event, choices: [{label, guide}], lineups: [{id, name, guide, default}]}; event: the
  // guide is one coax writes from the stream's name
  guideAddOptions: (p) => get(routes.guideAdd(p)),
  // {provider, stream_id, name, lineup, guide}: the channel; 409 with err.body {channel_id, channel_name, state} when the stream is on one
  guideAdd: (body) => post(routes.guideAdd(), body),
  // {provider, stream_id}: {channels: [{id, number, name, reason}]}, likely ones first
  guideBackupTargets: (p) => get(routes.guideBackupTargets(p)),
  // The Watch dialog's header and what the row can play; 404 when the row is gone
  guideWatch: (row) => get(routes.guideWatch(row)),

  gracenoteSearch: async (q, local = false, deep = false) => list(await get(routes.gracenoteSearch(q, local, deep), { timeout: local ? 15000 : deep ? 90000 : 30000 }), "results"),
  gracenoteSuggest: (p) => get(routes.gracenoteSuggest(p), { timeout: 60000 }),
  xmltvIds: async (provider, q, context = "") => list(await get(routes.xmltvIds(provider, q, 200, context)), "items"),

  listLineups: async () => list(await get(routes.lineups()), "lineups"),
  tvLineups: async () => list(await get(routes.tvLineups(), { timeout: 30000 }), "lineups"),
  // A new TV lineup can need the region station index before its first sync.
  createLineup: (l) => post(routes.lineups(), l, { timeout: l.number_lineup ? 35000 : undefined }),
  updateLineup: (id, l) => put(routes.lineup(id), l, { timeout: l.number_lineup ? 35000 : undefined }),
  // Deleting a lineup also removes its live objects from Jellyfin/Emby (two upstream deletes in
  // sequence under their locks), so the browser budget has to cover that server-side work.
  deleteLineup: (id) => del(routes.lineup(id), { timeout: 300000 }),
  // {key, dvr, last_sync, guide_refresh_error, defaults, dvr_url_set, base_url_set, in_dvr, source, error}
  lineupDvr: (id) => get(routes.lineupDvr(id), { timeout: 15000 }),
  // body {guide, limit, numbering, start_number, logos, name}
  addLineupToDvr: (id, opts) => post(routes.lineupDvr(id), opts, { timeout: 90000 }),
  syncLineupDvr: (id) => post(routes.lineupDvrSync(id), {}, { timeout: 90000 }),
  // Live TV in Jellyfin/Emby: the same per-lineup shape as Channels DVR, plus an explicit Remove.
  // The status read asks the server once (30 s upstream budget for Jellyfin; Emby's 401/403 probe
  // can take a second 30 s, so the browser allows 75 s); add/sync may save two
  // records at 120 s each plus programme polling, and remove deletes two records in sequence:
  // the browser budget must outlast the server's or a live save is reported as failed while
  // it is still running. (The server caps each tuner/guide POST at LIBRARY_TIMEOUT = 120 s.)
  lineupJellyfin: (id) => get(routes.lineupJellyfin(id), { timeout: 75000 }),
  addLineupToJellyfin: (id) => post(routes.lineupJellyfin(id), {}, { timeout: 30000 }),   // add is async now (queued; the sync pass provisions)
  syncLineupJellyfin: (id) => post(routes.lineupJellyfinSync(id), {}, { timeout: 600000 }),
  removeLineupJellyfin: (id) => post(routes.lineupJellyfinRemove(id), {}, { timeout: 300000 }),
  lineupEmby: (id) => get(routes.lineupEmby(id), { timeout: 75000 }),
  addLineupToEmby: (id) => post(routes.lineupEmby(id), {}, { timeout: 30000 }),   // add is async now (queued; the sync pass provisions)
  syncLineupEmby: (id) => post(routes.lineupEmbySync(id), {}, { timeout: 600000 }),
  removeLineupEmby: (id) => post(routes.lineupEmbyRemove(id), {}, { timeout: 300000 }),
  jellyfinLiveSync: () => post(routes.jellyfinLiveSync(), {}),
  embyLiveSync: () => post(routes.embyLiveSync(), {}),
  // Channel collections: the lineup's groups, and switching one on or off. A first switch-on of a name the DVR
  // already has answers 409 with err.body.clash = {name, items}; send it again with clash "shared" or "mine".
  lineupCollections: (id) => get(routes.lineupCollections(id), { timeout: 15000 }),
  setLineupCollection: (id, body) => post(routes.lineupCollections(id), body, { timeout: 30000 }),
  lineupMatch: (id) => get(routes.lineupMatch(id), { timeout: 15000 }),
  startLineupMatch: (id) => post(routes.lineupMatch(id), {}, { timeout: 15000 }),
  setCollectionMode: (body) => post(routes.collectionMode(), body, { timeout: 30000 }),

  status: () => get(routes.status(), { timeout: 8000 }),
  getEgress: () => get(routes.egress()),
  // A measurement walks every provider against every endpoint, one at a time: give it room.
  // A round also samples video through every path, so it can run well past five minutes with several endpoints.
  egressTest: (body) => post(routes.egressTest(), body || {}, { timeout: 1200000 }),
  egressTestEndpoint: (body) => post(routes.egressEndpointTest(), body || {}, { timeout: 180000 }),
  egressApply: (body) => post(routes.egressApply(), body || {}, { timeout: 60000 }),
  // {ip, country, region, city, checked_at, error}
  backups: () => get(routes.backups()),
  backupNow: () => post(routes.backups(), {}),
  backupRestore: (name) => post(`${routes.backup(name)}/restore`, {}),
  backupDelete: (name) => del(routes.backup(name)),
  notifications: () => get("/api/notifications"),
  notificationsRead: () => post("/api/notifications/read", {}),
  report: (texts) => post("/api/report", { texts }, { timeout: 30000 }),
  reports: () => get("/api/reports"),
  reportGet: (id) => get(`/api/reports/${id}`, { timeout: 30000 }),
  reportPosted: (id) => post(`/api/reports/${id}/posted`, {}),
  reportDelete: (id) => del(`/api/reports/${id}`),
  notificationUndo: (id) => post(`/api/notifications/${encodeURIComponent(id)}/undo`, {}),
  notificationDismiss: (id) => post(`/api/notifications/${encodeURIComponent(id)}/dismiss`, {}),
  notificationsClear: () => post("/api/notifications/clear", {}),
  notificationSend: (body) => post("/api/notifications", body),
  notificationDelete: (id) => del(`/api/notifications/${encodeURIComponent(id)}`),
  network: (fresh = false) => get(routes.network() + (fresh ? "?refresh=1" : ""), { timeout: 15000 }),
  version: () => get("/api/version"),
  languages: () => get("/api/languages"),
  log: (since, limit) => get(routes.log(since, limit), { timeout: 8000 }),
};

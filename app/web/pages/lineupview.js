// The Channels page as the lineup Channels DVR has: which rows each tab lists, and the parts of a row that need no
// page state. Pure functions of the /api/lineupview payload and the /api/channels list (no DOM), tested in Node.
import { esc } from "../ui.js";

export const TABS = [["dvr", "In Channels DVR"], ["events", "Event sources"], ["off", "Off / not sent"], ["others", "Other tuners"]];
export const REASONS = {
  event: "Event source", off: "Switched off", providers_off: "Only on providers switched off",
  no_lineup: "In no lineup", lineups_off: "Only in lineups switched off",
};

// The rows of a tab, in the view's order: [{key, channel, row, reason}]. `channel` is the /api/channels entry (null
// for a game channel and for Other tuners), `row` the view's row (null on the event and off tabs). A channel in two
// lineups is two rows with one channel. `lineupId` narrows every tab but Other tuners to one lineup.
export function tabRows(tab, view, channels, lineupId = "") {
  if (tab === "others") return (view.others || []).map((row, i) => ({ key: `other:${i}`, channel: null, row, reason: "" }));
  const byId = new Map(channels.map((c) => [c.id, c]));
  if (tab === "dvr") {
    return (view.rows || []).filter((r) => !lineupId || r.lineup === lineupId)
      .filter((r) => r.channel == null || byId.has(r.channel))    // a channel deleted since the view was read
      .map((row) => ({ key: row.key, channel: row.channel == null ? null : byId.get(row.channel), row, reason: "" }));
  }
  const sent = new Set((view.rows || []).map((r) => r.channel));
  return channels.filter((c) => !sent.has(c.id))
    .map((c) => ({ key: `ch:${c.id}`, channel: c, row: null, reason: (view.not_sent || {})[c.id] || "" }))
    .filter((e) => (tab === "events") === (e.reason === "event"))
    .filter((e) => !lineupId || (e.channel.lineups || []).includes(lineupId));
}

export function tabCounts(view, channels) {
  return Object.fromEntries(TABS.map(([tab]) => [tab, tabRows(tab, view, channels).length]));
}

// One pill per stream, in failover order. The first stream that can play (not disabled) is marked.
export function pillsHtml(channel, providers) {
  const name = (id) => (providers || []).find((p) => p.id === id)?.name || id || "?";
  const streams = channel?.streams || [];
  const first = streams.findIndex((s) => !s.disabled);
  return streams.map((s, i) => {
    const cls = ["ppill", i === first ? "first" : "", s.disabled ? "off" : "", s.missing ? "gone" : ""].filter(Boolean).join(" ");
    const sub = [i === first ? "Plays first" : `Stream ${i + 1}`, name(s.provider), s.disabled && "disabled", s.missing && "vanished from the provider"].filter(Boolean).join(" · ");
    return `<span class="${cls}" data-pop="${esc(s.name || s.stream_id)}" data-pop-sub="${esc(sub)}" data-pop-always>${esc(name(s.provider))}</span>`;
  }).join("");
}

// One badge when a row needs a look, the first that applies: DVR differs, guide doubt, stream vanished, no backup,
// suggestions to review. `pending`: the page's held Auto-match suggestions, a Map by channel id.
const DIFFS = { number: "number", name: "name", station: "station" };
export function rowBadge(entry, pending) {
  const badge = (tone, label, sub) => `<span class="badge ${tone} row-badge" data-pop="${esc(label)}" data-pop-sub="${esc(sub)}" data-pop-always>${esc(label)}</span>`;
  const diff = entry.row?.diff || [];
  if (diff.length) {
    return badge("badge-bad", "DVR differs", diff.includes("missing") ? "Channels DVR does not have this channel yet. Sync the lineup."
      : `Channels DVR has another ${diff.map((d) => DIFFS[d] || d).join(" and ")}. Sync the lineup.`);
  }
  const c = entry.channel;
  if (!c) return "";
  if (c.guide_doubt) return badge("badge-warn", "Guide doubt", c.guide_doubt);
  if (c.missing_streams) return badge("badge-bad", "Stream vanished", `${c.missing_streams} stream${c.missing_streams === 1 ? "" : "s"} vanished from the provider catalog`);
  const playable = (c.streams || []).filter((s) => !s.disabled && !s.missing).length;
  if (!c.event && playable < 2) return badge("", "No backup", "Nothing to fail over to when this stream stops");
  const p = pending?.get(c.id);
  const review = !!(p && (p.guide?.cands?.length || p.backups?.length)) || (!!c.lineup_match && c.enabled === false && !(c.guide || {}).reviewed);
  if (review) return badge("badge-copper", "To review", "Auto-match suggestions wait for Save or Discard");
  return "";
}

// The Channels page as the lineup Channels DVR has: which rows each tab lists, and the parts of a row that need no
// page state. Pure functions of the /api/lineupview payload and the /api/channels list (no DOM, no imports beyond
// ui.js and selection.js's rangeKeys), tested in Node.
import { esc } from "../ui.js";
import { rangeKeys } from "../selection.js";

export const TABS = [["dvr", "In Channels DVR"], ["events", "Event sources"], ["off", "Off / not sent"], ["others", "Other tuners"]];
export const REASONS = {
  event: "Event source", off: "Switched off", providers_off: "Only on providers switched off",
  no_lineup: "In no lineup", lineups_off: "Only in lineups switched off",
  drm_only: "Needs a DRM-capable app",
  tv_only: "Not in the TV lineup",
};

// The rows of a tab, in the view's order: [{key, channel, row, reason}]. `channel` is the /api/channels entry (null
// for a game channel and for Other tuners), `row` the view's row (null on the event and off tabs). A channel in two
// lineups is two rows with one channel. `lineupId` narrows every tab but Other tuners to one lineup. A channel the view
// does not know (added since it was read) is listed at the end of the DVR tab until the next read.
export function tabRows(tab, view, channels, lineupId = "") {
  if (tab === "others") return (view.others || []).map((row, i) => ({ key: `other:${i}`, channel: null, row, reason: "" }));
  const byId = new Map(channels.map((c) => [c.id, c]));
  const sent = new Set((view.rows || []).map((r) => r.channel));
  // A selected lineup can omit a TV-only channel that has a row in another lineup.
  const excluded = view.tv_only_by_lineup?.[lineupId];
  const tvOnly = lineupId && view.tv_only_by_lineup ? new Set(Array.isArray(excluded) ? excluded : []) : null;
  const rest = channels.filter((c) => {
    if (tvOnly && (sent.has(c.id) || view.not_sent?.[c.id] === "tv_only")) return tvOnly.has(c.id);
    return !sent.has(c.id);
  })
    .map((c) => ({ key: `ch:${c.id}`, channel: c, row: null,
      reason: tvOnly?.has(c.id) ? "tv_only" : (view.not_sent || {})[c.id] || "" }))
    .filter((e) => !lineupId || (e.channel.lineups || []).includes(lineupId));
  if (tab === "dvr") {
    return (view.rows || []).filter((r) => !lineupId || r.lineup === lineupId)
      .filter((r) => r.channel == null || byId.has(r.channel))    // a channel deleted since the view was read
      .map((row) => ({ key: row.key, channel: row.channel == null ? null : byId.get(row.channel), row, reason: "" }))
      .concat(rest.filter((e) => !e.reason));
  }
  return rest.filter((e) => e.reason && (tab === "events") === (e.reason === "event"));
}

// The channels of a tab, each once, in its order: what its counters count and bulk actions act on.
export function tabChannels(tab, view, channels, lineupId = "") {
  return [...new Set(tabRows(tab, view, channels, lineupId).map((e) => e.channel).filter(Boolean))];
}

// The first tab (DVR, events, off) with a channel `has(channel)` is true for, or "". `group`, when given, is
// part of the test: a tab whose matches are all in another group does not count.
export function tabWith(view, channels, lineupId, has, group = "") {
  const inGroup = (c) => !group || (c.group || "") === group;
  return ["dvr", "events", "off"].find((tab) => tabChannels(tab, view, channels, lineupId).some((c) => inGroup(c) && has(c))) || "";
}

// A Shift range over the rows on screen, as channel ids: rows from the anchor's row to the clicked one (by row key,
// so a channel's second row in another lineup never stretches the range), each channel once. Without Shift, or with
// the anchor off screen, the clicked row's channel only.
export function rangeIds(entries, anchorKey, key, shift) {
  const keys = rangeKeys(entries.map((e) => e.key), anchorKey, key, shift);
  return [...new Set(entries.filter((e) => keys.includes(e.key)).map((e) => e.channel?.id).filter((id) => id != null))];
}

// Enough digits of the exact binary value to decide one-decimal rounding the server's way
// (server.format_number uses Python's "%.1f": round-half-even on the exact binary value, so 10.25
// saves as 10.2 while Math.round would tie up to 10.3). toFixed(20) exposes the exact value far past
// the rounding digit: the remaining digits compare against a half cleanly (a non-tie double is never
// within 1e-20 of the tie at these magnitudes, and an exact tie terminates well inside 20 digits).
function tenthsOf(v) {
  const n = Number(v);
  if (!Number.isFinite(n) || Math.abs(n) >= 1e15) return Math.round(n * 10);
  const [whole, frac = ""] = Math.abs(n).toFixed(20).split(".");
  let tenths = Number(whole) * 10 + Number(frac[0] || 0);
  const rest = frac.slice(1);
  const half = "5" + "0".repeat(Math.max(0, rest.length - 1));
  if (rest > half || (rest === half && tenths % 2 === 1)) tenths++;
  return n < 0 ? -tenths : tenths;
}

// A channel number as the server saves it (server.format_number): an integer value plain, else one decimal.
export function fmtNumber(v) {
  const n = Number(v);
  if (Number.isInteger(n)) return String(n);
  const t = tenthsOf(n);
  return `${n < 0 ? "-" : ""}${Math.floor(Math.abs(t) / 10)}.${Math.abs(t) % 10}`;   // sign of the value, as Python formats -0.0
}

// A stored number as exact tenths, or null when it is not exactly a one-decimal value: a holder at
// 10.25 must not clash with a given 10.2 merely because both round there (the server saves the
// given value, not the holder's rounding).
function heldTenths(num) {
  const m = /^(-?)(\d+)(?:\.(\d+))?$/.exec(String(num).trim());
  if (!m) return null;
  const frac = m[3] || "";
  if (/[^0]/.test(frac.slice(1))) return null;
  return (m[1] ? -1 : 1) * (Number(m[2]) * 10 + Number(frac[0] || 0));
}

// The numbers Auto-number would give `ids` (start, then step by step, in order; only enabled ones when asked) that
// clash: held by a channel outside the renumbered ones, or given to two of the renumbered ones themselves
// (a step under 0.1 can round two targets to the same one-decimal number the server saves). A number only
// clashes within a lineup both channels share that sends the channels' own numbers: a lineup numbering by
// position (a start number, a TV lineup's numbers, `positional`) sends neither stored number, so neither can
// clash there; targets in disjoint lineups likewise never clash with each other. A selected channel that is
// not renumbered (disabled, with onlyEnabled) keeps its number and can still clash. The server rounds to one
// decimal on save, so 10.04 and a stored 10 are the same number there.
export function numberClashes(ids, channels, start, step, onlyEnabled, positional = new Set()) {
  const byId = new Map(channels.map((c) => [c.id, c]));
  const targets = ids.map((id) => byId.get(id)).filter((c) => c && (!onlyEnabled || c.enabled !== false));
  const renumbered = new Set(targets.map((c) => c.id));
  const storedLineups = (c) => (c.lineups || []).filter((l) => !positional.has(l));
  const sharesStored = (a, b) => storedLineups(a).some((l) => storedLineups(b).includes(l));
  // Event sources hold no number in any output (their games are game channels, whose rows ride
  // along as holders above), so one can never be clashed with.
  // A channel whose streams are all on switched-off providers is sent by no lineup either.
  const allOff = (c) => (c.streams || []).length > 0 && c.streams.every((s) => s.provider_off);
  const holders = channels.filter((c) => !c.event && c.enabled !== false && !allOff(c) && !renumbered.has(c.id) && c.number !== "" && c.number != null);
  const clashes = [];
  // The server saves a running sum (number += step per target), not start + i * step: the two can
  // round differently (1.05 + 0.1 + 0.1 saved as 1.3, where 1.05 + 2 * 0.1 rounds to 1.2), so the
  // check must accumulate exactly as the save does.
  const givens = [], shownList = [];
  for (let v = start, i = 0; i < targets.length; i++, v += step) {
    givens.push(tenthsOf(v));
    shownList.push(fmtNumber(v));
  }
  targets.forEach((t, i) => {
    // An event source sends no number of its own (its games are the game-row holders), so it
    // cannot clash as a target either; its place in the givens above still counts for later targets.
    if (t.event || t.enabled === false || allOff(t)) return;   // unsent by any lineup (disabled, event source, providers off): its given number cannot clash there
    const given = givens[i];
    const shown = shownList[i];
    const held = holders.some((h) => heldTenths(h.number) === given && sharesStored(h, t));
    const doubled = targets.slice(0, i).some((o, j) =>
      !o.event && o.enabled !== false && !allOff(o) && givens[j] === given && sharesStored(o, t));   // an unsent earlier target sends no number either
    if ((held || doubled) && !clashes.includes(shown)) clashes.push(shown);
  });
  return clashes;
}

// Distinct playable feeds after the first: a duplicated copy of the playing stream is no failover.
export function liveBackups(c) {
  const seen = new Set();
  return (c.streams || []).filter(isPlayable).filter((s) => {
    const k = `${s.provider}:${s.stream_id}`;
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  }).slice(1);
}

export function tabCounts(view, channels, lineupId = "") {
  return Object.fromEntries(TABS.map(([tab]) => [tab, tabRows(tab, view, channels, lineupId).length]));
}

// Can this stored stream actually play? Not disabled, not vanished, its provider switched on
// (provider_off, set by the server in the channel payload: playback skips a switched-off provider),
// not one coax never plays from its service (never), and not one FastChannels reports blocked (fc_state), which the server never offers as a new match.
export function isPlayable(s) {
  return !s.disabled && !s.missing && !s.provider_off && !s.fc_state && !s.never;
}

// The hub's feed preference by provider type (app/hub.py _provider_rank): HDHomeRun tuners,
// then FastChannels, then IPTV; within a type the saved order decides.
export function providerRank(type) {
  const t = String(type || "").toLowerCase();
  if (t === "hdhomerun" || t === "dvrhdhr") return 0;
  if (t === "fastchannels") return 1;
  return 2;
}

// The stream the hub tunes first among playable ones, as far as the page can tell without
// Smart Standby's health/block state: provider type first, then saved order. (A blocked or
// just-failed stream can still lose; the saved first stream is not always this one.)
export function effectiveFirst(streams, providers) {
  const typeOf = (id) => (providers || []).find((p) => String(p.id) === String(id))?.type;
  let best = null, bestRank = Infinity;
  for (const s of streams || []) {
    if (!isPlayable(s)) continue;
    const rank = providerRank(typeOf(s.provider));
    if (rank < bestRank) { best = s; bestRank = rank; }
  }
  // Sling, DirecTV and Fubo trade places (fcsources.FILL), so the first of their places goes to the first of them.
  if (best?.fill != null)
    for (const s of streams) if (isPlayable(s) && s.fill < best.fill) best = s;
  return best;
}

// One pill per stream, in failover order. The stream that plays first (by provider type, then
// saved order) is marked.
export function pillsHtml(channel, providers) {
  const name = (id) => (providers || []).find((p) => p.id === id)?.name || id || "?";
  // A FastChannels stream names its source ("FC · DirecTV Stream"): FC's groups are the services it plays
  const label = (s) => (providers || []).find((p) => p.id === s.provider)?.type === "fastchannels" && s.group ? `FC · ${s.group}` : name(s.provider);
  const streams = channel?.streams || [];
  const eff = effectiveFirst(streams, providers);
  const first = eff ? streams.indexOf(eff) : -1;
  return streams.map((s, i) => {
    const cls = ["ppill", i === first ? "first" : "", s.disabled ? "off" : "", s.missing ? "gone" : "", s.fc_state || s.never ? "blocked" : "", s.provider_off ? "prov-off" : ""].filter(Boolean).join(" ");
    const sub = [i === first ? "Plays first" : `Stream ${i + 1}`, name(s.provider), s.disabled && "disabled", s.provider_off && "provider switched off", s.missing && "vanished from the provider", s.fc_state && "blocked by FastChannels", s.never && "never played from this service"].filter(Boolean).join(" · ");
    const note = [i === first ? "plays first" : "", s.disabled ? "disabled" : "", s.provider_off ? "provider off" : "", s.missing ? "vanished" : "", s.fc_state ? "FastChannels blocked" : "", s.never ? "never played" : ""].filter(Boolean).join(", ");
    return `<span class="${cls}" data-pop="${esc(s.name || s.stream_id)}" data-pop-sub="${esc(sub)}" data-pop-always>${esc(label(s))}${note ? ` <span class="sr-only">(${esc(note)})</span>` : ""}</span>`;
  }).join("");
}

// One badge when a row needs a look, the first that applies: DVR differs, guide doubt, stream vanished, no backup,
// suggestions to review. `pending`: the page's held Auto-match suggestions, a Map by channel id.
const DIFFS = { number: "number", name: "name", station: "station" };
export function rowBadge(entry, pending, stale = false) {
  const badge = (tone, label, sub) => `<span class="badge ${tone} row-badge" data-pop="${esc(label)}" data-pop-sub="${esc(sub)}" data-pop-always>${esc(label)}</span>`;
  const diff = entry.row?.diff || [];
  if (diff.length && !stale) {   // a historical diff must not tell the user to Sync against a comparison that is gone
    return badge("badge-bad", "DVR differs", diff.includes("missing") ? "Channels DVR does not have this channel yet. Sync the lineup."
      : `Channels DVR has another ${diff.map((d) => DIFFS[d] || d).join(" and ")}. Sync the lineup.`);
  }
  const c = entry.channel;
  if (!c) return "";
  if (c.guide_doubt) return badge("badge-warn", "Guide doubt", c.guide_doubt);
  if (c.missing_streams) return badge("badge-bad", "Stream vanished", `${c.missing_streams} stream${c.missing_streams === 1 ? "" : "s"} vanished from the provider catalog`);
  if (!c.event && liveBackups(c).length === 0) return badge("", "No backup", "Nothing to fail over to when this stream stops");
  const p = pending?.get(c.id);
  const review = !!(p && (p.guide?.cands?.length || p.backups?.length)) || (!!c.lineup_match && c.enabled === false && !(c.guide || {}).reviewed);
  if (review) return badge("badge-copper", "To review", "Auto-match suggestions wait for Save or Discard");
  return "";
}

// What "use this provider first" would do to `channels` (deduped by String(id), so a channel in two lineups is
// planned once): move the provider's first playable stream to the top, else add its first station match at the
// top, else skip the channel. A channel whose only playable stream from the provider already plays first
// is in neither list; with alternatives it stays in the changes, the picker's default being the stream
// that already plays first (a no-op unless another is chosen).
// Disabled and vanished streams are never candidates; a disabled ref keeps its flag and place. `was` and
// `streams` hold ref objects only ({provider, stream_id, disabled?}); the rest is preview wording.
export function planUseFirst(providerId, channels, matches, providers = []) {
  const pid = String(providerId ?? "");
  const changes = [], skipped = [], seen = new Set();
  const refOf = (s) => ({
    provider: String(s.provider),
    stream_id: String(s.stream_id),
    ...(s.disabled ? {disabled: true} : {})
  });
  const labelOf = (s) => s ? {
    provider: String(s.provider),
    stream_id: String(s.stream_id),
    name: s.name || String(s.stream_id)
  } : null;

  for (const c of channels || []) {
    if (!c || c.id == null || seen.has(String(c.id))) continue;
    seen.add(String(c.id));

    // A stored duplicate (the same ref twice) is planned once: `was` keeps every stored ref, `streams` each key once
    // -- except an already-first default, whose `streams` is `was` exactly (duplicates included), so applying it
    // untouched changes nothing. When one key is stored once disabled and once enabled, the endpoint keeps the
    // enabled copy first and the disabled copy behind it: a reorder never deletes a stored stream.
    const streams = c.streams || [];
    const was = streams.map(refOf);
    const seenKey = new Map();
    for (const s of streams) {
      const k = `${s.provider}:${s.stream_id}`;
      if (!seenKey.has(k) || (seenKey.get(k).disabled && !s.disabled)) seenKey.set(k, s);
    }
    const uniq = streams.filter((s) => seenKey.get(`${s.provider}:${s.stream_id}`) === s);
    const live = uniq.filter((s) => String(s.provider) === pid && isPlayable(s));
    const first = uniq.find(isPlayable) || null;
    // What plays first now and after this proposal, by the hub's type-then-order rule: a
    // cross-type proposal can put the pick first in saved order while another type still
    // plays first — the preview and the success wording must say so.
    const flow = effectiveFirst(uniq, providers) || first;
    const annotate = (change, hydrated) => {
      // The winner is computed from the fully hydrated stream objects (missing/provider_off/
      // fc_state flags intact), never from the serialized refs that will be submitted.
      const win = effectiveFirst(hydrated, providers);
      change.winnerAfter = labelOf(win);
      change.playsFirst = !!win && String(win.provider) === pid && String(win.stream_id) === String(change.to.stream_id);
      change.afterStreams = hydrated;   // the picker and toasts recompute the winner from these
      return change;
    };

    if (live.length) {
      const pick = live[0];
      const alreadyFirst = first &&
          String(first.provider) === pid &&
          String(first.stream_id) === String(pick.stream_id);
      // Already first and no alternative from this provider: nothing to offer. With alternatives the
      // channel still reaches the picker, whose default (choices[0]) is the stream already first;
      // the default change then keeps the stored order exactly (a true no-op), and only choosing
      // another stream in the picker moves one to the top.
      if (alreadyFirst && live.length === 1) continue;

      const rest = uniq.filter((s) => s !== pick).map(refOf);
      const proposed = alreadyFirst ? was : [refOf(pick), ...rest];
      const hydrated = [pick, ...uniq.filter((s) => s !== pick)];
      changes.push(annotate({
        id: c.id,
        name: c.name || "",
        was,
        streams: proposed,
        uniqRefs: uniq.map(refOf),   // the deduplicated refs: the preview picker rebuilds the order from these
        from: labelOf(flow),
        to: labelOf(pick),
        choices: live.map(labelOf)
      }, hydrated));
      continue;
    }

    // A match is added only when the channel has no stream from that provider at all: a disabled or
    // vanished ref counts as having one (the design). That check above is also what keeps a match the
    // channel already holds from being added again, so no per-match held check is needed here.
    if (uniq.some((s) => String(s.provider) === pid)) { skipped.push({id: c.id, name: c.name || ""}); continue; }
    const found = ((matches || {})[String(c.id)] || {})[pid] || [];
    const usable = found.filter((m) => m && m.stream_id != null && m.stream_id !== "");
    if (usable.length) {
      const choices = usable.map((m) => ({
        provider: pid,
        stream_id: String(m.stream_id),
        name: m.name || String(m.stream_id)
      }));
      const proposed = [
        {provider: pid, stream_id: choices[0].stream_id},
        ...uniq.map(refOf)
      ];
      changes.push(annotate({
        id: c.id,
        name: c.name || "",
        was,
        streams: proposed,
        uniqRefs: uniq.map(refOf),
        from: labelOf(flow),
        to: choices[0],
        choices
      }, [{provider: pid, stream_id: choices[0].stream_id, name: choices[0].name, synthetic: true}, ...uniq]));
      continue;
    }

    skipped.push({id: c.id, name: c.name || ""});
  }
  return {changes, skipped};
}

// One grid cell per provider (already the switched-on ones, in order): the provider's first playable stream on
// the channel (a click makes it first; the cell is marked when it already plays first), a + for its first station
// match when the channel has no stream from that provider, else a dash.
export function gridRowHtml(entry, providers, matches) {
  const c = entry?.channel || null;
  const dash = `<td class="grid-cell empty"><span class="faint grid-dash">-</span></td>`;

  return (providers || []).map((p) => {
    if (!c) return dash;
    const pid = String(p.id), pname = p.name || pid;
    const mine = (c.streams || []).filter((s) => String(s.provider) === pid);
    const liveList = mine.filter(isPlayable);
    const live = liveList[0] || null;

    if (live) {
      const isFirst = effectiveFirst(c.streams || [], providers) === live;
      const sub = pname + (liveList.length > 1 ? ` · ${liveList.length} streams` : "");
      const label = live.name || live.stream_id;
      return `<td class="grid-cell${isFirst ? " first" : ""}"><button type="button" class="grid-pick" data-grid-first data-provider="${esc(pid)}" data-stream="${esc(live.stream_id)}" data-pop="${esc(label)}" data-pop-sub="${esc(sub)}" aria-label="Use ${esc(pname)} first for ${esc(c.name || "")}"><span class="ellip">${esc(label)}</span></button></td>`;
    }

    const match = (((matches || {})[String(c.id)] || {})[pid] || [])[0];
    if (!mine.length && match && match.stream_id != null && match.stream_id !== "") {
      const sid = String(match.stream_id), label = match.name || sid;
      return `<td class="grid-cell empty"><button type="button" class="grid-add" data-grid-add data-provider="${esc(pid)}" data-stream="${esc(sid)}" data-pop="${esc(label)}" data-pop-sub="${esc(pname)}" aria-label="Add ${esc(label)} from ${esc(pname)} first for ${esc(c.name || "")}">+</button></td>`;
    }
    return dash;
  }).join("");
}

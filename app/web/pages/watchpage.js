// The Watch page in its own tab: #/watch/<row key, URL-encoded>?provider=<p>&stream_id=<s> (or device and number). The header (logo, name, line) and the player
// only, and it plays on open. app.js hides the sidebar for it (it is not in the nav).
import { api } from "../api.js";
import { esc } from "../ui.js";
import { createPlayer, headHtml, providerOf, feedIdent } from "./watch.js";

// {row, feed, ident} from the address. A row key holds ":" and "/", so it is encoded; a key that does not decode is used
// as it stands. ident is the feed by what it is ({provider, stream_id} or {device, number}), null without one; feed is
// an older address's position, null when missing or bad. Without either it plays the first feed.
export function parseHash(hash) {
  const rest = String(hash || "").replace(/^#\/?watch\/?/i, "");
  const q = rest.indexOf("?");
  const raw = q < 0 ? rest : rest.slice(0, q);
  let row = raw;
  try { row = decodeURIComponent(raw); } catch {}
  let feed = null;
  const said = {};
  for (const part of (q < 0 ? "" : rest.slice(q + 1)).split("&")) {
    const [k, v = ""] = part.split("=");
    if (k === "feed" && /^\d+$/.test(v)) feed = Number(v);
    else if (["provider", "stream_id", "device", "number"].includes(k)) {
      try { said[k] = decodeURIComponent(v); } catch { said[k] = v; }
    }
  }
  const ident = said.provider && said.stream_id ? { provider: said.provider, stream_id: said.stream_id }
    : said.device && said.number ? { device: said.device, number: said.number } : null;
  return { row, feed, ident };
}

let player = null;
let turn = 0;     // each mount and unmount takes a number; a mount that was overtaken gives up

export async function mount(root) {
  const mine = ++turn;
  const { row, feed, ident } = parseHash(location.hash);
  let info;
  try {
    info = await api.guideWatch(row);
  } catch (e) {
    if (mine !== turn) return;
    root.innerHTML = `<p class="muted wp-msg">${esc(e?.message || "Could not load this channel.")}</p>`;
    return;
  }
  if (mine !== turn) return;
  const feeds = info.feeds || [];
  const same = (f) => Object.entries(ident).every(([k, v]) => String(f[k]) === v);
  // A feed the address names that is gone plays nothing else in its place: another feed can take a line not asked for.
  const picked = ident ? feeds.find((f) => f.kind === ("provider" in ident ? "stream" : "dvr") && same(f))
    : feed !== null ? feeds.find((f) => f.index === feed) : feeds[0];
  root.className = `${root.className || ""} wp`.trim();
  root.innerHTML = `<div class="gd-w-head wp-head">${headHtml(info, "h1")}</div><div class="wp-slot"></div>`;
  try { document.title = `${info.name} · coax`; } catch {}
  if (!picked) {
    root.querySelector(".wp-slot").innerHTML = `<p class="muted wp-msg">${feeds.length && (ident || feed !== null)
      ? "This feed is no longer available. Open the channel again from the Guide." : "There is nothing to play here."}</p>`;
    return;
  }
  player = createPlayer();
  root.querySelector(".wp-slot").appendChild(player.el);
  player.play({ row, feed: feedIdent(picked), provider: providerOf(feeds, picked) });
}

export function unmount() {
  turn++;
  const p = player;
  player = null;
  p?.destroy();
}

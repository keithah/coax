// The Watch page in its own tab: #/watch/<row key, URL-encoded>?feed=<n>. The header (logo, name, line) and the player
// only, and it plays on open. app.js hides the sidebar for it (it is not in the nav).
import { api } from "../api.js";
import { esc } from "../ui.js";
import { createPlayer, headHtml, providerOf } from "./watch.js";

// {row, feed} from the address. A row key holds ":" and "/", so it is encoded; a key that does not decode is used as
// it stands, and a missing or bad feed is 0.
export function parseHash(hash) {
  const rest = String(hash || "").replace(/^#\/?watch\/?/i, "");
  const q = rest.indexOf("?");
  const raw = q < 0 ? rest : rest.slice(0, q);
  let row = raw;
  try { row = decodeURIComponent(raw); } catch {}
  let feed = 0;
  for (const part of (q < 0 ? "" : rest.slice(q + 1)).split("&")) {
    const [k, v = ""] = part.split("=");
    if (k === "feed" && /^\d+$/.test(v)) feed = Number(v);
  }
  return { row, feed };
}

let player = null;
let turn = 0;     // each mount and unmount takes a number; a mount that was overtaken gives up

export async function mount(root) {
  const mine = ++turn;
  const { row, feed } = parseHash(location.hash);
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
  const picked = feeds.find((f) => f.index === feed) || feeds[0];
  root.className = `${root.className || ""} wp`.trim();
  root.innerHTML = `<div class="gd-w-head wp-head">${headHtml(info, "h1")}</div><div class="wp-slot"></div>`;
  try { document.title = `${info.name} · coax`; } catch {}
  if (!picked) {
    root.querySelector(".wp-slot").innerHTML = `<p class="muted wp-msg">There is nothing to play here.</p>`;
    return;
  }
  player = createPlayer();
  root.querySelector(".wp-slot").appendChild(player.el);
  player.play({ row, feed: picked.index, provider: providerOf(feeds, picked) });
}

export function unmount() {
  turn++;
  const p = player;
  player = null;
  p?.destroy();
}

# Guide page: groups filter, quality filter, resizable channel column

Date: 2026-12-07. Small change on top of the Guide page (`2026-12-06-guide-page-design.md`).

## Why

A broad search ("seahawks") lists hundreds of rows across every picked provider group. The maintainer wants to pick
the groups they care about and see only those in the grid and in Airings. Short program titles are cut off, and
the channel names need room: the channel column should be wider on demand.

## Goals

- **Groups:** a "Groups" picker beside Sources. Tick one or more groups; the grid and Airings show only rows in a
  ticked group. Remembered in this browser (survives a reload), not on the server, not on other devices.
- **Channel column:** drag the right edge of the channel column to make it wider or narrower. Remembered in this
  browser.
- **Quality** (my call, can be dropped): a Quality select (Any, 4K, FHD, HD, SD) in place of the HD toggle, from the
  quality coax already reads in stream names.

## Non-goals

- Program tags (Live, New, Dolby 5.1, genres) from Channels DVR. They would need new data in the index; later, if wanted.
- Audio of provider streams: knowing it means opening the stream, and the Guide page never takes a provider line.
- Saving the selection on the server or across devices.
- Resizing the half-hour columns (timeline zoom).

## Anti-goals

- A filter that hides everything without saying why (a remembered group that no longer exists must be dropped, as the
  page already does for a gone source or collection).
- Any change to the lineup M3U or XMLTV output, or any provider request from the page.

## Approaches (for remembering the group selection)

1. Like the other filters: gone at reload. Simplest, but the maintainer wants a standing selection.
2. **In this browser (picked).** `localStorage`, read and written inside try/catch; the page works without it.
3. On the server, following every device: more state and an endpoint; not needed.

## Design

**Groups**
- Server: `Filters` gets `groups`, a tuple of keys. The query sends `groups` as a comma-separated list of keys.
  A row passes when its key is in the set. Keys keep same-named groups of different places apart:
  `c:<group>` for a coax channel's group, `p:<provider id>:<group>` for a provider stream's group.
  Rows with no group (Channels DVR rows) do not pass while any group is ticked.
- `GET /api/guide` lists the groups the picker offers: coax channel groups, then each provider's picked groups
  (every group of the catalog when "Include groups I haven't picked" is on), with the provider's name. With a provider
  chosen in Sources, only its groups are listed.
- UI: a button "Groups" (or "Groups (3)") opens a popover with a search box and a checkbox per group, grouped under
  "Your channels" and each provider's name; "Clear" in it, and the page's Clear also clears groups. Works at phone
  width (the now-and-next list gets the same filter).
- A remembered key whose group is gone is dropped at load.

**Channel column**
- A drag handle on the right edge of the channel column header (`.gd-corner`) sets `--gd-channel`, between 160 px
  and 480 px. Arrow keys on the focused handle move it 16 px; double-click resets to 236 px. Saved in `localStorage`.
- Desktop grid only; the phone list has no channel column.

**Quality** (if kept)
- `Row.quality` from `backups.describe(name)["q"]`: 2 is 4K, 0 FHD, 1 HD, 5 SD, others unknown. Channels DVR's own HD
  flag still counts as HD for its rows. The select replaces the HD toggle (HD keeps its meaning: HD or better).
- The provider's "4K" streams are often 1080p; the filter goes by the name, as everything else in coax does.

## Testing

- Python: `Filters.groups` keeps the right rows (coax and provider groups with the same name, no-group rows, unknown
  keys), the info lists the right groups per source and with all groups on; quality mapping.
- UI: jsdom against a fake fetch for the picker, remembered keys (and gone ones), and the resize handle; render in
  Chromium at phone and desktop size, light and dark.

## Left to the builder

Popover markup and styling within the page's existing look; exact wording of the labels.

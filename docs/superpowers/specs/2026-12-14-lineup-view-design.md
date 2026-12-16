# Channels page as the lineup view

## Intent

Managing a lineup is confusing because the Channels page lists coax's configuration, not the lineup Channels DVR
has. Team and event source channels (in no output) and switched-off channels sit among the real ones, and game
channels (which Channels DVR does get) are not listed at all. On the maintainer's system most rows were not in
Channels DVR, although every coax channel that was there had the right number and station.

The page must show the lineup as Channels DVR has it, show which stream of which provider each channel plays, and
fix many channels at once. Adding channels, editing backups and editing the guide stay.

## Goals

- The default list is exactly what coax sends to Channels DVR, game channels included, in that order and numbering.
- Each row shows its streams in failover order, labeled by provider, the first one marked.
- Multiselect actions, including "use <provider> first".
- A desktop-only grid view (one column per provider) to switch providers quickly.
- Everything the Channels page does today still works.

## Non-goals

- No change to tuning, failover, Smart Standby, Auto-match rules, numbering or any output.
- No per-player views. No new settings.

## Anti-goals

- A second page beside the old one. The Channels page is replaced, not duplicated.
- A list that claims to be Channels DVR's but is only coax's configuration.
- A bulk change the user did not see before it was made.

## Constraints (settled project rules)

- Reordering streams saves the order and never switches a playing stream (switching stays the Status card's Switch).
- Auto-match suggestions are held until Save or Discard; nothing applies them.
- Slot and team channels stay on the Channels page, marked *Source only*.
- Works on a phone. Updates in place. Unsaved work survives a reload.
- General: no provider is special in code.

## Approaches

1. **Lineup view (chosen).** The list is the DVR lineup; editing in a side panel. Works on a phone.
2. **Provider grid.** One column per provider. Fastest for switching, unusable on a phone. Chosen as a desktop
   toggle on top of 1.
3. **Fix list.** A list of problems with one button each. Not chosen: it cannot show the lineup. Its counts become
   the filters of 1.

The maintainer chose 1 with 2 as a toggle.

## Design

### Views of the same page

Tabs above the list, each with a count:

| Tab | Rows |
| --- | --- |
| In Channels DVR (default) | every entry of every switched-on lineup, game channels included |
| Event sources | slot and team channels |
| Off / not sent | every other coax channel, with the reason: switched off, in no lineup, only on switched-off providers, only in switched-off lineups |
| Other tuners | channels Channels DVR has from sources that are not coax. Read-only |

A row of the first tab is one entry Channels DVR has: a channel in two lineups is two rows, each with its
lineup's number, and selecting either selects the channel. A lineup picker narrows the tab. A switched-on lineup
never added to Channels DVR (or deleted there) keeps its rows under a header saying it is not added, with no
per-row DVR badges. Game rows are read-only and link to the Sports page.

The default order is the DVR number. *Coax order* stays in the sort menu, and dragging works only there. A number
is editable only where coax's own number is what the lineup sends; where the lineup sets numbers itself (start
number, TV provider numbers) the box is read-only and says which.

### A row

Checkbox, number, name, provider pills in failover order (first one marked; disabled or vanished streams shown as
such), first stream's name, guide, and one badge when something needs a look: DVR differs, guide doubt, stream
vanished, no backup, suggestions to review.

Clicking a row opens a side panel (a full-screen sheet on a phone): streams with drag order, disable, remove,
*Play first* and *Add backup*; guide picker; name, number, group, logo; lineups; on/off. These reuse today's dialogs'
logic.

### Accuracy against Channels DVR

The server builds the list from the same function that writes each lineup's playlist, then compares it with what
Channels DVR reports for coax's sources (read-only): missing there, extra there, or a different number, name or
station. The header says when it was last checked. With no Channels DVR set, or one that does not answer, the list
is coax's output and says it was not checked. A difference offers the existing sync; the page changes nothing in
Channels DVR by itself.

### Bulk actions

On the selection: **Use <provider> first**, On, Off, Lineups, Delete, Auto-match, Auto-number (as today).

**Use <provider> first**, per channel:

1. It has an enabled stream from that provider: that stream moves to the top.
2. Else it has no stream from that provider at all (a disabled or vanished one counts as having one) and the
   provider's catalog has a stream with the channel's Gracenote station: it is added at the top.
3. Else it is left alone and listed as "no match", with a button that runs Auto-match on those channels. Names are
   never used to match here.

Step 2 searches only the provider's picked groups, like Auto-match. Only catalogs that give station ids can match
in step 2; for the others the action moves streams the channel already has. When several streams match, the preview
shows the first in catalog order and lets you pick another.

This saves an order, as dragging does today. Smart Standby's rules are unchanged: after real trouble it may still
move a proven stream ahead.

A preview lists every change (old first stream, new first stream) with a checkbox each, plus the skipped channels.
Nothing changes until **Apply**. Disabled streams are never re-enabled. Providers switched off are not offered.

### Grid toggle (wider than 900 px only)

Same rows, selection and filters. One column per switched-on provider. A filled cell shows the stream; click makes
it first. An empty cell with a station match shows **+**, which adds it first. The column header runs *Use
<provider> first* on the selection, with the same preview. Single-cell clicks save at once, like dragging does
today.

### Adding channels

**+ Add channels** opens the existing catalog (search, groups, multiselect, Add selected) as a panel over the list.
New channels appear in the list at once.

### Kept

Auto-match with its pending bar and To review, filters (needs attention, unmatched guide, no backups, left as is,
group), search, sort orders, drag to reorder in coax order, inline number editing, keyboard reorder, Shift ranges.
The filters apply to every tab except *Other tuners*.

### Server

- One new read: the lineup view (entries per lineup from the playlist function, reason for each channel not sent,
  per-channel station matches by provider, the DVR comparison, other sources' channels).
- One new write: apply a list of per-channel stream orders in one save, refusing a channel whose streams changed
  since the preview.
- Existing endpoints for everything else, with two changes to the channel update endpoint
  (`PUT /api/channels/<id>`): an optional `was_streams` compare-and-swap (409 when the stored streams moved
  since the caller read them, disabled flags included), and playback moves off a stream whose last enabled
  copy the save disables or removes (as the dedicated Disable route already did); a whole-list save
  leaving a previously playable channel with no enabled stream is refused, with or without a base
  (only the compare-and-swap check itself depends on `was_streams`, so a base-free replayed draft
  still applies its streams when they keep one enabled).

## Testing

- Server: the view matches the lineup M3U entry for entry, game channels included; each not-sent reason; DVR
  missing / extra / different / unreachable; *Use provider first* for each of the three cases, disabled streams,
  and a stale preview.
- UI: jsdom against a fake fetch for selection, preview, Apply and the grid; rendered screenshots at phone and
  desktop size.
- Docs: README Channels section.

## Left to the builder

Layout details, how the existing `channels.js` is split, payload shapes, and how long a DVR reading is cached.

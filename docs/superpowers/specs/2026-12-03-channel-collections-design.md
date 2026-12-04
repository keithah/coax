# Channel collections: a lineup's groups as Channels DVR Channel Collections

Status: implemented (keithah/coax PR 3), with the changes listed in "After review" at the end. Date: 2026-12-03.
AGENTS.md (Syncer, Channel collections) describes the code as it is.

## Why

Channels DVR's Channel Collections (Customize > Channel Collections) are what clients show as channel tabs. Today
the maintainer builds them by hand, and the coax channels in them go stale as providers add and drop channels.
Providers already ship a grouping ("Sports ⚽", "Locals", "News"), and coax already sends each channel's group to
the DVR as the M3U `group-title` (the DVR shows it as the channel's category). The maintainer wants to switch on
specific groups and have each one appear and stay current as a Channel Collection, without hand editing.

## Goals

- On each lineup, the maintainer can switch on any of the lineup's groups (the `group` a channel has in the
  lineup M3U) to be a Channel Collection in Channels DVR. Groups not switched on are left alone.
- A switched-on group becomes a collection named exactly like the group, holding the lineup's listed channels in
  that group. coax keeps it current: channels added, removed, moved between groups, or (event groups) listed and
  unlisted show up in the collection on the next DVR sync, with no manual step.
- The same group name switched on in two lineups is one collection holding both lineups' channels.
- **Name clash with a collection the maintainer made.** The first time a group is switched on whose name matches
  an existing DVR collection coax did not make, coax asks: *Add to your collection* (default, preselected) or
  *Make a separate one*. The answer is remembered for that group name and never asked again (it can be changed
  later from the same place).
  - *Add to your collection*: coax adds its channels to that collection's list and remembers which entries it
    added. It only ever removes entries it added. Everything else on the collection (its own channels, keywords,
    categories, genres, name) is kept as is.
  - *Make a separate one*: coax creates its own collection named `<group> (coax)`.
- Switching a group off: a collection coax made is deleted; a collection of the maintainer's has coax's entries
  taken out and is otherwise left as is.

## Non-goals

- Category or keyword rules on collections (approach 2, rejected below). coax writes channel lists only.
- Ordering collections, or ordering channels inside one (the DVR keeps its own order; coax appends).
- Applying collections to clients (Client Settings), which stays the maintainer's.
- Renaming collections in coax. A group's collection carries the group's name; rename the group (coax's channel
  group override) to rename it.
- Any change to channels or groups themselves, or to VOD (vod.py keeps using labels, not collections).

## Anti-goals

- Never delete or rewrite a collection, or an entry in one, that coax did not create or add. A bug here would
  destroy the maintainer's hand-built collections; this is the one thing that must not happen.
- Never block or slow the existing DVR source sync. A collection failure is logged and shown, the source sync
  still succeeds.

## Constraints and findings (checked read-only against the maintainer's DVR, 2026-12-03)

- `GET /dvr/collections/channels` returns `[{slug, name, items: [...], keywords?, categories?, genres?,
  created_at, updated_at}]`.
- `items` are DVR channel IDs, shared across sources (`amc` is on both TVE-Fubo and TVE-ATTOTT). A coax channel's
  ID is its M3U `channel-id`, `coax-<channel id>` (app/guide/output.py), so a coax channel's entry is
  `coax-<id>`. Channel ids are stable in coax config.
- Probed on the maintainer's DVR on 2026-12-03 (throwaway collection "coax probe", deleted afterwards):
  - `POST /dvr/collections/channels/new` `{"name", "items"}` → 200 with the full object, `slug` included.
  - `GET /dvr/collections/channels/<slug>` → the object; 404 with body `false` once deleted.
  - `PUT /dvr/collections/channels/<slug>` merges: a body of only `{"items": [...]}` replaces `items` and keeps
    `name`, `keywords` and every other field. coax therefore PUTs `{"items": ...}` only and never sends the
    maintainer's other fields back.
  - An entry for a channel the DVR does not have (`coax-999999`) is kept; an empty `items` list is kept.
  - `DELETE /dvr/collections/channels/<slug>` → 200 `true`.
- The DVR URL and the HTTP helper (`_call`, `DvrError`) already exist in app/channels_dvr.py.

## Approaches

1. **Channel lists (chosen).** coax writes `coax-<id>` entries into each collection's `items` and keeps them in
   sync from the same place it syncs the DVR source. Exact (only that lineup's channels in that group), and
   "add to your collection" works cleanly because coax can track which entries are its own.
2. **Category rule.** coax creates the collection with `categories: ["<group>"]` and lets the DVR fill it. No
   syncing, but the rule matches any source's channels with that category, so adding it to the maintainer's
   "Sports" would pull in Fubo/FastChannels channels; and whether it matches channel or program categories is
   unverified. Rejected.

The maintainer picked 1.

## Design

### Config (in app/config.py, validated like the rest)

On each lineup:

```json
"collections": ["Sports ⚽", "News"]        // groups switched on for this lineup
```

Top level, one entry per group name that has been switched on anywhere:

```json
"dvr_collections": {
  "Sports ⚽": {"mode": "mine" | "shared", "slug": "4"}
}
```

- `mode` `"shared"` = the maintainer's collection, add to it; `"mine"` = coax's own (named `<group>` when there
  was no clash, `<group> (coax)` when the maintainer chose a separate one).
- `slug` is the DVR collection coax writes to. Ownership is decided by this record, never by name.

Runtime state (not config; kept with the syncer's state so it survives restarts, like vod.py's state): for each
slug, the set of entries coax added (`added`). For `mine` collections this is all of `items`.

### Sync

New module `app/dvr_collections.py`, called by `Syncer` after each lineup's source sync (and after a switch-on or
switch-off from the UI), once per run for all collections, not per lineup:

1. Desired entries per group name: for every lineup with that group in `collections`, every channel the lineup
   M3U lists (same `listed` / off-provider / lineup-enabled rules as output.m3u, so event slots follow) whose
   group equals the name → `coax-<id>`.
2. `GET /dvr/collections/channels` once.
3. For each group name in `dvr_collections`:
   - slug missing from the DVR: `mine` → create it again (coax config is the source of truth) and store the new
     slug; `shared` → the maintainer deleted their collection: drop coax's record and state for it, log it, and
     the next switch-on asks again.
   - `items = (current items − added) + desired`, keeping the current order and appending new entries.
     For `mine` and `shared` alike (see "After review"), `added` holds only entries coax itself put in: an entry that
     was already in the maintainer's collection before coax added it (for example a `coax-<id>` the maintainer
     added by hand) is never claimed, so coax never removes it, even when that channel leaves the group or the
     group is switched off (maintainer's decision, 2026-12-03). PUT only when `items` changed. All other fields
     come back exactly as read.
4. Group names with no lineup switching them on any more: `mine` → DELETE; `shared` → remove `added` from
   `items`, PUT; then drop the record and state.

Failures raise `DvrError` inside the module; the syncer catches them per run, stores them in the lineup's last
result as `collections_error`, and logs them. The source sync result is unaffected.

### Clash prompt and switching on

`POST /api/lineups/<id>/collections` `{group, on, clash?: "shared" | "mine"}`:

- `on` and the name has no `dvr_collections` record: look up DVR collections by name. A match and no `clash` given
  → 409 `{clash: {name, slug, items: count}}`; the UI shows the dialog, default *Add to your collection*, and posts
  again with `clash`. No match → create, record as `mine`.
- `on` with a record: just add the group to the lineup's `collections`.
- `off`: remove it from the lineup; the sync does the rest.
- Then trigger a sync of collections.

A way to change the remembered answer: in the same UI, a group that is `shared` shows "Added to your collection
'Sports' · Make a separate one instead", and vice versa. Switching moves coax's entries out of the old collection
(remove `added`; delete it if `mine`) and into the new one.

### UI (app/web/pages/lineups.js)

In each lineup card's Channels DVR block (only when the lineup is in the DVR): a **Channel collections** row
listing the lineup's groups with channel counts, each with a switch. A switched-on group shows its state: "In
Channels DVR · 12 channels", "Added to your collection", or an error. Matches existing card styles.

## Calls made in the design (not discussed with the maintainer; correct if wrong)

- **Sync order:** collections sync after the source reload in the same Syncer run, so new channels exist in the DVR
  first. (The DVR keeps entries for channels it has not loaded yet, so the order is not critical.)
- **Empty groups:** a switched-on group with no channels keeps its (empty) collection (the DVR keeps empty ones).
- **Renamed groups:** a rename (group override or provider) is a different group. The old name's collection empties,
  and the lineup's Channel collections list keeps showing the old name as "0 channels", still switched on, so it can
  be switched off. No automatic migration.
- **Clash matching:** names compare case-insensitively with surrounding spaces trimmed.
- **Switch-on is synchronous:** the POST does the clash lookup and creates a `mine` collection right away, so a DVR
  that cannot be reached fails the switch in the UI with the usual DVR error. Item updates happen in the sync.

## Left to the builder

- Exact UI layout of the groups list (a compact list in the card or a "Collections…" dialog when there are many
  groups); pick what fits the existing lineup card.
- Where the `added` state file lives and its format.
- Tests: unit tests for the sync arithmetic (shared/mine, removals, missing slug, untouched fields) with a fake
  `_call`, plus server tests for the 409 clash flow; follow tests/ conventions.
- Docs: README section and AGENTS.md/CLAUDE.md notes per project rules. (HISTORY.md is the frozen original
  record; the decision is in CLAUDE.md section 4.)

## After review

Three reviews of PR 3 (an adversarial read, CodeRabbit, rev-engine) changed these points:

- `added` is tracked the same way for `mine` as for `shared`: entries the user adds by hand to a collection coax
  made stay. Switching such a group off takes coax's entries out and deletes the collection only when every entry
  in it is coax's.
- A record keeps the collection's name as linked (`name`). A slug whose collection has another name (renamed, or
  another Channels DVR) is forgotten with no DVR call.
- A deleted `mine` collection is made again only when no collection of the user's has its name; otherwise the
  group is switched off and a new switch-on asks.
- A lost answer to a create is found again by listing, so a retry never makes a second collection.
- The collection list is checked (a list of objects with slugs); anything else changes nothing.
- A failed PUT keeps claimed only the entries a fresh GET shows landed.
- The answer can be changed both ways in the UI; switch-on accepts only the lineup's groups.
- `data/dvr_collections.json` is in backups.

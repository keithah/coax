# Transfer summary: full-review-fixes branch (state after PR #64 merged)

Written 2026-12-15 session end, committed on `claude/full-review-fixes-20261215`
on top of `1119de99`, so another machine can `git pull` this file. This supersedes
the gitignored `HANDOFF.md` left in the original worktree (machine-local, does not
transfer).

## TL;DR

Both efforts below are **merged to `main`**. There is no unmerged code to rescue.

- **Lineup view** (`claude/channel-lineup-management-a371d0`): review rounds 1-47,
  merged as [PR #63](https://github.com/keithah/coax/pull/63) (`650852d1`).
  The 11 round-12 findings listed in the old handoff were fixed starting with
  round 12 (`95e68970`: readable TV note, serialized toggles, game-row clashes,
  one frame signature).
- **Full-review fixes** (`claude/full-review-fixes-20261215`): batches A-D plus a
  PR-review round, merged as [PR #64](https://github.com/keithah/coax/pull/64)
  on 2026-12-16. Tip `1119de99` is in `origin/main`.
  - Batch A `56a7cb73`: providers - dvrhdhr dispatch, VOD shrink units, library
    data-loss guards.
  - Batch B `9fa85d2b`: hub - switch race guards, stale engine lines, Bell Undo
    block identity.
  - Batch C `5f585ca0`: providers - overall-deadline capped reads, credential
    redaction, memory budgets.
  - Batch D `a8a3afe6` + follow-up `fd5bd88b`: web - visit guards, focus/order,
    auth+config hardening, misc lows.
  - PR round `1119de99`: CodeRabbit comments on PR #64.
- `origin/main` at time of writing: `cc281ffc` (PR #66 merge). Work from `main`
  on the other machine; this branch is kept only as the vehicle for this file.

## Get it on another machine

Remote: `https://github.com/keithah/coax`

```bash
# fresh clone
git clone https://github.com/keithah/coax.git
cd coax
git checkout claude/full-review-fixes-20261215   # has this summary
git pull                                        # already current if just cloned

# existing clone
git fetch origin
git checkout claude/full-review-fixes-20261215
git pull
```

This session pushed only the docs commit carrying this file. No tests were run
this session (docs-only change on top of the merged tip `1119de99`).

## What does not transfer via git (machine-local, this machine only)

- `~/work/review-pass-ledger.jsonl` - 37 rows mention the lineup branch (appended
  by the later session). Copy the file yourself if the other machine needs it.
- `~/.config/steward-os/` manifests and reports. No local Steward report was ever
  written for the lineup branch (checked: none under `runtime/reports/` matching
  `channel-lineup`). Moot now that PRs #63/#64 merged, unless a record is wanted.
- `.superpowers/sdd/2026-12-14-lineup-view/` in the origin worktree (gitignored):
  `progress.md`, `HANDOFF.md` (stale, round-11 state), task briefs/reports, diffs.
- `/tmp/lineupview-*-draft.*` progress/ledger drafts and the reviewer scratchpad
  (`/private/tmp/commandcode-503/.../scratchpad/`, `revengine12.json`,
  `coderabbit12.ndjson`, etc.). All bound to the pre-merge lineup-view head
  `0b0d6140`; rounds 12-47 outputs from the later session were not collected here.

## If continuing work on the other machine

- Start from current `main`. Settled rulings from the lineup-view rounds still
  stand (see `AGENTS.md` and the design spec
  `docs/superpowers/specs/2026-12-14-lineup-view-design.md`): prune selection to
  the visible tab; count switched-off extras without offering Sync;
  station_id-only matching; reordering never switches a playing stream.
- Review gates, when needed: Steward (`steward` in a clean worktree; never edit
  the tree while it runs), RevEngine
  (`PATH=/opt/homebrew/opt/node/bin:$PATH RB_CONFIG_ENGINE=claude-code RB_CONFIG_MODEL=opus rev-engine branch --json --repo . --base origin/main`;
  Node 26 PATH required), CodeRabbit
  (`coderabbit review --agent --committed --base origin/main --fresh`; rolling
  10/hour quota, check `coderabbit usage` first).
- Targeted suites used during the lineup-view rounds (441 OK at `0b0d6140`):
  `python -m unittest tests.test_lineupview tests.test_lineupview_page tests.test_dvr tests.test_ui_pages tests.test_server_api`
  with the Node 26 PATH prefix above.

# CI runbook

coax has two GitHub Actions workflows in `.github/workflows/`. Both run on GitHub-hosted runners and use no
custom secrets: the only credential is the automatic `GITHUB_TOKEN`. They work in any repository without
edits; the published image name comes from the repository itself.

## The workflows

### `tests.yml`: unit tests on every push and pull request

- Runs `python -m unittest discover tests -v` on Python 3.11 and 3.13.
- The separate `continuity` job runs five manual switches. HLS and MPEG-TS each use a backup
  starting at the fault and one offering the full 30-second window. A fifth test pauses both HLS playlists
  until the backup first responds and checks for replay of the newest segment. The job uses Jellyfin
  FFmpeg 8.1.3 from a public coax image pinned by digest. Docker mounts the checkout read-only
  at `/src` and runs the checked-out tests and engines as the runner's non-root user.
  Keep the tuner step limit (10 minutes) below the job limit (15 minutes) so a stalled
  test leaves time to upload captures.
  Failed synthetic captures go to a separate runner temp directory. On failure, download
  `continuity-<attempt>` from the run summary within three days if captures were produced.
  Missing or mismatched FFmpeg fails the job. Only the extended cases should skip.
  When changing the FFmpeg pin, first update `JELLYFIN_FFMPEG` (including the package revision)
  and the amd64 and arm64 SHA-256 values together in `Dockerfile`. Run `image.yml` only on a trusted,
  reviewed branch containing that change. Set `tag` to `test` and leave `version` blank.
  Use the trial image’s digest and FFmpeg version in `tests.yml`.
  Update every image digest in the
  [playback checks](../docs/playback-guide-regression.md) and the current version requirement.
  Update the version here, in the
  stack description in `AGENTS.md`, in “Facts and numbers” in `CLAUDE.md` (current version only),
  and in the checks in `tests/test_playback_continuity.py` and
  `tests/test_quality_ffmpeg.py`.
  Before publishing `latest`, verify in the `continuity` job log that all five switch tests ran and passed.
  The playback checks include a separate extended run for automatic HLS failover and audio timing.
- One run per ref and event. A newer push to a branch cancels the older push run, and a
  newer pull request run cancels the older run for that pull request, so runs for commits
  already replaced stop instead of taking runners. A push and a pull request never cancel
  each other: one tests the branch head, the other the merge commit with the base. A tag
  push has its own ref, so it never shares a branch's group. A cancelled check means a
  newer run of the same event covers that ref.
- `main` gets its own group per run. A group holds one running and one pending run even
  with `cancel-in-progress: false`, so a third merge would otherwise displace the second
  commit's pending run.
- A re-run gets its own group too, because it keeps its original ref and would otherwise
  cancel the current head's run. The trade-off is deliberate: re-running is a human
  action, and a newer push does not cancel a re-run.
- Installs `requirements.txt` with `--require-hashes --no-deps --only-binary=:all:`, so a dependency must be
  pinned with hashes or the install fails. To add or bump a dependency, follow the header of
  `requirements.txt`: set the exact version, then replace its hashes with every file hash listed at
  `https://pypi.org/pypi/<name>/<version>/json`.
- Browser tests use the runner's Google Chrome and Playwright from `.github/browser-requirements.txt`.
  Keep wheel hashes for both Python versions on Linux x86_64. To reproduce locally, install those
  requirements and set `COAX_TEST_CHROME` to the Chrome executable before running the tests.
- No setup needed. It starts running as soon as the repository is pushed to GitHub.

### `image.yml`: build and publish the Docker image (manual only)

Pushes never publish an image. Open **Actions > image > Run workflow** and select `main` for every build
except an FFmpeg trial. For that trial, follow the [FFmpeg pin instructions above](#testsyml-unit-tests-on-every-push-and-pull-request).

- `version`: a release number such as `1.2.0`. It becomes an image tag and the version shown in the web UI.
- `tag`: an extra tag, `latest` by default. Use `test` or `beta` for trial builds.

At least one of the two is required. Both tags point at the same image.

It has three jobs:

1. **test:** the unit tests on Python 3.13.
2. **smoke:** builds the image natively on an amd64 runner (`ubuntu-latest`) and an arm64 runner
   (`ubuntu-24.04-arm`), starts it, and checks `/healthz`, the web UI, `/api/config`, `/api/version`, the GPU
   encoders in ffmpeg (`h264_vaapi` or `h264_nvenc`), ffmpeg's error messages (`scripts/check-ffmpeg-errors.py`)
   and the Python dependencies. A broken image never gets published.
3. **publish:** logs in to GHCR with `GITHUB_TOKEN` and pushes a multi-arch image (amd64 + arm64) to
   `ghcr.io/<owner>/<repo>` with OCI labels for source, revision, version and license.

## First-time setup in a new repository

1. **Push the repository.** Actions are on by default for a new repository. If the Actions tab says workflows
   are disabled, enable them under **Settings > Actions > General**.
2. **Check the tests.** The first push triggers `tests.yml`. Confirm both Python versions and `continuity` pass.
3. **Publish the first image.** Run **Actions > image > Run workflow** with a version (e.g. the next release)
   and `tag` = `latest`. The job declares `packages: write` itself, so no token or secret has to be created.
4. **Make the package public.** GHCR creates a new package as **private**, so anonymous `docker pull` fails until
   you change it: your profile > **Packages** > `coax` > **Package settings** > **Change visibility** > Public.
   On the same page, check that the repository is listed under **Manage Actions access** with the **Write**
   role. The source label links them automatically on the first publish.
5. **Check the image references.** `docker-compose.yml`, `docker-compose.vpn.yml` and the README use
   `ghcr.io/keithah/coax`. If the repository or package is named differently, update those, and keep the
   README copies identical to the files (`tests/test_readme_embeds.py` checks it).

## When something breaks

- **`denied: permission_denied` or `403` when pushing to GHCR:** under **Package settings > Manage Actions
  access**, give this repository the Write role. If the package was created by hand or by another repository, it
  isn't linked yet. Also check that **Settings > Actions > General > Workflow permissions** isn't overridden by an
  organization policy that blocks package writes.
- **The arm64 smoke job waits forever or fails to start:** `ubuntu-24.04-arm` hosted runners are free for public
  repositories. On a private repository they may need a paid plan. Either make the repository public or remove the
  `arm64` entry from the `smoke` matrix. The publish job still builds arm64 through QEMU.
- **An action fails after GitHub retires a version:** every action is pinned to a full commit SHA, with the
  version in a comment (e.g. `actions/checkout@<sha> # v7.0.1`). To update one, find the new release's commit SHA
  on the action's GitHub page and replace both the SHA and the comment. Never switch to a floating tag such as
  `@v7`. Pinning by SHA is deliberate supply-chain protection.
- **Python install fails with a hash mismatch or "no matching distribution":** a pinned version has no wheel
  for that Python version, or a hash is missing. Update the pin and its hashes in `requirements.txt` as
  described above.
- **The smoke test's ffmpeg check fails:** ffmpeg changed an error message coax relies on to tell GPU failures
  from audio failures. Run `scripts/check-ffmpeg-errors.py` locally against the new ffmpeg to see which one, then
  update the matching text in the engine and the script together.
- **The build is slow:** the Docker layer cache is the GitHub Actions cache (`type=gha`), one scope per
  architecture. Deleting old caches under **Actions > Caches** forces a clean rebuild if a cache ever goes bad.

## Running the same checks locally

```bash
python -m venv .venv && . .venv/bin/activate
python -m pip install --require-hashes --no-deps --only-binary=:all: -r requirements.txt
python -m unittest discover tests            # the full suite takes a few minutes

scripts/stamp-version.sh                     # writes app/VERSION (git-ignored), as CI does
docker build -t coax:local .                 # what the smoke job builds; scripts/build-image.sh does both steps
docker run --rm -p 7780:7780 -v "$PWD/data:/data" coax:local
curl -fsS http://127.0.0.1:7780/healthz
python3 scripts/check-ffmpeg-errors.py       # the ffmpeg message check, against your local ffmpeg
```

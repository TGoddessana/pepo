# Releasing pepo

A release is a git tag `vX.Y.Z`. Pushing the tag runs
[.github/workflows/release.yml](../.github/workflows/release.yml), which builds the wheel and the
source archive, checks and smoke-tests them, creates the GitHub Release and, once you have turned
it on, uploads to PyPI. Nothing is uploaded from a laptop.

Where each install path gets its files:

| Install path | Comes from | Needs |
|---|---|---|
| `scripts/install.sh` (the README one-liner) | the wheel attached to the newest GitHub Release; the `main` branch while there is no release | a public repository; a release for the fast path |
| `uv tool install git+https://...`, `pipx install git+https://...` | the repository | a public repository |
| `brew install TGoddessana/pepo/pepo` | the source archive of a GitHub Release, through the tap | the tap repository with the release's formula |
| `uv tool install pepo`, `pipx install pepo` | PyPI | the PyPI project (not set up yet, see below) |

## Before the repository goes public (once)

- [x] **Decide what history to publish.** Done on 2026-12-20: the public history starts from
      one root commit of the tree at 0.1.0. The development history before it is not published
      (old commits held local test reports and raw agent captures that were deleted from the
      tree later; no working credential was found in any of them). Commit hashes that older
      docs under `docs/` mention belong to that private history.
- [x] Create `github.com/TGoddessana/pepo` and push `main`.
- [ ] Repository settings: enable **Private vulnerability reporting** (Settings > Security >
      Advanced Security). SECURITY.md, CODE_OF_CONDUCT.md and the issue template chooser all send
      people to `/security/advisories/new`, and that page is closed to outsiders until this
      switch is on; it is off on a new repository. Open the link in a logged-out window or with
      a second account to check. Also enable Dependabot alerts and protect `main` (require the
      CI checks).
- [ ] Open the Actions tab and confirm the CI workflow is green on `main`. It has never run:
      Linux and the Intel runner are tested there for the first time. The Intel test job is
      allowed to fail (see the comment in `ci.yml`); make it required once it is green. The
      README shows the CI badge at its top, so the first result is public. To see it first,
      push to a private repository (or create the repository private and make it public once CI
      is green), fix what fails on Linux, then update the "What was verified" table in
      `docs/INSTALL.md`.
- [ ] Push only `main`: `git push origin main`, not `--all`, `--tags` or `--mirror`.
- [ ] Topics and description on the repository page (the `keywords` in `pyproject.toml` are a
      starting point).

## PyPI (optional, once)

pepo does not need PyPI: the installer's default source is GitHub Releases. PyPI adds the short
commands `uv tool install pepo` and `pipx install pepo`.

**The name `pepo` on PyPI has not been checked.** Look at <https://pypi.org/project/pepo/>.

The README uses paths inside the repository for its pictures and links, which PyPI cannot show.
The release workflow rewrites them to URLs of the release tag before it builds
(`scripts/pypi_readme.py`), so the PyPI page shows the banner and screenshots of that version.
Nothing to do by hand; the pictures appear once the repository is public.

If the name is free:

1. On PyPI, under your account's Publishing settings, add a **pending trusted publisher**:
   project name `pepo`, owner `TGoddessana`, repository `pepo`, workflow `release.yml`,
   environment `pypi`.
2. On GitHub, create the environment `pypi` (Settings > Environments). Add yourself as a required
   reviewer if you want to approve each upload.
3. Set the repository variable `PYPI_PUBLISH` to `true` (Settings > Secrets and variables >
   Actions > Variables). Until this variable is `true` the `pypi` job is skipped.
4. After the first upload, change `DEFAULT_SOURCE="github"` to `"pypi"` in `scripts/install.sh`
   if you want the one-liner to use PyPI, and update `docs/INSTALL.md` (the PyPI section).

If the name is taken, either stay on GitHub Releases (nothing to change), or publish under
another distribution name while the command and the import package stay `pepo`:

- `pyproject.toml`: set `name = "<new-name>"` and add `module-name = "pepo"` under
  `[tool.uv.build-backend]`, then `uv lock`
- the three places that read the installed version by distribution name:
  `src/pepo/__init__.py`, `src/pepo/daemon/server.py`, `src/pepo/skills/library.py`
- `scripts/install.sh` (`PACKAGE`), `scripts/check_wheel.py` and `scripts/update_formula.py`
  (file names start with the distribution name), `packaging/homebrew/pepo.rb` (`url`), the
  `url:` of the `pypi` environment in `release.yml`
- `tests/packaging` pins these names and will point at anything missed

No API token is stored anywhere: the `pypi` job uses PyPI trusted publishing (OIDC,
`id-token: write`).

## Homebrew tap

The tap is `TGoddessana/homebrew-pepo`. Its workflow
([packaging/homebrew/tap/update.yml](../packaging/homebrew/tap/update.yml) is the source) looks
every hour for the `pepo.rb` attached to the newest release, which is
[packaging/homebrew/pepo.rb](../packaging/homebrew/pepo.rb) with the `url` and `sha256` filled in by
`scripts/update_formula.py`. A new one is installed and tested on Linux, then committed. The tap
pulls, so no token that can write to it is stored anywhere. To not wait for the hour:

```sh
gh workflow run update.yml --repo TGoddessana/homebrew-pepo
```

GitHub switches off scheduled workflows in a repository without activity for 60 days. After a long
pause, enable it again (`gh workflow enable update.yml --repo TGoddessana/homebrew-pepo`).

The formula installs the wheels pinned in `uv.lock` (shipped inside the source archive) into its
own environment with `uv sync --frozen --no-dev --no-editable`. It does not build dependencies
from source, which Homebrew's own core repository would require; it is meant for a tap. The
formula in the repository has a placeholder checksum and installs only with `--HEAD` until a
release fills it in.

## Release checklist

1. **Green main.** CI passes on `main`, including the `install` job on all four platforms.
2. **Version.** Set `version` in `pyproject.toml`, then `uv lock` (the lock records pepo's own
   version).
3. **Changelog.** In `CHANGELOG.md` move what is under `Unreleased` into `## [X.Y.Z] - YYYY-MM-DD`
   and update the links at the bottom. The release fails if this section is missing: its text
   becomes the release notes. Mention a changed contract version and anything a user has to do.
4. **Check locally.**
   ```sh
   uv run ruff check . && uv run ruff format --check .
   uv run pytest tests/packaging tests/contracts
   rm -rf dist && uv build --out-dir dist
   python scripts/check_wheel.py dist
   uv tool install --force dist/pepo-*.whl && scripts/smoke.sh "$(uv tool dir --bin)/pepo"
   ```
5. **Commit and tag.**
   ```sh
   git commit -am "Release X.Y.Z"
   git tag -a vX.Y.Z -m "pepo X.Y.Z"
   git push origin main vX.Y.Z
   ```
   The tag must equal the version in `pyproject.toml`; the workflow stops otherwise.
6. **Watch the Release workflow.** `build` produces `pepo-X.Y.Z-py3-none-any.whl`,
   `pepo-X.Y.Z.tar.gz`, `SHA256SUMS`, `pepo.rb` and `install.sh`; `github` attaches them to the
   release; `pypi` runs only when enabled.
7. **Try what a stranger would.** On a machine or container that has never had pepo:
   ```sh
   curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
   pepo --version && pepo doctor
   ```
   Do this on Apple Silicon, an Intel Mac if you can reach one, and Linux x86_64 and arm64.
8. **Tap.** Run its workflow, or wait for the hour (see above). Then on a Mac:
   `brew install TGoddessana/pepo/pepo && brew test pepo`.
   People who have pepo get the notice within a day and run `pepo update`.
9. **After.** Add an empty `## [Unreleased]` section if it is gone. Tell upgraders to restart the
   daemon: `pepo daemon stop && pepo daemon start` (the app also says so once).

## If a release is broken

- Fix forward with a new patch version; tags are not moved.
- A broken GitHub Release can be marked as a pre-release or deleted; `install.sh` then picks the
  previous one as "latest". On PyPI, **yank** the version (do not delete it).
- A security fix follows SECURITY.md: fix privately, release, then publish the advisory.

## Things to keep in mind

- **Dependencies are pinned exactly** in `pyproject.toml` (the TUI is sensitive to Textual
  versions). Bump them on purpose, run the whole suite, and regenerate `uv.lock`.
- **`cryptography` on Intel Macs** is pinned to 48.0.1, the last release with a macOS x86_64
  wheel, and `[tool.uv] override-dependencies` keeps every other platform on the current
  release. When `claude-agent-sdk` or `mcp` stop needing `cryptography`, or a wheel appears
  again, remove both. Until then Intel Macs do not receive newer `cryptography` fixes.
- **Supported Pythons** are the classifiers in `pyproject.toml` and the CI matrix. Add a version
  to both after the suite passes on it.
- **Action versions** in the workflows are pinned to commit SHAs, with the release they belong
  to in a comment (`actions/checkout@<sha> # v5.1.0`). A tag can be moved; a commit cannot.
  Dependabot proposes the updates (`.github/dependabot.yml`). Values from `${{ }}` expressions
  reach shell steps through `env:`; `tests/packaging` checks both rules.
- **The wheel is pure Python** (`py3-none-any`). Platform differences come only from
  dependencies; `uv.lock` records which wheels exist for which platform.

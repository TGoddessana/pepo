# Installing pepo

pepo is one Python package with a `pepo` command. It runs on:

| | Supported |
|---|---|
| macOS | 11 or newer, Apple Silicon (arm64) and Intel (x86_64) |
| Linux | x86_64 and arm64 (aarch64), glibc 2.17 or newer |
| Python | 3.12, 3.13, 3.14 (the installer brings one if you have none) |
| Not supported | Windows, WSL (untested), Alpine/musl (untested), 32-bit CPUs |

## Before you start

| Needed | Why | Install |
|---|---|---|
| **git 2.31+** | every project is a git repository, every workspace a git worktree | macOS: `xcode-select --install` or `brew install git`. Linux: `sudo apt install git` |
| **an agent CLI** | pepo starts agents, it does not include one you can log in to | Claude Code: `curl -fsSL https://claude.ai/install.sh \| bash`. Codex: `npm install -g @openai/codex` |
| GitHub CLI `gh` (optional) | pull requests, issues, checks, the GitHub connector | `brew install gh`, then `gh auth login` |
| tmux (optional) | keeps the app on screen when the terminal window closes; pepo itself runs the same inside and outside tmux | `brew install tmux` / `sudo apt install tmux` |

You can install pepo first and these afterwards: `pepo doctor` lists what is missing, with the
command that fixes each line.

## Quick install

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
```

The script (read it first if you like: [scripts/install.sh](../scripts/install.sh)):

1. checks the OS and CPU and stops with a message on anything unsupported
2. finds [uv](https://docs.astral.sh/uv/), or installs it for your user with uv's own installer
3. runs `uv tool install` so pepo gets its own environment under `~/.local/share/uv/tools/pepo`
   (uv downloads a Python 3.13 if you have none). It installs the newest GitHub Release; when no
   release exists yet it builds from the `main` branch, which needs git
4. links the command to `~/.local/bin/pepo`, adds that folder to your shell profile if it is not
   on your `PATH`, and prints the next steps

It never uses `sudo` and writes only inside your home directory. Running it again upgrades.

Options, each also available as an environment variable:

| Option | Environment | Meaning |
|---|---|---|
| `--version X.Y.Z` | `PEPO_VERSION` | install that release instead of the newest |
| `--from SPEC` | `PEPO_INSTALL_FROM` | install from a wheel file, a URL or a `git+https://...` URL |
| `--source github\|pypi` | `PEPO_INSTALL_SOURCE` | where a plain install comes from (default `github`) |
| `--python VERSION` | `PEPO_PYTHON` | the Python uv uses (default `3.13`) |
| `--no-modify-path` | `PEPO_NO_MODIFY_PATH=1` | do not touch shell profiles |
| `--uninstall` | | remove pepo, keep your data |

Through a pipe, options go after `sh -s --`:

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh -s -- --version 0.1.0
```

## Homebrew (macOS and Linux)

```sh
brew install TGoddessana/pepo/pepo
```

The formula is in the tap [TGoddessana/homebrew-pepo](https://github.com/TGoddessana/homebrew-pepo),
which follows a new release within about an hour. There is no apt repository: on Ubuntu and Debian
use the quick install or Homebrew.

On an Intel Mac use the quick install: Homebrew no longer has ready-made packages for many formulas
there and builds them from source (on GitHub's Intel runner tmux and what it needs took 35 minutes).

## Other ways to install

All of them give you the same `pepo` command in its own environment.

### uv

```sh
uv tool install git+https://github.com/TGoddessana/pepo            # main branch
uv tool install git+https://github.com/TGoddessana/pepo@v0.1.0     # a release tag
uv tool install https://github.com/TGoddessana/pepo/releases/download/v0.1.0/pepo-0.1.0-py3-none-any.whl
```

### pipx

```sh
pipx install git+https://github.com/TGoddessana/pepo
pipx install https://github.com/TGoddessana/pepo/releases/download/v0.1.0/pepo-0.1.0-py3-none-any.whl
```

pipx needs a Python 3.12 or newer: `pipx install --python python3.13 ...` picks one.

### PyPI

pepo is **not on PyPI yet**, and the name `pepo` on PyPI has not been checked for availability.
Until the project is published there, `pip install pepo`, `uv tool install pepo` and
`pipx install pepo` do not install this program. Use the commands above. Once it is published the
same commands work without a URL, and `install.sh --source pypi` uses it.

### From a checkout (development)

```sh
git clone https://github.com/TGoddessana/pepo && cd pepo
uv sync
uv run pepo
```

See [CONTRIBUTING.md](../CONTRIBUTING.md).

## First run

```sh
pepo doctor     # requirements and terminal settings, with fixes
pepo            # opens the app
```

- `pepo` starts its background daemon by itself. There is nothing to start first. The daemon
  keeps running when you quit the app, so agents and terminals keep working; `pepo daemon stop`
  ends it (`--all` also ends the terminals).
- The first start shows a five-page setup (how agents open, default agent, colors, GitHub,
  notifications). `Esc` skips it; "Onboarding" in the command palette (`Ctrl+K`) shows it again.
- Add a project with "Add your first project" at the end of the setup, or from a shell:
  `pepo project add /path/to/repo`.
- With no agent CLI installed the app still opens and offers blank terminals. Install an agent
  and choose "Refresh" under Settings > Agents: the daemon reads your login shell's `PATH` again,
  no restart needed.
- Without git, adding a project fails with "git is not installed ..." and `pepo doctor` exits 1.
- CLI commands other than `pepo` itself do not start the daemon: they print
  "the daemon is not running. Start it with `pepo daemon start`." This matches orca, whose CLI
  talks to the running app.

Where things live:

| Path | What |
|---|---|
| `~/.pepo` | settings, database, bots, logs, the daemon socket (`PEPO_HOME` overrides). Owner-only (mode 0700): it holds chats, bot notes, raw terminal output and, when session search is on, a searchable copy of agent sessions |
| `~/pepo/workspaces` | worktrees pepo creates (`PEPO_WORKSPACES`, or Settings > General) |
| `~/.agents/skills` | skills pepo installs for agents when you ask it to |
| `~/.local/share/uv/tools/pepo` | the program itself, when installed with uv |

## Size

A fresh install downloads about 190 MB and takes about 450 MB on disk. Almost all of it is the
Claude Agent SDK, which carries its own copy of the Claude Code CLI for the chat view. pepo uses
the `claude` on your `PATH` first when there is one. pepo's own code is about 5 MB.

## Upgrade

```sh
pepo update            # installs the newest release, then offers to restart the daemon
pepo update --check    # only says whether there is one
```

It works for Homebrew, `install.sh`, uv and pipx installs, and uses the same tool pepo was installed
with. In a script add `--restart` or `--no-restart`. The app also says once when a new version is
out: it asks GitHub at most once a day, and `pepo update --notices off` (or
`PEPO_NO_UPDATE_CHECK=1`) stops that.

By hand:

| Installed with | Upgrade |
|---|---|
| `install.sh` | run the same command again |
| `uv tool install git+https://...` (a branch) | `uv tool upgrade pepo` |
| `uv tool install git+https://...@vX.Y.Z` (a tag) | `uv tool install --force git+https://...@<new tag>` |
| `uv tool install <wheel URL>` | `uv tool install --force <new wheel URL>` |
| `pipx` | `pipx upgrade pepo`, or `pipx install --force <new URL>` |
| Homebrew | `brew upgrade pepo` |

Then restart the daemon, because an upgrade replaces the files, not the daemon that is running:

```sh
pepo daemon stop && pepo daemon start      # terminals keep running
```

An app that is open through the restart waits for the new daemon and attaches its terminal tabs
again by itself. Chats keep their history and continue from their saved session on the next
message; a chat turn that was in progress ends with the daemon.

If you forget, the app says once that the daemon still runs the previous version, and
`pepo doctor` shows a `daemon version` line. The database is migrated forward automatically; going
back to an older pepo with a newer database is not supported.

## Uninstall

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh -s -- --uninstall
```

or by hand:

```sh
pepo daemon stop --all
uv tool uninstall pepo        # or: pipx uninstall pepo, brew uninstall pepo
```

Your data is kept. To remove it too, delete `~/.pepo` and, if you no longer need the worktrees in
it, `~/pepo/workspaces`. Skills pepo installed for your agents are links under `~/.agents/skills`
and in each agent's own skills folder.

## Troubleshooting

**`pepo: command not found` after installing.** `~/.local/bin` is not on your `PATH` in this
shell. Open a new terminal, or run `export PATH="$HOME/.local/bin:$PATH"`. `uv tool update-shell`
writes the line into your shell profile.

**"Not on your PATH" for an agent you just installed.** Choose Refresh under Settings > Agents
(the daemon asks your login shell at most once every 30 seconds). If it stays, the agent's
folder is on the `PATH` of your current shell only, not of your login shell: restart the daemon
from that shell (`pepo daemon stop && pepo daemon start`). `pepo doctor` prints an
`agent CLI (daemon)` line in this case.

**Intel Mac: `cryptography` fails to build, asking for Rust.** This happens when installing an
unreleased copy of pepo older than 0.1.0 or with dependency overrides. pepo 0.1.0 pins
`cryptography==48.0.1` on Intel Macs, the last release with a prebuilt macOS x86_64 wheel, so no
Rust toolchain is needed. The pin means Intel Macs do not get newer `cryptography` releases.

**Linux: copying does nothing.** Install `wl-clipboard` (Wayland) or `xclip` (X11). Without one
pepo falls back to OSC 52, which your terminal (and tmux: `set -s set-clipboard on`) must allow.

**Linux: no desktop notifications.** Install `libnotify-bin` (`notify-send`).

**Linux: connector tokens.** They are stored in `~/.pepo/secrets/tokens.json` with mode 0600.
macOS uses the login keychain.

**Keys feel wrong inside tmux.** `pepo doctor` lists the tmux options that matter (extended keys,
escape-time, clipboard) and the lines for your `tmux.conf`. pepo never changes tmux itself.

**The daemon does not start.** `pepo daemon logs -n 50` shows why. A very long home path can
exceed the Unix socket limit (about 100 bytes): set `PEPO_SOCKET` to a short path such as
`/tmp/pepo-$USER.sock`.

**Symbols look shifted or broken.** Set `PEPO_GLYPHS=ascii`, or choose ASCII for Glyphs under
Settings > Appearance.

## What was verified, and how

Checked on 2026-12-20 against the 0.1.0 wheel built from this repository. After the last round of
changes that day (contracts 2.15.0) the wheel was built again and one path was run again: a clean
`uv tool install <wheel>` on Python 3.13 into an empty tool directory, then the smoke test, which
passed. The other rows are from the first check and were not repeated. "Smoke" means
[scripts/smoke.sh](../scripts/smoke.sh): version, doctor, daemon start, add a project, create a
worktree, run a command in a daemon terminal, list skills, draw the app's first screen in a
private tmux server, stop the daemon.

| Platform | Install path | Result |
|---|---|---|
| macOS 26, Apple Silicon | `install.sh --from <wheel>`, with uv present and with no uv and no Python 3.12+ on the PATH (uv and Python 3.13 downloaded), piped through `sh -s --`, run twice, `--uninstall` | passed |
| macOS 26, Apple Silicon | `uv tool install <wheel>` on Python 3.12, 3.13 and 3.14 | smoke passed on each |
| macOS 26, Apple Silicon | `uv tool install git+file://<this repo>@<branch>`, then a new commit and `uv tool upgrade pepo` | passed; the upgrade moved to the new commit |
| macOS 26, Apple Silicon | `pipx install <wheel>` (pipx 1.22, uv backend, Python 3.13) and `pipx install --backend pip git+file://<this repo>@<branch>` (Python 3.12) | smoke passed on each |
| macOS 26, x86_64 Python under Rosetta 2 (stands in for an Intel Mac) | `uv tool install <wheel>` with an x86_64 CPython 3.13 | smoke passed; this run found the `cryptography` problem above |
| macOS 26, Apple Silicon | `brew install` and `brew test` of the formula from a local tap (2026-12-24) | passed |
| macOS 26, Apple Silicon | the published 0.1.0 (2026-12-26): the one-line install into an empty home, daemon start and stop | passed |
| macOS 26, Apple Silicon | the published 0.1.0 (2026-12-26): `pepo update` from a test build numbered 0.0.9, installed with uv | passed |
| macOS 26, Apple Silicon | the published 0.1.0 (2026-12-26): `brew install TGoddessana/pepo/pepo` and `brew test` | passed |
| Linux x86_64 | `brew install` and `brew test` of the published formula, on GitHub's runner (the tap's workflow) | passed |
| Linux x86_64 and arm64 | `install.sh --from <wheel>` and pipx, on GitHub's runners (CI) | smoke passed |
| A real Intel Mac | `install.sh --from <wheel>` and pipx, on GitHub's runner (CI) | smoke passed |
| PyPI | | not published |

Python versions: the unit test subset (458 tests: contracts, daemon, store, git, pty, agents,
workspace, skills, attention, packaging, terminal widget and app) passed on 3.12.12, 3.13.2 and
3.14.3 on macOS arm64. Under the x86_64 Python on Rosetta, 456 passed and 2 timing assertions
failed because emulated start-up is slower (a hook must finish in 200 ms; a 5 s wait).

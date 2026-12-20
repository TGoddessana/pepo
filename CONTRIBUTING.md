# Contributing to pepo

Thanks for looking. pepo is a terminal-only take on [stablyai/orca](https://github.com/stablyai/orca):
when a design question comes up, the default answer is "what orca does at commit `19f0a42`, adapted
to a terminal". `ROADMAP.md` (Korean) lists what is built, what is planned and what is left out on
purpose; the design notes are the `docs/*.html` files.

## Set up

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), git and (for the terminal tests)
tmux.

```sh
git clone https://github.com/TGoddessana/pepo
cd pepo
uv sync                 # creates .venv with the pinned runtime and dev dependencies (uv.lock)
uv run pepo --version
```

To compare with orca, keep a read-only clone where the code comments expect it (`tmp/` is
git-ignored):

```sh
git clone https://github.com/stablyai/orca tmp/orca
git -C tmp/orca checkout 19f0a42
```

Run your working copy without touching a pepo you use for real work:

```sh
export PEPO_HOME=/tmp/pepo-dev PEPO_WORKSPACES=/tmp/pepo-dev/workspaces
uv run pepo             # the app; it starts the daemon of this checkout
uv run pepo tui demo    # the app on demo data, no daemon
uv run pepo daemon stop --all
```

## Checks

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/contracts tests/daemon      # a part
uv run pytest                                   # everything: 15 to 25 minutes
PEPO_SLOW=1 uv run pytest tests/tmuxkeys        # the slow tmux key tests
uv run pytest tests/tui/test_snapshots.py --snapshot-update   # after an intended screen change
```

Packaging checks, the same ones CI runs:

```sh
uv build --out-dir dist
python scripts/check_wheel.py dist              # every file of src/pepo is in the wheel
uv tool install --force dist/pepo-*.whl && scripts/smoke.sh "$(uv tool dir --bin)/pepo"
shellcheck -s sh scripts/install.sh scripts/smoke.sh
```

CI (`.github/workflows/ci.yml`) runs lint, the test suite on Linux and macOS (arm64 and Intel)
with Python 3.12 to 3.14, and an install-and-smoke job on every platform.

## Rules for tests: never touch a real environment

Tests and experiments must not read or change the developer's own setup. `tests/conftest.py`
applies this to every test automatically; follow the same rules in scripts and by hand.

- **Temp homes.** `PEPO_HOME`, `PEPO_WORKSPACES`, `PEPO_SKILLS_HOME` and `PEPO_AGENT_HOME` point
  into pytest's `tmp_path`. Never write to `~/.pepo`, `~/pepo`, `~/.claude`, `~/.claude.json`,
  `~/.codex` or `~/.config`.
- **No real services.** Connector API roots point at a closed local port, `gh` at a missing
  binary and the token store at a file (`PEPO_TOKEN_STORE=file`) until a test starts a fake
  (`tests/fakes/`, `tools/fake-gh`). No test uses the macOS keychain.
- **No real agents.** Use `tools/fake-agent` (a Claude-shaped terminal agent with scenarios) and
  the fake chat adapter. A real `claude` or `codex` call belongs in a manual check, with the
  cheapest model passed by flag, never by a persistent command such as `/model` or `codex login`.
- **Private tmux servers.** tmux tests run `tmux -L pepo-test-<name> -f /dev/null` and kill that
  server afterwards. Never create panes in the developer's own tmux.
- **No clipboard, login shell or desktop notifications.** `PEPO_NO_CLIPBOARD=1` and
  `PEPO_NO_SHELL_PATH=1` are set for every test. A test that could reach the notifier sets
  `PEPO_NO_NOTIFY=1` (the package conftests and the e2e harness do) or replaces the runner.
- **Synthetic fixtures.** No transcripts, tokens, user names or home paths from a real machine in
  fixtures, snapshots or logs. Use `/Users/me/...`, `example.invalid` and made-up ids.
- **Clean up** what a test starts: daemons, pty hosts, tmux servers, temp dirs.

## How the code is organized

```
src/pepo/contracts/   pydantic models, RPC method table, SQL migrations, state tables
src/pepo/daemon/      socket server, lifecycle, launcher
src/pepo/<domain>/    store, pty, agents, git, workspace, chat, bots, orchestration,
                      connectors, automations, skills, attention, notify
src/pepo/cli/         one module per command group, thin RPC clients
src/pepo/tui/         the Textual app: widgets, screens, settings, onboarding, i18n
tests/                mirrors the packages; tests/e2e drives real daemons and tmux
tools/                fake-agent and fake-gh for tests
scripts/              install.sh, smoke.sh, check_wheel.py, update_formula.py
```

**Logic lives in the daemon.** The TUI and the CLI only call RPC methods and render the answers.
A feature is done when it is reachable from the daemon RPC, the CLI and, where orca has a screen
for it, the TUI.

**Contracts first.** `src/pepo/contracts` is the shared agreement between the daemon and its
clients:

- `rpc.py` holds `CONTRACT_VERSION` and `METHODS`, the table of every RPC method with its params
  and result models. `models.py` holds the records. `status.py` holds the state tables.
- A schema change is a new file `sql/NNN_name.sql`. Migrations only go forward and existing files
  are never edited.
- Changing a method or a model bumps `CONTRACT_VERSION` (minor for additions) and gets a test in
  `tests/contracts`.

**Domains plug in, they do not import each other.** A domain package has an `rpc.py` with
`setup(daemon)` and `@rpc_method("name")` handlers (`contracts/runtime.py`). The daemon loads
them in `SETUP_ORDER`. Domains reach each other through `daemon.service("name")`.

**Lanes.** Larger pieces of work are split into lanes that run in parallel, each in its own git
worktree and branch. To keep merges easy a lane puts new code in new files, touches shared files
(`contracts/rpc.py`, `contracts/models.py`, registries, `pyproject.toml`) only with small
additions, owns its own migration number and contract version, and adds UI strings in its own
`src/pepo/tui/i18n/en.d/<lane>.json`. The registries are discovered, not edited: a CLI group is
any `pepo/cli/<name>.py` with `register(subparsers)`, a TUI view or settings section is a module
in `pepo/tui/plugins/`.

## Conventions

- **UI text** is English, uses orca's own words for labels, and goes through `t("key")` with the
  string in `src/pepo/tui/i18n/en.d/*.json`.
- **orca references.** A rule taken from orca gets a comment with the orca `path:line` it comes
  from. A file ported nearly verbatim is listed in `THIRD_PARTY_NOTICES.md` (orca is MIT).
- **Glyphs.** Every symbol drawn in the TUI must have an ASCII fallback (`tui/glyphs.py`);
  `tests/tui/test_glyphs_allowlist.py` enforces the allowed set.
- **Project docs** (`ROADMAP.md`, `docs/*.html`) are written in Korean, in plain words.
  `README.md`, `docs/INSTALL.md`, `docs/RELEASING.md` and this file are English.
- **Commits** say what changed and why. One topic per pull request, with tests.
- Ruff settings are in `pyproject.toml` (line length 100, rules E, F, I, B, UP).

## Releasing

See [docs/RELEASING.md](docs/RELEASING.md).

## License

By contributing you agree that your contribution is licensed under the [MIT License](LICENSE).

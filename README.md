<p align="center">
  <img src="assets/banner.png" alt="pepo: agents in parallel, in your terminal" width="640">
</p>

<p align="center">
  <b>Run many coding agents side by side, each in its own git worktree, from one terminal app.</b><br>
  Bots take the work, agents do it in parallel, and you are asked only when a decision is yours.
</p>

<p align="center">
  <a href="https://github.com/TGoddessana/pepo/actions/workflows/ci.yml"><img src="https://github.com/TGoddessana/pepo/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3fb950" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.12, 3.13, 3.14">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-8b93a1" alt="macOS and Linux">
  <img src="https://img.shields.io/badge/runs%20in-your%20terminal%20%2B%20tmux-64e8c0" alt="Runs in your terminal and in tmux">
</p>

<p align="center">
  <b>English</b> · <a href="README.ko.md">한국어</a>
</p>

<p align="center">
  <img src="assets/screens/main.png" alt="pepo with three agents in three worktrees: one asks for permission, one works, one is done" width="100%">
</p>

pepo is a terminal-only take on [stablyai/orca](https://github.com/stablyai/orca) (MIT), rebuilt in
Python and [Textual](https://textual.textualize.io/). A small background daemon keeps your
terminals, agents, bots and schedules alive; the app and the `pepo` command are thin clients of it.
Close the window, come back tomorrow, everything is still there.

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
pepo doctor   # what is missing, with the command that fixes it
pepo          # open the app
```

## Why pepo

- **Agents in parallel, without stepping on each other.** Every workspace is a git worktree on its
  own branch. Start Claude Code in one, Codex in another, a third agent in a third, and watch the
  sidebar: working, needs you, done.
- **Bots that own a job.** A bot is a long-lived agent with a home chat, a list of items and a
  purpose. It starts workers, tracks what is in progress, and puts a question in **Needs you** only
  when the answer has to come from you.
- **One app, in the terminal you already have.** No Electron, no browser tab. pepo runs the same in
  a plain terminal and inside a tmux pane, it never splits your tmux window or changes a tmux
  option, and `pepo doctor` tells you which settings are worth having.
- **The whole loop, not just the launch.** Diff, stage by hunk, leave review notes that go back to
  the agent, draft the commit message and the pull request with an agent, read checks, keep a
  board, clean up finished worktrees.
- **Yours.** No account, no cloud, no telemetry. Connectors (Slack, Telegram, GitHub, Linear) talk
  to those services straight from your machine. pepo never copies or stores an agent's sign-in.
  It reads who a folder is signed in as to label accounts, and, to show plan usage, it reads the
  sign-in token for one request to that provider's own usage API (`pepo usage polling off` stops
  it for Claude; switching an agent off in Settings > Agents stops it for that agent). What it
  reads and where is listed in [SECURITY.md](SECURITY.md).
- **Light.** On an Apple M1 the app and its daemon together took 123 to 137 MB with up to twelve
  terminals open, in 2 to 3 processes (one run on 2026-12-20 with `bench/bench_pepo.sh`). orca
  v1.4.304 took 695 to 1,483 MB in the same four scenarios on the same machine (medians of three
  runs, measured 2026-12-11). The agent CLIs themselves are not counted on either side. Scripts and
  method: [bench/](bench/README.md).

## Install

pepo runs on macOS (Apple Silicon and Intel) and Linux (x86_64 and arm64) with Python 3.12, 3.13 or
3.14. The installer brings a Python if you have none.

With Homebrew (macOS and Linux):

```sh
brew install TGoddessana/pepo/pepo
```

Or with one line, on any supported macOS or Linux (Ubuntu and Debian included):

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
```

The script never uses `sudo` and writes only inside your home directory: it finds or installs
[uv](https://docs.astral.sh/uv/), installs pepo into its own environment and links `~/.local/bin/pepo`.
Read it first if you like: [scripts/install.sh](scripts/install.sh).

Other ways, all giving the same `pepo` command:

```sh
uv tool install git+https://github.com/TGoddessana/pepo      # uv
pipx install git+https://github.com/TGoddessana/pepo         # pipx (Python 3.12+)
```

**Updates.** The app says once when a new version is out. `pepo update` installs it the way pepo was
installed (Homebrew, the script, uv or pipx) and offers to restart the daemon. pepo never updates
itself. The check is one request a day to GitHub that carries nothing about you;
`pepo update --notices off` stops it.

From a checkout, for development:

```sh
git clone https://github.com/TGoddessana/pepo && cd pepo
uv sync
uv run pepo
```

What you need besides pepo:

| Needed | Why |
|---|---|
| git 2.31+ | every project is a git repository, every workspace a worktree |
| an agent CLI | pepo starts agents, it does not ship one you can sign in to. Claude Code and Codex are the two it knows best |
| `gh` (optional) | pull requests, checks, issues, the GitHub connector |
| tmux (optional) | keeps the app on screen when the terminal window closes |

pepo is not on PyPI yet, so `pip install pepo` does not install this program. Options, upgrade,
uninstall, troubleshooting and exactly what was tested on which platform are in
[docs/INSTALL.md](docs/INSTALL.md).

## Quick start

Five commands from nothing to an agent at work. Replace the path and the id with yours.

```sh
pepo doctor                          # 1. requirements and terminal settings
pepo daemon start                    # 2. the background daemon
pepo project add ~/code/my-repo      # 3. a git repository becomes a project

# 4. a worktree on its own branch; prints its id (wt_...)
pepo worktree create --project my-repo --name fix-login --plain

# 5. an agent starts in that worktree
pepo agent launch --worktree wt_0123456789ab "fix the login redirect, test first"
```

Then open the app and watch it:

```sh
pepo
```

You can do all of it from inside the app instead: `pepo` starts the daemon by itself, the first run
walks you through five short setup pages, and `Ctrl+N` makes a workspace and starts an agent in it.
To look around before adding anything, `pepo tui demo` opens the app on demo data, with no daemon.

> [!NOTE]
> Like orca, pepo starts agents with **full access** by default: they run commands and edit files
> without asking. Use it in projects you trust, or pick another default under
> Settings > Agents > Permissions (Ask for approval, Accept edits, Approve for me).

When you are done: quitting the app (`Ctrl+Q`) leaves the daemon and your agents running.
`pepo daemon stop` ends the daemon and keeps the terminals; `pepo daemon stop --all` ends those too.

## A tour

> The screenshots are the real app on a scratch repository. The agents in them are the token-free
> stand-in this repository uses for its tests (`tools/fake-agent`), which is why the terminal says
> "Fake Agent". Nothing here is a mockup.

### Workspaces, worktrees and agents

The picture at the top is the main screen: bots and projects on the left, the agent's terminal in
the middle, what needs you on the right.

- A **project** is a git repository. A **workspace** is a git worktree of it on its own branch,
  made under `~/pepo/workspaces` and set up by the `orca.yaml` or `pepo.yaml` hooks of the repository.
- **47 agents**, every one in orca's catalog, can be started in a terminal with the right prompt
  and permission flags (`pepo agent catalog`). Claude (through the Claude Agent SDK), Codex
  (through `codex app-server`) and 22 agents that speak ACP can also open as a **chat** with
  rendered messages, diffs, questions and permission cards. Claude Code Agent Teams run with
  their teammates as pepo terminal tabs (`pepo agent teams`).
- The sidebar follows each agent through **status hooks**: working, waiting for permission, done.
  29 agents report this way: all 23 of orca's hook targets and 6 that report through a plugin
  inside the agent. Seven get their hooks per run (Claude, Codex, OpenCode, OpenCode 2, MiMo
  Code, Pi and OMP): pepo writes nothing into their config. For the other 22 the hooks go into
  the agent's own config, only when you turn them on (`pepo agent hooks install`). The one thing
  pepo writes on its own is Claude Code's folder trust entry for the worktrees it creates, like
  orca; Settings > Agents turns that off.
- Terminals live in a separate small process, so they survive a daemon restart. `Ctrl+]` `a`
  attaches one full screen.

### Bots and Needs you

<p align="center">
  <img src="assets/screens/bot-home.png" alt="A bot's Home Chat: the owner asks, the bot reports and says what it needs" width="100%">
</p>

- A bot has a **Home Chat**, **items** (Planned, In progress, Waiting, Needs you, Done) and a
  `SOUL.md` that says what it is for. `pepo bot create scout --purpose "..."` makes one.
- When a bot needs a decision it asks with options and a recommendation. The question waits in
  **Needs you**; answer with one key and the bot goes on.

<p align="center">
  <img src="assets/screens/needs-you.png" alt="A Needs you card: a question from the bot with three options and a recommendation" width="100%">
</p>

- **Group rooms** put several bots in one conversation, and `@name` hands the turn to another bot.
- **Teammates** can ask a bot from Slack or Telegram; who may ask is checked by the daemon.
- **Look around** and **Tidy up** let a bot look for work and clean its own notes on a schedule.

### Orchestration

A coordinating agent can start workers, hand out tasks, exchange mail, wait on gates and review
results through `pepo orchestration` (31 commands), in new worktrees or in its own. Workers show up
under the agent or bot that started them, with their state and a countdown before a finished one
closes. Two bundled skills teach agents the CLI: `pepo skills install pepo-orchestration pepo-cli`.

### Automations and connectors

- **Automations** run a bot or a project agent on a schedule (presets, cron, RRULE, once) or when
  something happens in a connector, with an optional precheck command that can skip the run.
- **Connectors**: Slack (Socket Mode), Telegram, GitHub (through `gh`) and Linear, connected
  directly from your machine. Tokens go to the macOS keychain, or to an owner-only file on Linux.

### Source control, pull requests and checks

<p align="center">
  <img src="assets/screens/source-control.png" alt="Source Control: changed files on the left, a unified diff on the right, stage by file or hunk" width="100%">
</p>

- Changes, staged and unstaged, stage or discard by file or by hunk, and the sync menu: fetch,
  pull, push, force push with lease, rebase from base, publish, with continue and abort for a
  paused merge, rebase, cherry-pick or revert.
- **Review notes** on lines of the diff follow those lines as the file changes, and are sent to the
  agent working in that workspace.
- **AI drafts** for the commit message, the pull request text and the branch name, by any of 14
  generation agents or a command of your own.
- A **pull request page** with checks and their logs, viewed files, labels, assignees, review
  threads and stacked merges, through the GitHub CLI.
- Also in every workspace: listening **ports** by workspace, and a file **explorer** with content
  search and delete to trash with undo. Files open in your `$EDITOR`.

### Board and cleanup

<p align="center">
  <img src="assets/screens/board.png" alt="Workspace Board: workspaces grouped by status with their agents" width="100%">
</p>

Every workspace sits in a status of the board (your own columns, pin, sort, group, filter), with
optional two-way status sync to Linear issues. Cleanup rules per project remove finished worktrees
on their own; there is a preview, an archive and a restore, and a worktree with unsaved work is
protected.

### Usage, session history, accounts and MCP

<p align="center">
  <img src="assets/screens/usage.png" alt="Settings, Stats and Usage: plan usage windows per account, the usage polling switch and Refresh" width="100%">
</p>

- **Usage**: tokens and estimated cost per provider, model, project and day for Claude, Codex,
  OpenCode and Muse, read from the agents' own session records on your computer (`pepo usage`).
  Token tracking is off until you turn it on. Plan usage (the 5 hour, weekly and monthly windows)
  is asked from Claude, Codex, Grok and GitHub Copilot for every account, also ones nothing has
  run on yet (`pepo usage limits`, `pepo usage polling`).
- **Session history**: past sessions of 26 agents (the ones orca reads), with full-text search,
  resume in the worktree a session ran in, delete to the Trash, and Claude's subagent transcripts
  under their parent (`pepo sessions`, `pepo search <words>`).

<p align="center">
  <img src="assets/screens/session-history.png" alt="Agent Session History: past sessions with project, branch and age" width="100%">
</p>

- **Accounts**: several Claude, Codex, OpenCode and Devin sign-ins, one folder each, switched
  while agents run (`pepo account`). The sign-in itself is done by the agent's own login, in that
  folder. Switching at a spent limit can be automatic (`pepo account auto on`, off by default).
  For Antigravity, Gemini, Grok, Cursor and Copilot pepo shows who is signed in and changes nothing.
- **MCP servers**: one list for 11 agents (`pepo mcp`), written into each agent's own config in
  that agent's format, or handed over through a bridge command so a server's secrets stay with
  pepo. pepo can sign in to an HTTP server itself (OAuth), knows 21 well-known servers by name
  (`pepo mcp catalog`) and can switch a server on per project.

## Keys

Everything is in the palette: `Ctrl+K`, then type. `?` shows the keys for where you are.

| Key | Does |
|---|---|
| `Ctrl+K` | search everything: workspaces, agents, bots, screens, settings |
| `Ctrl+N` | new workspace |
| `Ctrl+B` / `Ctrl+L` | show or hide the sidebar / the right panel |
| `Tab` / `Shift+Tab` | move focus |
| `Enter` | open the workspace or agent under the cursor |
| `?` | keyboard help |
| `Ctrl+Q` | quit the app (the daemon and your agents keep running) |

Inside a terminal tab your keys go to the program in it, so pepo's own keys come after the prefix
`Ctrl+]`:

| Key | Does |
|---|---|
| `Ctrl+]` `k` | search everything |
| `Ctrl+]` `w` | new workspace |
| `Ctrl+]` `n` / `p` / `1`-`9` | next tab / previous tab / go to a tab |
| `Ctrl+]` `s` | focus the sidebar |
| `Ctrl+]` `b` / `l` | show or hide the sidebar / the right panel |
| `Ctrl+]` `a` | attach the terminal full screen (`Ctrl+]` comes back) |
| `Ctrl+]` `o` | keep a finished worker open |
| `Ctrl+]` `]` | send a real `Ctrl+]` to the program |
| `Ctrl+]` `q` | quit the app |

Every key can be changed under Settings > Shortcuts or in `~/.pepo/keybindings.json`.

## The command line

Everything the app does goes through the daemon, and the `pepo` command reaches the same things.

| Command | For |
|---|---|
| `pepo` | the app |
| `pepo doctor` | check git, agent CLIs, terminal and tmux settings (read only) |
| `pepo status` | what is running and what needs you |
| `pepo project`, `pepo worktree`, `pepo terminal`, `pepo attach` | projects, worktrees, daemon terminals |
| `pepo agent` | start and list agents, the catalog, status hooks |
| `pepo chat` | structured chats with Claude, Codex and ACP agents |
| `pepo bot` | bots, their chats, items, group rooms, teammates |
| `pepo orchestration` | workers, tasks, gates and agent mail |
| `pepo automations`, `pepo connectors` | schedules, events, Slack / Telegram / GitHub / Linear |
| `pepo workspace` | source control, pull request, ports, files, board, cleanup |
| `pepo usage`, `pepo sessions`, `pepo search` | tokens and cost, past sessions, full-text search |
| `pepo account`, `pepo mcp`, `pepo skills` | provider accounts, MCP servers, bundled agent skills |
| `pepo daemon` | start, stop, status, logs |

## How it is built

```
  pepo (TUI) ──┐
  pepo <cmd> ──┼── JSON-RPC over a Unix socket ──▶ pepo daemon ──▶ SQLite (~/.pepo)
  agents, bots ┘                                    │  agents, chats, bots, scheduler,
  calling `pepo`                                    │  connectors, git, usage
                                                    └──▶ pty host ──▶ your terminals
```

Logic lives in the daemon; the app and the CLI only call it and draw the answers. The contract
between them (pydantic models, the RPC method table, forward-only SQL migrations) is in
`src/pepo/contracts`. Design notes are in the [docs/](docs/) folder (Korean). They are HTML pages:
clone the repository and open `docs/index.html` in a browser.

## pepo and orca

pepo is inspired by [stablyai/orca](https://github.com/stablyai/orca) and follows it closely on
purpose: for every design question the default answer is "what orca does at commit `19f0a42`,
adapted to a terminal". It uses orca's words for things and reads a repository's `orca.yaml` hooks.
pepo is an independent project and is not affiliated with orca or its authors.

What is different:

| | orca | pepo |
|---|---|---|
| Runs as | a desktop app (Electron) | one terminal app, also inside a tmux pane |
| Written in | TypeScript | Python 3.12+, Textual |
| Account and cloud | Orca account and Orca Cloud features | none: no account, no cloud, connectors connect directly |
| Editor and browser | built in | not built in: your `$EDITOR`, your browser |
| Telemetry | anonymous usage data with an opt-out | none |
| Updates | auto update | a notice, and `pepo update` when you want it |
| Platforms | macOS, Windows, Linux, and a mobile app | macOS and Linux |

Where a file ports orca's tables, schemas or text closely, the code cites the orca path and line,
and the file is listed with orca's MIT notice in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Platforms

| | Supported |
|---|---|
| macOS | 11 or newer, Apple Silicon (arm64) and Intel (x86_64) |
| Linux | x86_64 and arm64 (aarch64), glibc 2.17 or newer |
| Python | 3.12, 3.13, 3.14 |
| Not supported | Windows, WSL, Alpine/musl, 32-bit CPUs |

A fresh install takes about 450 MB on disk, almost all of it the Claude Agent SDK, which carries
its own copy of the Claude Code CLI for the chat view. pepo's own code is about 5 MB.

## Status

pepo is at **0.1.0**, its first public version. It was built fast; here is what that means in
plain terms.

- **Built and tested**: everything in the tour above. The test suite has about 2,800 tests and runs
  on fakes: no test calls a real model, a real GitHub or a real Slack.
- **Run on macOS, Apple Silicon**: the install paths that can be run before anything is published
  (local wheel, uv, pipx, the installer script) with a smoke test, listed in
  [docs/INSTALL.md](docs/INSTALL.md), and the app in and out of tmux. Real Claude Code and Codex
  were used in short experiments while building; daily use by the author starts with this release.
- **Not checked yet**: Linux has only the CI workflow, which has not run before this repository
  went public. A real Intel Mac has not been tried (an x86_64 Python under Rosetta has). Adding and
  switching real provider accounts, the providers' real usage APIs, a real MCP sign-in, writing to
  real GitHub pull requests and a real Linear workspace were only run against stand-ins. Of the 47
  agents in the catalog only Claude Code, Codex, OpenCode and an old Antigravity are installed on
  the author's machine: the hooks, plugins, session formats and chat dialects of the others were
  ported from orca's source and checked against stand-ins written in each agent's real format.
  A real Claude Code Agent Team was not run.
- **Not there**: Discord (the option exists and answers "not available yet"). Plan usage for
  Cursor, Gemini, Kimi, MiniMax, DeepSeek, ZCode, OpenCode Go, Muse and Antigravity, switching
  between saved Antigravity accounts, and Hermes named profiles for status hooks. 17 catalog
  agents have no hook system: those start fine, pepo just cannot see their state.
- **Out of scope by design**: built-in browser and editor, drag and drop, a mobile app, Orca Cloud
  features, telemetry, updates that install themselves.
- **Next**: remote hosts over ssh, more git hosts, Google, local webhooks.

The full list, with dates and decisions, is in [ROADMAP.md](ROADMAP.md) (Korean) and
[CHANGELOG.md](CHANGELOG.md). If something does not work for you, that is a bug worth an
[issue](https://github.com/TGoddessana/pepo/issues).

## Contributing

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup, the checks
CI runs, how the code is organized and the one hard rule: tests and experiments never touch a real
environment. Security reports: [SECURITY.md](SECURITY.md). Be kind: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## License

[MIT](LICENSE). Parts ported from orca are covered by orca's MIT license, reproduced in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

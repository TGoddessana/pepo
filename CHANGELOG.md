# Changelog

All notable changes to pepo are written here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the version is 0.x, a minor
release may change the daemon RPC contract (`pepo version` prints the contract version) and the
database is migrated forward automatically.

## [Unreleased]

## [0.1.0] - 2026-12-24

First public release. pepo is a terminal-only take on [stablyai/orca](https://github.com/stablyai/orca)
at commit `19f0a42`: the same ideas and words, rebuilt in Python and Textual around a background
daemon.

### Added

- **Daemon and clients.** `pepo daemon` owns terminals, agents, bots, chats, the scheduler and the
  SQLite store, and speaks JSON-RPC 2.0 over a Unix socket. The TUI (`pepo`) and every CLI command
  are thin clients. Terminals live in a separate pty host and survive a daemon restart.
- **Workspaces.** Projects are git repositories; each workspace is a git worktree on its own
  branch, with `orca.yaml` / `pepo.yaml` setup and archive hooks, folder trust for Claude Code, and
  a sidebar that shows what every agent is doing.
- **Terminals in the app.** Terminal tabs are a pyte-based widget inside the one app, which runs
  the same inside a tmux pane and outside tmux. `Ctrl+]` `a` attaches a terminal full screen.
  `pepo doctor` explains the tmux and terminal settings that matter and never changes them.
- **Agents.** A catalog of 47 coding agents, all of orca's, that start in a terminal with the
  right prompt and permission flags (`pepo agent catalog`), including Claude Code Agent Teams with
  teammates as pepo terminal tabs (`pepo agent teams`). Chats with rendered messages, diffs,
  questions and permission cards for Claude (Claude Agent SDK), Codex (`codex app-server`) and 22
  agents that speak ACP, with a minimum-version check before a start, the agent's model list
  (`pepo agent models`), notes for subagents, background tasks and usage limits, and optional
  shared ACP servers (`acp_shared_servers`, off by default). Status hooks for 29 agents: all 23
  of orca's hook targets and 6 that report through a plugin inside the agent. Seven get them per
  run (Claude, Codex, OpenCode, OpenCode 2, MiMo Code, Pi, OMP), so pepo writes nothing into
  their config; the other 22 only after `pepo agent hooks install <agent>`, which keeps the
  config file's mode and what you wrote in it, and leaves the version it replaced beside it as
  `<file>.bak`.
- **Bots.** Long-lived agents with a home chat, items (Needs you, In progress, Done), item windows,
  group rooms with mentions, templates, teammates with who-can-ask rules, Look around, Tidy up and
  suggestions.
- **Orchestration.** A coordinator agent starts workers, hands out tasks, exchanges mail, waits on
  gates and reviews results through `pepo orchestration` (31 commands), with the worker dock,
  approvals and auto-close in the TUI. Bundled skills teach agents the CLI. Workers can be chats
  or terminals: mail is typed into Claude, Codex and the hook-reporting terminal agents, and a
  worker's permission prompt is answered from pepo for Claude and Codex (through their hook) and
  for Antigravity (through its on-screen dialog).
- **Automations.** Runs on a schedule (rrule, cron, once) or on connector events, for bots and
  projects.
- **Connectors.** Slack (Socket Mode), Telegram, GitHub (through `gh`) and Linear, connected
  directly from your machine. Tokens go to the macOS keychain or an owner-only file.
- **Source control and review.** Changes, staging, hunks, and orca's sync menu (fetch, pull,
  fast-forward, sync, push, force push with lease, rebase from base, publish) with continue and
  abort for a paused merge, rebase, cherry-pick or revert. Unified diff with image and encoding
  handling and review notes that follow their lines and go to the agent. Commit messages, pull
  request text and branch names written by any of 14 generation agents or a command of your own.
  Pull request page with checks, viewed files, labels, assignees, reactions, review threads,
  @mention completion in comments and stacked merges.
- **Board, cleanup, ports, files.** A workspace board with your own columns, status icons and
  two-way Linear status sync; cleanup rules per project that run on their own, with preview, archive and restore;
  listening ports by workspace; a file explorer with content search and delete to trash with undo.
  Cleanup follows orca's evidence: "merged" needs commits of the workspace's own that landed in
  the base (a squash, a rebase or a merged pull request), a workspace with nothing beyond its base
  is "unchanged" and waits its idle days, and a branch goes with its folder only when its work is
  proven to be in the base.
- **Usage and history.** Tokens and estimated cost per provider (Claude, Codex, OpenCode, Muse),
  model, project and day read from the agents' own records (`pepo usage`), off until you turn it
  on. Plan usage for Claude, Codex, Grok and GitHub Copilot, asked for every account
  (`pepo usage limits --refresh`, `pepo usage polling`); an agent that is switched off in
  Settings > Agents is not asked about, and a usage request never follows a redirect. Past sessions of the 26 agents orca
  reads, with full-text search, resume, delete to the Trash and Claude's subagent transcripts
  (`pepo sessions`, `pepo sessions delete`, `pepo sessions subagents`, `pepo search`).
- **AI provider accounts.** Several Claude, Codex, OpenCode and Devin sign-ins, one folder each,
  switched while agents run (`pepo account`), by hand or automatically at a spent limit
  (`pepo account auto|order|pause|unpause`, off by default). Read-only sign-in rows for
  Antigravity, Gemini, Grok, Cursor and Copilot. pepo never copies or stores a sign-in. It reads
  who a folder is signed in as to label the account, and for plan usage it reads the sign-in
  token for one request to that provider's own usage API (see `SECURITY.md`). On a managed Claude
  account, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`,
  `AWS_BEARER_TOKEN_BEDROCK` and auth-like `ANTHROPIC_CUSTOM_HEADERS` from pepo's own environment
  do not reach the agent.
- **MCP servers.** One list for 11 agents, at user or project scope (`pepo mcp`): written into
  each agent's own config in its own format, or handed over through a bridge
  (`pepo mcp connect`) so a server's command, headers and tokens stay with pepo. pepo's own OAuth
  sign-in to HTTP servers (`pepo mcp signin`, `signout`), a catalog of 21 well-known servers
  (`pepo mcp catalog`, `pepo mcp add --catalog`), and per-project on and off
  (`pepo mcp workspaces`).
- **Private by default.** `~/.pepo` is owner-only (0700; databases and terminal logs 0600).
  "Clear search data" removes the searchable copy of sessions from the disk, not only from the
  index. What pepo reads and writes outside its own folder is listed in `SECURITY.md`.
- **Settings and onboarding.** orca's settings sections adapted to a terminal, light and dark
  themes, rebindable shortcuts in `keybindings.json`, a five-page first run and a setup checklist.
- **Install and first run.** One-command installer (`scripts/install.sh`), `uv tool` / `pipx` /
  Homebrew tap installs, `pepo --version`, and `pepo doctor` naming missing requirements (git, an
  agent CLI, optional GitHub CLI and tmux) with the fix. The daemon picks up tools installed after
  it started by reading the login shell's PATH. Supported: macOS on Apple Silicon and Intel, Linux
  on x86_64 and arm64, Python 3.12 to 3.14.
- **Updates.** The app says once when a newer release exists (one anonymous request to GitHub a
  day; `pepo update --notices off` stops it). `pepo update` installs it the way pepo was installed
  (Homebrew, the install script, uv or pipx) and offers to restart the daemon; `--check` and
  `--json` only look.

### Not in this release

Built-in browser, Monaco editor, drag and drop, the mobile app, Orca Cloud features, telemetry and
updates that install themselves are out of scope by design. Remote hosts over ssh, other git hosts, Google and webhooks
are planned (see `ROADMAP.md`).

[Unreleased]: https://github.com/TGoddessana/pepo/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/TGoddessana/pepo/releases/tag/v0.1.0

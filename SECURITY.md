# Security Policy

## Reporting a vulnerability

**Please do not report exploitable vulnerabilities in public issues, pull requests or discussions.**

Report them privately through GitHub:
[**Security > Report a vulnerability**](https://github.com/TGoddessana/pepo/security/advisories/new).

Include:

- the affected part (daemon RPC, CLI, TUI, pty host, agent hooks, a connector, the install script)
- the pepo version (`pepo --version`) or commit, your OS and Python version
- a complete reproducer that you ran yourself on the latest release or `main`
- the boundary that is crossed: who the attacker is, what they start with, what they gain

You should get a first answer within a week. Fixes are released as a new version; only the latest
release is supported while pepo is 0.x.

## What pepo is, for threat modeling

pepo is a local tool. It runs terminals, coding agents and git **with your own user's
permissions**, on purpose. The daemon listens on a Unix socket inside `~/.pepo/run` (owner-only),
never on a network port. Connectors (Slack, Telegram, GitHub, Linear) talk straight from your
machine to those services; there is no pepo cloud, no account and no telemetry.

The app asks GitHub once a day which pepo release is the newest (a `HEAD` request to
`github.com/TGoddessana/pepo/releases/latest`, with no identifier and no version in it) and shows a
notice when there is a newer one. `pepo update --notices off` or `PEPO_NO_UPDATE_CHECK=1` stops it.
Only `pepo update`, run by you, installs anything.

### What pepo reads and writes outside `~/.pepo`

- **Its own data** is in `~/.pepo`, owner-only (the folder is 0700; databases, terminal logs,
  tokens and sockets are 0600). Worktrees are created under `~/pepo/workspaces`.
- **Sign-ins**: pepo never copies or stores an agent's sign-in, and never prints or logs one.
  It reads them in three ways:
  - To label accounts it reads who a folder is signed in as: `oauthAccount` (email, organization)
    in Claude's `.claude.json`, the email and plan claims of the id token in Codex's `auth.json`,
    and the signed-in name in the config files of Grok, Copilot, Gemini, Cursor and Antigravity.
  - To show plan usage it reads the sign-in token of Claude (the macOS keychain item
    `Claude Code-credentials`, else `.credentials.json`), Codex (`auth.json`) and Grok
    (`~/.grok/auth.json`) right before one request to that provider's own usage API
    (`api.anthropic.com`, `chatgpt.com`, `cli-chat-proxy.grok.com`), sends it there and nowhere
    else, and forgets it. A redirect is never followed, so the token cannot be passed on to
    another host. Copilot usage is asked by the GitHub CLI with its own sign-in. This runs
    every 15 minutes and is on by default, as in orca. To stop it: `pepo usage polling off` stops
    the Claude requests, and an agent that is switched Off in Settings > Agents (Claude, Codex,
    Grok, Copilot) is not asked about at all. macOS may ask before the keychain item is read.
  - pepo's own sign-ins to MCP servers (`pepo mcp signin`) are OAuth tokens pepo obtains itself.
    They are kept in pepo's token store (the macOS keychain, or `~/.pepo/secrets`, mode 0600) and
    removed by `pepo mcp signout`.

  The full list of files and requests is in `docs/11-p5-accounts.html`, section 10.6.
- **Claude Code folder trust**: when pepo starts Claude in a worktree it created, it marks that
  folder as trusted in Claude's `~/.claude.json`, like orca, so the agent does not stop at the
  trust dialog. Settings > Agents > "Trust the folder when pepo starts an agent" turns it off.
- **Only when you ask**: status hooks for 22 agents (`pepo agent hooks install`, removed with
  `remove`), MCP servers (`pepo mcp`) and skills are written into the agents' own config folders,
  keeping what you wrote there and the file's mode. Before a status hook install or an MCP
  change rewrites a config file of yours, the version it replaces is kept beside it as
  `<file>.bak` (one earlier version, same mode). Deleting a past session moves its files to
  the Trash. An ACP chat may write the agent's instruction file (`GEMINI.md`, `.goosehints` and
  the like) into the chat's working folder, as orca does.

### In scope

- **Credential leaks**: connector tokens (keychain or `~/.pepo/secrets`, mode 0600), caller
  tokens of agents, or hook payloads reaching a process, file or remote party that should not
  have them
- **Permission bypass**: an agent, bot, teammate or connector message doing something its
  who-can-ask rule, permission mode or caller identity does not allow
- **Injection from untrusted input**: command, argument or path injection through repository
  content, branch names, file names, issue or pull request text, chat messages from connectors,
  or `orca.yaml` / `pepo.yaml` in a project you have not trusted
- **The install script** doing anything other than what its header says

### Out of scope

- Anything that needs code already running as your own user (reading `~/.pepo`, calling the
  `pepo` CLI, an agent printing its own environment). Same user to same user is not a boundary.
  Another user of the same machine reading `~/.pepo` is in scope.
- What an agent does inside the permissions you gave it. Agents started by pepo default to full
  access, like orca; change it in Settings > Agents if you want to be asked.
- Bugs without a security impact (crashes, wrong output): please open a normal issue.

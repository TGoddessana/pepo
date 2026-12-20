---
name: pepo-cli
description: >-
  Operate pepo-managed projects, worktrees, terminals and agents through the `pepo` CLI. Use
  when the user says "$pepo-cli", "pepo worktree", "child worktree", "spawn codex/claude in a
  worktree", "read/send pepo terminal", "handoff" / "handover" / "give this to another agent",
  or "ask/tell/message another agent".
---

# pepo CLI

Use `pepo` when pepo's daemon is the source of truth for projects, worktrees, terminals and
agents. Use plain shell tools when pepo state does not matter.

## Start Here

Prefer `--json` for agent-driven calls, but run `skills get` without it so the guide stays
Markdown. If the CLI is missing, say so explicitly instead of inspecting source files first.
`pepo status` shows whether the daemon runs and what it holds.

In a bot chat, run each `pepo` command as its own Bash call: one plain `pepo ...` command, with
no `;`, `&&`, `||`, pipes (`| head`), redirects, `$(...)` or `echo ---` separators. A single
plain `pepo` call runs without asking your owner; a chained one waits for their approval. Make
several calls in one message instead. Output is short enough to read whole; `bot item list`,
`worktree list` and `orchestration inbox` take `--limit <n>`.

## Which command group

| Group                | Use it for                                                | Names its target by                       |
| -------------------- | --------------------------------------------------------- | ----------------------------------------- |
| `pepo orchestration` | work whose result comes back to you; mail between agents  | `dispatch:<id>`, `run:<id>`, `bot:<name>` |
| `pepo agent`         | work you hand over and are done with                      | an agent session id                       |
| `pepo terminal`      | shells, dev servers, screens                              | a terminal id                             |
| `pepo chat`          | a person looking into a chat                              | a chat id                                 |

A worker started with `pepo orchestration worker-start` belongs to `pepo orchestration` until it
closes: steer it with `send --to dispatch:<id>`, read it with `worker-read`, stop it with
`worker-stop`. Never use `pepo agent stop` or `pepo terminal send` on it: its Task would not know.
Load the `pepo-orchestration` skill before you start or manage workers.

## Full Handoffs

A full handoff transfers ownership to another agent or worktree, then the original agent stops.
Treat requests phrased as "hand off", "handoff", "handover", "give this to another agent", "give
this to another worktree", "another agent", or "another worktree" as full handoffs unless the
user expects the result back ("have another agent review this and report") or explicitly asks to
supervise, wait for results, track completion, coordinate a DAG, or manage ask/reply: those are
the `pepo-orchestration` skill.

A handoff is done when the new worktree id and agent session id have been reported and the
prompt was delivered with the launch. Do not wait for the receiving agent to finish. Do not use
`pepo orchestration task-create` or `pepo orchestration dispatch` for full handoffs: they record
work a coordinator follows. A one-way message needs no Task or Run.

Independent new-worktree handoff:

```text
pepo worktree create --name <task-name> --json
pepo agent launch --worktree <worktree_id> --agent codex --json "<task brief>"
```

For a requested model, add `--model <id>` to `agent launch`.

Handoff to an agent that is already running:

```text
pepo orchestration send --to terminal:<terminal_id> --subject "<task name>" --body "<task brief>" --json
```

## Starting agents

`agent launch` starts an agent in an existing worktree: a terminal agent by default,
`--mode chat` for a structured chat session. The prompt is the last argument.

```text
pepo agent launch --worktree <worktree_id> --agent claude --json "<prompt>"
pepo agent list --json
pepo agent list --worktree <worktree_id> --all --json
pepo agent stop <agent_session_id>
```

`agent list` shows each agent's `list_status` (working, waiting, permission, done, failed ...),
its `terminal_id`, and `last_text`, the last line it showed.

## Messaging agents

Send another agent a message with pepo mail, never by typing into its terminal:

Write multiline text to a file with your file tool, then pass that file: --body-file, --spec-file, git commit -F, gh ... --body-file.
Never use heredocs (<<) or here-strings (<<<); they can hang the shell.
If send or reply fails, do only what the CLI prints. Never retry on your own.

```text
pepo orchestration send --to <terminal:<id> | chat:<id> | bot:<name>> [--type question|dispatch|merge_ready|handoff] --subject "<topic>" --body "<message>" --json
pepo orchestration send --to bot:<name> --chat <chat_id> --type question --subject "<topic>" --body "<message>" --json
pepo orchestration send --to bot:<name> --item <n> --file <path> --type handoff --subject "<topic>" --body "<message>" --json
```

- Set `--type` for what you need: `question` when you want an answer (the receiver gets a reply
  hint), `dispatch` to give it a task, `merge_ready` when your branch is ready to merge,
  `handoff` to pass work on. Without `--type` the mail is `status`, an update that needs no
  answer.
- Address a terminal agent by `terminal:<terminal_id>` (from `agent list` or `terminal list`),
  a chat by `chat:<chat_id>`, a bot by `bot:<name>`. In a terminal, `PEPO_CALLER` is your own
  handle; never send to it.
- A bot's mail lands in its Home Chat. `--chat <id>` (from `pepo bot chats --bot <name>`) names
  another of its chats and `--chat new` starts one; `--item <n>` goes to the chat that owns the
  item, with each `--file <path>` attached.
- The receipt means the mail was stored, not that the agent read it. A chat gets the whole
  message as its next turn. A terminal agent is woken with one line naming
  `pepo orchestration check`, also while it works; it reads the mail by running that command and
  answers with `pepo orchestration reply --id <message_id> --body "<answer>" --json`.
- Mail comes from you, not the user. If mail is refused, follow the refusal or tell the user.
  Never fall back to `terminal send`.

## Projects and worktrees

A project is a git repository pepo tracks; a worktree is a git worktree of it with its own
branch, under pepo's workspaces folder.

```text
pepo project list --json
pepo project add --path /abs/repo --json
pepo worktree list --json
pepo worktree list --repo <project> --json
pepo worktree create --name <name> --json
pepo worktree create --name <name> --repo <project> --base-branch origin/main --comment "<memo>" --json
pepo worktree create --name <name> --setup skip --json
pepo worktree rm --worktree <selector> --json
```

- Without `--repo` (or `--project`), the project containing the current directory is used.
- Omit `--base-branch` for independent work so pepo uses the project's default base. Never base
  it on the current feature branch unless the user asks for stacked work.
- `--setup run|skip|inherit` controls the project's setup hook (`pepo.yaml` / `orca.yaml`).
- Selectors: an id, `id:<id>`, `name:<n>`, `branch:<b>`, `path:<p>`, or a bare name, branch or
  path. `worktree rm` refuses a dirty or busy worktree unless `--force`; `--delete-branch` also
  deletes a merged branch.

## Terminals

```text
pepo terminal list --worktree <worktree_id> --json
pepo terminal create --worktree <worktree_id> --title "dev" -- npm run dev
pepo terminal snapshot <terminal_id>
pepo terminal send <terminal_id> "npm test" --enter
pepo terminal close <terminal_id>
pepo attach <terminal_id> --readonly
```

- `terminal snapshot` prints the rendered screen. Use it before `terminal send` unless the next
  input is obvious.
- Use `terminal send` for shells, dev servers, REPLs and your own pane. Never use it to message
  another agent or answer its prompts, even when mail is refused; use `orchestration send`.
- `pepo attach` is for people; agents read with `snapshot`.

## Bots

`pepo bot --help` lists the bot commands this pepo has (chats, items, groups). Bots run as your
owner; follow the bot preamble when you are one.

## Skills

```text
pepo skills list
pepo skills get <name>
pepo skills install <name> --agent claude|codex|all
```

`skills install` copies the skill to `~/.agents/skills/<name>` and links it into each agent's
skills folder (`~/.claude/skills/<name>` for Claude Code; Codex reads `~/.agents/skills`).

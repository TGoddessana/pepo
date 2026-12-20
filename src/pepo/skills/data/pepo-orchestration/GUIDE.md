---
name: pepo-orchestration
description: >-
  Run work in separate pepo worker agents and get their results back. Use when
  the user invokes /pepo-orchestration, asks for pepo workers or supervision
  (monitor, task DAGs, ask/reply, decision gates), or asks to split,
  parallelize or fan out code changes across agents, worktrees or branches.
  Also use when you are a dispatched worker (a prompt with Task and Dispatch
  IDs: ask, worker_done).
---

# pepo orchestration

If your prompt has a preamble with Task and Dispatch IDs, you are a worker:
follow the preamble. To ask your coordinator, run `ask`, then end your turn;
pepo wakes you with the answer. To hand work off with nothing back, use `pepo-cli`.

## Recipe

Write multiline text to a file with your file tool, then pass that file: --body-file, --spec-file, git commit -F, gh ... --body-file.
Never use heredocs (<<) or here-strings (<<<); they can hang the shell.
If send, reply or worker-start fails, do only what the CLI prints and keep that file unchanged. Never retry on your own or with a new ID.
In a bot chat, run each `pepo` command as its own Bash call, without `;`, `&&`, `|`, `&`,
redirects or `echo ---` separators: a single plain `pepo` call runs without asking your owner,
a chained one waits for their approval. Make several calls in one message instead. A few always
ask: `run-use`, `reset`, `dispatch`, and a `worker-start` with another kind of agent,
`--terminal`, `--base-branch`, or `--retry-of` without `--agent claude`.

```text
pepo orchestration worker-start --spec "<task>" --task-title "<a few words>" --worktree current --agent <agent>
```

`--task-title` names the worker in pepo's lists; without it pepo shows the spec's first line.

`<agent>` is a pepo agent id (`claude`, `codex`): one the user named, else the
agent you are running as.

- Start independent workers at the same time, up to about 4 at once, and
  start the rest as those return. Separate tool calls often run one after
  another, so start each group from one shell command: load
  `references/parallel-start.md` for the form. In a bot chat, give each
  `worker-start` its own Bash call in one message instead.
  Then **end your turn**. "Report back" and
  "tell me when it's done" still mean end your turn; pepo wakes you and you
  report then.
- If a receipt has `Next:`, follow it. When pepo has nothing for you, end your
  turn.
- `--worktree current` (the default) uses your own worktree. For another
  existing one, when the user names it or when work is expected to continue on
  a worktree already in progress (a branch or PR from `pepo worktree list` with
  no live worker to message), pass `--worktree <selector>` and omit `--repo`;
  message a live worker already running there rather than starting a second
  one, and never touch unrelated active worktrees. Use a new git worktree only
  when the user asks or sharing would conflict (or by default for fresh,
  unrelated code work from a bot): `--worktree new-child --name <short-name>`
  (bots add `--repo <project>`; without `--name` it is named after a sea
  creature). If nothing needs to come back to you (the user will work in those
  chats), don't start workers; use `pepo-cli`.
- From a bot's chat, add `--item <n>` to link the worker to that item. Link
  every worker you start for an item, reviewers included.
- Add `--model` only if the user named one.
- If `worker-start` fails, do not rerun it; read `lastError` and load
  `references/recovery-and-cleanup.md`. A failed or blocked Task starts again only
  with `--retry-of <dispatch_id>`, its latest attempt.
- To talk to a worker, use
  `pepo orchestration send --to dispatch:<dispatch_id> --subject "<topic>" --body "<message>"`
  in any state. A finished or closed worker gets it as a follow-up Task and
  reports with `worker_done` again.
  Add `--interrupt` to stop a busy worker's current turn so the message is its
  next input; if that worker can't be interrupted it arrives as normal mail, and
  the receipt says which.
- Bots: status never wakes. To answer a bot waiting on you, use
  `pepo orchestration reply --id <message_id> --body "<answer>"`; to make one act,
  send `--type question` or `--type handoff`.

Never:

- Poll or run watch scripts: a script's plain `check` takes your mail, so it is
  hidden from you and pepo has nothing to wake you with. pepo wakes you.
- Steer, stop or read through a worker's terminal (`pepo terminal send`,
  `pepo agent stop`): a worker may be a chat with none, and typing can answer a
  prompt that is the user's to answer. Use `send` to steer and
  `pepo orchestration worker-read --dispatch <dispatch_id>` to read its recent
  output; both work for every worker.
- Make checkouts yourself; let `worker-start` create a worker's workspace.

## When pepo wakes you

- In a chat, each message arrives whole as its own message: act on it. In a
  terminal, pepo types one line naming a `check` command: run that command.
  Answer a `question` with
  `pepo orchestration reply --id <message_id> --body "<answer>"` when the answer
  follows from the task or the user's instructions; otherwise ask the user first.
- An `escalation` with `stopReason` means the worker stopped without
  `worker_done`: for `exited`, its process is gone: retry it (see
  `references/recovery-and-cleanup.md`) or tell the user; for other stop
  reasons, steer it with `send`, stop and retry it, or tell the user.
- An `escalation` that names a permission prompt means the worker waits for the
  user's answer. It is healthy: leave the prompt to the user. When the action is
  plainly wrong for the task, refuse it and say what to do instead; the worker
  reads the reason and carries on:
  `pepo orchestration deny --dispatch <dispatch_id> --prompt <approval_id> --reason "<why, and what to do instead>"`.
- A `worker_done` settles its Task; never mark a reported failure completed.
- When every worker has settled, report to the user per Task: outcome,
  evidence, open blockers.
- Lost track? `pepo orchestration inbox --terminal run:<run_id> --limit 50`
  shows mail `check` already handled, and `pepo orchestration run-show --id <run_id>`
  shows the Run's Tasks and workers.

Finished workers close on their own about 2 minutes after they report, unless
`worker-list` gives one a `next`; follow it. A worker in a new worktree stays
open for the user, except one a bot started. The worktree is never deleted.
`send` reopens a closed worker when you need it again.
Start a worker with `--keep-open` when the user will keep using its chat after
it reports: they want to watch it or talk to it. To keep one already started, run
`pepo orchestration worker-keep-open --dispatch <dispatch_id>`.

## Task spec

Make each spec self-contained: the target, the change, constraints, what the
worker may edit, and the evidence that proves it is done. Say what the
deliverable is. A failing command or check the worker runs is a result to
report (succeeded), not a failed Task, unless it keeps the worker from
finishing. A Task that succeeds unblocks its dependents even when its report
lists problems; if a later Task should start only on good results, start it
yourself after reading the report instead of making it depend on this one.
Send fixes to a worker unless the user gave them to you.

Fetch this guide once. Summarize the worker's evidence; rerun checks only for a
gap or contradiction.

## Safety

Silence, a timeout, or `unverifiable` liveness alone never proves exit or
authorizes autonomous recovery. For explicit user cancellation or assignment
abandonment, load `references/recovery-and-cleanup.md`: requesting a guarded stop
or fencing an assignment does not prove its agent stopped.

If a command says its outcome is unknown, the change may have happened: run the
`request-show` it prints, and repeat the command only with the `--retry-request`
id it prints.

## References

`pepo skills get pepo-orchestration --reference references/<file>.md`

| Situation                                      | Reference                            |
| ---------------------------------------------- | ------------------------------------ |
| Task DAGs, several Runs, an agent already open | `references/coordinator-loop.md`     |
| Group messages, decisions before a Task starts | `references/messaging-and-gates.md`  |
| A failed or unknown worker; retry, stop, reset | `references/recovery-and-cleanup.md` |
| How a worker ends: settled, ended, destroyed   | `references/worker-teardown.md`      |
| Several independent workers at once            | `references/parallel-start.md`       |

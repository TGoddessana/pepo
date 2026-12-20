# Messaging and gates

Handle a whole `check` batch before the next `check`.

Groups (`@all`, `@idle`, `@claude`, `@codex`) reach the live workers of your Run, never
yourself; `@worktree:<id>` reaches those that work in that worktree. Use groups only
for deliberate fan-out, and quote the address:

```text
pepo orchestration send --to "@all" --subject "<topic>" --body "<message>"
```

Mail reaches a busy worker too: a terminal worker reads it between two steps of its turn, a
chat worker with its next turn. To change its course at once:

```text
pepo orchestration send --to dispatch:<dispatch_id> --interrupt --subject "<topic>" --body "<message>"
```

The receipt's `interrupt:` line says what happened. pepo does not interrupt a worker that
waits on a permission prompt or a question, or a terminal where the user is typing; that mail
arrives as normal mail. `--delivery immediate` is the opposite: it refuses a busy or finished
worker, so nothing waits in a queue.

A bot gets mail in its Home Chat. `--chat <id>` (from `pepo bot chats --bot <name>`) names
another of its chats, `--chat new` starts one, and `--item <n>` sends it to the chat that owns
the item, with files if it needs them:

```text
pepo orchestration send --to bot:<name> --type question --chat <chat_id> --subject "<topic>" --body "<message>"
pepo orchestration send --to bot:<name> --type handoff --item <n> --file <path> --subject "<topic>" --body "<message>"
```

When a worker is to answer a question you took, add `--for <message_id>` to its
`worker-start` or to the `send` that directs it.

## A decision before a Task starts

A gate blocks a Task that has not started until someone decides:

```text
pepo orchestration gate-create --task <task_id> --question "<question>" --options '["<choice>", "<choice>"]'
pepo orchestration gate-resolve --id <gate_id> --resolution "<decision>"
pepo orchestration gate-list --status pending
```

The first resolution wins. The Task then becomes ready, or pending while a Task it depends on
is not done. A gate is refused while a worker works on the Task: that worker uses `ask`, and
you answer with `reply`.

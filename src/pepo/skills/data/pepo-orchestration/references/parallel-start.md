# Start independent workers in parallel

Each `worker-start` waits until its agent is ready (often about 10 seconds). Many agents run their
own tool calls one after another, so separate tool calls do not overlap. Start a group of up to
about 4 from one shell command instead, then start the rest as that group returns.

In a bot chat, give each `worker-start` its own Bash call in one message instead: a joined command
waits for your owner's approval.

Rules:

- Put each spec in its own file and pass `--spec-file`, so no argument needs quoting.
- Give each start its own receipt file and error file, and collect each exit status.
- Read every receipt, including after a failure: a receipt with `Next:`, `lastError` or recovery
  steps is handled exactly as for a single start. A missing or cut-off receipt is an unknown
  outcome: check `pepo orchestration worker-list` before anything else, and never start that spec
  again blindly.

```sh
d=$(mktemp -d)
pepo orchestration worker-start --spec-file w1.md --task-title "<a few words>" --worktree new-child --name w1 --agent <agent> >"$d/w1.out" 2>"$d/w1.err" & p1=$!
pepo orchestration worker-start --spec-file w2.md --task-title "<a few words>" --worktree new-child --name w2 --agent <agent> >"$d/w2.out" 2>"$d/w2.err" & p2=$!
s=0; wait "$p1" || s=$?; echo "w1 exit $s"
s=0; wait "$p2" || s=$?; echo "w2 exit $s"
for f in "$d"/*; do echo "== $f"; cat "$f"; done
```

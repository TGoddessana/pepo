# Recovery and cleanup

Act only on proof. `pepo orchestration worker-list --run <run_id>` gives each worker's
liveness and `next`; follow it.

Retry a failed or stopped attempt on the same Task; `--spec` would create a new one:

```text
pepo orchestration worker-start --task <task_id> --retry-of <dispatch_id>
```

Without `--worktree`, it starts where the retried attempt worked, with the same agent.
`--worktree <selector> --agent <agent>` chooses another place or agent.

`--retry-of` names the Task's newest attempt, once it is settled
(`pepo orchestration dispatch-show --task <task_id>` lists them). A `failed` or `blocked` Task is
refused without it. A Task that went back to `ready` would start without it too, but then its
failures are counted from zero again, so pass it for every retry. Retry only after the cause changes; the same
start against an unchanged failure (a missing CLI, no access) fails the same way, so report it
instead.

What an ending does to the Task:

| The worker                                         | Task                                      | Counts as a failure |
| -------------------------------------------------- | ----------------------------------------- | ------------------- |
| reported `--outcome failed`                        | `failed`                                  | no                  |
| exited without reporting, or could not start       | `ready`; the third in a chain: `failed`   | yes                 |
| was stopped or abandoned                           | `blocked`                                 | no                  |

`worker-stop` exits 1 with `stop_unknown` when it cannot prove the agent stopped; check
`worker-show` before acting again.

`pepo orchestration reset --tasks` (or `--messages`, `--all`) deletes coordination state; run it
only when the user gives that state up.

## A lost answer

When the daemon does not answer, the CLI prints a request id. The change may have happened: ask
first, then repeat the same command with that id, never with a new one.

```text
pepo orchestration request-show --request <request_id>
pepo orchestration worker-start --task <task_id> --agent <agent> --retry-request <request_id>
```

`completed` and `pending` mean it arrived: the repeat returns or joins that one change. When the
daemon restarted half way, the repeat may be refused, naming the Dispatch to look at instead.
`absent` does not prove that nothing happened: look at `worker-list` first.

## User-directed recovery after the breaker

After three failed starts or exits in one `--retry-of` chain, the Dispatch circuit-breaks and
the Task fails. A worker's own failed report does not advance that count. Report the failure
and stop automatic retries; never route around the breaker with a new Run or Task, or reset its
count.

Only when the user explicitly asks to retry or reassign this Task may its Run's current
coordinator reopen the **same Task**. Use `worker-list` above to find every attempt, then
inspect each:

```text
pepo orchestration worker-show --dispatch <dispatch_id>
pepo orchestration worker-read --dispatch <dispatch_id>
pepo orchestration dispatch-show --task <task_id>
```

Silence, a startup timeout, or `unverifiable` liveness alone never proves exit or authorizes
autonomous stop, abandon, retry, or release.

For explicit user cancellation of an unsettled attempt, including an unknown start, request
`pepo orchestration worker-stop --dispatch <dispatch_id>`. It also stops every helper that
worker started, except one the user kept open. Claim cancellation only on a confirmed stopped
result. On `stop_unknown`, inspect `worker-show` and the receipt, then report the unresolved
blocker; do not blindly repeat stop, retry, or start fresh.

For explicit intentional abandonment, use
`pepo orchestration worker-abandon --dispatch <dispatch_id>` to fence and settle the assignment
while its process may still run. This does not cancel physical work or prove exit; never
silently substitute it for cancellation.

An already-failed start can still own a live terminal. For one you are replacing, use
`pepo orchestration worker-release --dispatch <dispatch_id>`, never `pepo terminal close`; follow
the receipt's exact recovery action for `release_pending` or `release_unknown`.

Reopen and start the same Task in its own Run:

```text
pepo orchestration task-update --id <task_id> --status ready
pepo orchestration worker-start --task <task_id> --run <run_id> --worktree <selector> --agent <agent>
```

This fresh series starts at zero. The broken Dispatch and its failure count stay in history;
`--retry-of` that Dispatch is still refused after reopening.

To reuse a proven existing agent whose previous work is settled, replace the start command with:

```text
pepo orchestration worker-start --task <task_id> --run <run_id> --terminal <terminal_id>
```

After starting independent work, end your turn; pepo wakes you. Follow a receipt's `Next:`.

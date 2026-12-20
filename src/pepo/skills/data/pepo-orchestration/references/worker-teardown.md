# Worker teardown

A worker has three distinct endings: **settled** (attempt/Task outcome), **ended** (dormant
session), and **destroyed** (process proven gone). Keep Task outcome, Dispatch attempt, and
process liveness separate. Silence, a timeout, or `unverifiable` liveness supplies no proof of
exit; a settled Task can still have a live worker.

## Settled: attempt and Task outcome

- `worker_done` settles the Dispatch and its Task: `succeeded` completes both, `failed` fails
  both. A reported failure is a conclusion; never mark it completed.
- If a worker exits without reporting, pepo fails the Dispatch (the Task returns to `ready`, or
  becomes `failed` at the circuit breaker) and mails the coordinator.
- If only its turn ends without a report, the Dispatch stays open and the coordinator gets an
  `escalation`. A worker that waits for the answer to its own `ask` does not cause one.
- Three consecutive Dispatch failures in one `--retry-of` chain trip `circuit_broken` and fail
  the Task (a worker's own `--outcome failed` report does not advance that count); see
  `references/recovery-and-cleanup.md`.

## Ended: the session is dormant, not destroyed

- An accepted report arms the automatic close. The 2 minutes count only while the agent rests;
  when it works again they stop, and start anew when it next rests. `autoCloseAt` in
  `worker-list` and `worker-show` is when it closes. `--keep-open` (or `worker-keep-open`)
  prevents it. Closing and keep-open never change the Task's outcome.
- Records and worktrees stay after a close, and `worker-read` still reads its output.
- A plain `send --to dispatch:<id>` continues in the open agent, reopens the closed one with its
  earlier conversation, or starts a fresh agent told about the earlier work. It is refused when
  the worktree is gone. The receipt's `delivery` says what occurred: `follow_up`, `reopened` or
  `started_fresh`. Each is a new Task and a new Dispatch; the finished one does not change.

## Destroyed: the process is proven gone

- `worker-stop` settles an unsettled worker on a confirmed stop and blocks its Task. Otherwise it
  exits 1 with `stop_unknown`; read the receipt and `worker-show` before acting again. For a
  worker given its Task with `dispatch`, only the assignment ends: `processAction=none`.
- `worker-release` closes a settled worker now. It answers `retained` for a borrowed terminal or
  one the user kept open, and `already_released` when nothing is left to close.
  `release_pending` exits 0 and pepo retries. `release_unknown` exits 1: inspect `worker-show`
  and run it again without `--retry-request` (reusing the id replays the receipt), never with a
  broad `pepo terminal close`.
- `worker-abandon` fences and settles the assignment while the process may still run; it performs
  no process or filesystem action.

`pepo orchestration worker-list --run <run_id>` reports each worker's liveness (`live`, `exited`,
`unverifiable`) and conditional `next`; follow it.

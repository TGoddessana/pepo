# Coordinator loop

## Task DAGs

A Task needs a Run, so create one first. Workers editing the same files at once
need separate workspaces.

```text
pepo orchestration run-create --objective "<goal>"
pepo orchestration task-create --spec "<first work>" --task-title "<a few words>"
pepo orchestration task-create --spec "<dependent work>" --deps '["<task_id>"]'
pepo orchestration task-list --ready --brief
pepo orchestration worker-start --task <task_id> --agent <agent>
```

On every wake, start the Tasks `task-list --ready` shows. A Task whose `--deps` all
succeeded becomes ready by itself.

`pepo orchestration run-show --id <run_id>` shows the Run's Tasks in order, its workers
and its gates. To cancel a Task, stop or abandon its worker, then run
`pepo orchestration task-update --id <task_id> --status failed --result cancelled`.

## Several Runs

A later `run-create` keeps your earlier Runs: their mail still wakes you, but
commands without `--run` use the newest Run, so pass `--run <id>` for an earlier
one. `pepo orchestration run-list` lists Runs, and `pepo orchestration run-current` shows
yours.

Only a Run's coordinator changes it: `task-create`, `task-update --status`, gates and
`dispatch` are refused for everyone else. To take over a Run another chat or terminal
coordinated, run `pepo orchestration run-use --id <run_id>`: its mail and its workers' reports
come to you from then on. `run-use` keeps only the Run it names. A worker cannot take its own
Run.

## An agent that is already open

To give a Task to a terminal agent pepo did not start as a worker:

```text
pepo orchestration worker-start --task <task_id> --terminal <terminal_id>
```

It starts in that terminal's own workspace: omit `--worktree`, `--agent`, `--model` and
`--effort`. pepo never closes a terminal you lent this way.

`pepo orchestration dispatch --task <task_id> --to terminal:<terminal_id> --inject` only
records the Task and types its brief in. That worker is unsupervised: pepo does not stop or
close it, so prefer `worker-start --terminal`.

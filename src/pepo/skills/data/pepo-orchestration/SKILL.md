---
name: pepo-orchestration
description: >-
  Run work in separate pepo worker agents and get their results back. Use when
  the user invokes /pepo-orchestration, asks for pepo workers or supervision
  (monitor, task DAGs, ask/reply, decision gates), or asks to split, parallelize or fan out code changes
  across agents, worktrees or branches; use pepo workers for those. Also use
  when the work needs a different agent (such as Codex from Claude) or its own
  pepo worktree: "Have Codex (or Claude) review this and report back" means a
  pepo worker of that agent. Also use when you are a dispatched worker (a
  prompt with Task and Dispatch IDs: ask, worker_done). Unless the user asks
  for pepo workers or a named agent, searches, reads and research in your
  workspace stay with your own subagents, even in parallel. Use `pepo-cli` to
  hand work off with nothing expected back ("hand off", "handover", "give this
  to another agent", "another worktree"), and for terminal control and
  worktree management.
---

# pepo Orchestration

This discovery stub loads the version-matched guide from the pepo executable used for this session.

Never substitute a non-pepo subagent tool when the user asked for pepo orchestration.

## Resolve the CLI for this session

Use `pepo`. In a terminal or chat pepo started, `PEPO_SOCKET` and `PEPO_CALLER` are set, so every
command reaches the right pepo daemon and acts as you. If `pepo` cannot run, report its exact
error and stop. Do not fall through to another executable.

## Load the version-matched guide before running pepo commands

```text
pepo skills get pepo-orchestration
```

That prints the compact, version-matched guide for the exact binary that will handle your
next commands. It covers the normal local coordinator loop and dispatched-worker
obligations. For a conditional action gate such as a failed worker, uncertain release
recovery, or expanded DAG work, load only the reference that gate names with
`pepo skills get pepo-orchestration --reference references/<file>.md`
(`--references` lists the names).

Use `pepo orchestration <command> --help` for commands or flags the guide does not cover. If a
command says the daemon is not running, tell the user. Before retrying a command that changes
something, check whether it already took effect, and reuse any request ID the error names. If `skills get` is unknown, explain that
updating pepo restores the guide; use `--help` for read-only discovery and do not guess
unsupported commands.

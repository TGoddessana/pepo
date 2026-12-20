---
name: pepo-cli
description: >-
  Operate pepo-managed projects, worktrees, terminals and agents through the `pepo` CLI. Use
  when the user says "$pepo-cli", "pepo worktree", "child worktree", "spawn codex/claude in a
  worktree", "read/send pepo terminal", "handoff" / "handover" / "give this to another agent",
  or "ask/tell/message another agent". Prefer it over raw git worktree or ad hoc PTYs when pepo
  state is involved.
---

# pepo CLI

This discovery stub loads the version-matched guide from the pepo executable used for this session.

## Resolve the CLI for this session

Use `pepo`. In a terminal pepo started, `PEPO_SOCKET` and `PEPO_CALLER` are set, so every command
reaches the right pepo daemon and acts as you. If `pepo` cannot run, report its exact error and
stop. Do not fall through to another executable.

## Load the version-matched guide before running pepo commands

```text
pepo skills get pepo-cli
```

Run `skills get` as shown, without `--json`: `--json` packs the guide into one escaped line.
Prefer `--json` for other commands. Use `pepo <command> --help` for commands or flags the guide
does not cover. If a command says the daemon is not running, start it with `pepo daemon start`
only when the user asks; otherwise tell the user. If `skills get` is unknown, explain that
updating pepo restores the guide; use `--help` for read-only discovery and do not guess
unsupported commands.

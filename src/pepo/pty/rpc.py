"""terminal.* handlers and service('pty') (lane C).

Decisions:
- Terminal queries (DA1/DA2, CPR/DSR, XTVERSION, DECRQM, OSC 10/11, `CSI ? u`) are answered by
  the daemon from its own vt state (pepo.pty.vt) and stripped from the bytes sent to clients, so
  no client answers and the app gets exactly one reply.
- PTYs live in the pty host (pepo.pty.host) and outlive the daemon: setup() adopts the terminals
  the host kept and marks the other rows left `running` exited (PtyManager.reattach).
- Readonly attach clients get output only: their input is dropped and their size never drives
  the PTY size (size rule: most recent non-readonly attach/resize wins).
- terminal.close sends SIGHUP to the process group, SIGKILL after 2 s. The row stays (exited).
"""

from __future__ import annotations

import os
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method
from pepo.settings import read_settings

from .service import PtyManager


async def setup(daemon: DaemonContext) -> None:
    mgr = PtyManager(daemon)
    await mgr.reattach()
    daemon.register_service("pty", mgr)


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("pty"):
        await daemon.service("pty").shutdown()


def _mgr(cc: CallContext) -> PtyManager:
    try:
        return cc.daemon.service("pty")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "pty service not running") from None


def worktree_path(daemon: DaemonContext, worktree_id: str) -> str:
    if not daemon.has_service("workspace"):
        raise RpcError(ErrorCode.UNAVAILABLE, "workspace service not running")
    try:
        wt: Any = daemon.service("workspace").get_worktree(worktree_id)
    except (KeyError, LookupError):
        wt = None
    except RpcError:
        raise
    if wt is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"worktree not found: {worktree_id}")
    return str(wt.path)


def default_shell_argv(daemon: DaemonContext) -> list[str]:
    """The shell of a new terminal: Settings > Terminal > Terminal shell (and its arguments), else
    $SHELL as a login shell. orca: "Starts the shell as a login shell with -l"
    (tmp/orca/src/renderer/src/components/settings/terminal/TerminalPane.tsx:205-215)."""
    s = read_settings(daemon.paths)
    shell = (s.terminal_default_shell or "").strip() or os.environ.get("SHELL", "/bin/sh")
    args = s.terminal_default_shell_args
    return [shell, *(["-l"] if args is None else args)]


@rpc_method("terminal.create")
async def terminal_create(cc: CallContext, p: rpc.TerminalCreateParams) -> Any:
    cwd = p.cwd
    if cwd is None and p.worktree_id:
        cwd = worktree_path(cc.daemon, p.worktree_id)
    cwd = cwd or os.path.expanduser("~")
    argv = p.argv or default_shell_argv(cc.daemon)
    title = p.title or os.path.basename(argv[0])
    return await _mgr(cc).create(
        argv=argv,
        cwd=cwd,
        env=p.env,
        cols=p.cols,
        rows=p.rows,
        title=title,
        worktree_id=p.worktree_id,
        kind="shell",
    )


@rpc_method("terminal.list")
async def terminal_list(cc: CallContext, p: rpc.TerminalListParams) -> Any:
    return rpc.TerminalList(terminals=_mgr(cc).list(p.worktree_id, p.include_exited))


@rpc_method("terminal.send")
async def terminal_send(cc: CallContext, p: rpc.TerminalSendParams) -> Any:
    await _mgr(cc).send(p.terminal_id, p.text.encode())
    return rpc.Ok()


@rpc_method("terminal.resize")
async def terminal_resize(cc: CallContext, p: rpc.TerminalResizeParams) -> Any:
    _mgr(cc).resize(p.terminal_id, p.cols, p.rows)
    return rpc.Ok()


@rpc_method("terminal.close")
async def terminal_close(cc: CallContext, p: rpc.TerminalRef) -> Any:
    await _mgr(cc).close(p.terminal_id)
    return rpc.Ok()


@rpc_method("terminal.snapshot")
async def terminal_snapshot(cc: CallContext, p: rpc.TerminalRef) -> Any:
    return _mgr(cc).snapshot(p.terminal_id)


@rpc_method("terminal.attach")
async def terminal_attach(cc: CallContext, p: rpc.TerminalAttachParams) -> Any:
    return _mgr(cc).attach(
        p.terminal_id, cols=p.cols, rows=p.rows, redraw=p.redraw, readonly=p.readonly
    )

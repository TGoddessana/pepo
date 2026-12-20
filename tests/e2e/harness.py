"""End-to-end harness: a real `pepo daemon` subprocess on temp dirs, driven by the `pepo` CLI.

Nothing here touches the user's environment: PEPO_*, HOME and git config all point into a temp
root, TMUX/TMUX_PANE and caller identities are stripped, PEPO_NO_NOTIFY=1. Every process the
harness starts (the daemon, the pty host it started, PTY children) is stopped in
`PepoE2E.close()`. The pty host's socket and pidfile sit in the harness's own temp socket dir, so
only a host this world started is ever signalled.

Used by tests/e2e/test_*.py (pytest) and tests/e2e/capture_screens.py (run by hand).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pepo.client import SyncClient

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_DIR = Path(sys.executable).parent  # the venv's bin: `pepo` and the python running us
PEPO = str(BIN_DIR / "pepo")

_STRIP = (
    "TMUX",
    "TMUX_PANE",
    "PEPO_CALLER",
    "PEPO_CALLER_TOKEN",
    "PEPO_TERMINAL_ID",
    "PEPO_WORKTREE_ID",
    "PEPO_AGENT_SESSION_ID",
    "PEPO_CHAT_FAKE",
    "FAKE_AGENT_SCENARIO",
    "PEPO_PTY_HOST",  # unit tests default to in-process PTYs; a real daemon uses the pty host
)


def wait_for(pred: Callable[[], Any], timeout: float = 15.0, step: float = 0.05, what: str = ""):
    end = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < end:
        last = pred()
        if last:
            return last
        time.sleep(step)
    raise AssertionError(f"timed out after {timeout}s waiting for {what or pred} (last={last!r})")


class CliError(AssertionError):
    pass


class PepoE2E:
    """One temp pepo world: dirs, env, a daemon subprocess, CLI and client helpers."""

    def __init__(self, root: Path, **extra_env: str) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.sock_dir = Path(tempfile.mkdtemp(prefix="pepo-e2e-"))
        self.socket = self.sock_dir / "pepo.sock"
        home = root / "home"
        home.mkdir(exist_ok=True)
        gitcfg = root / "gitconfig"
        gitcfg.write_text("")
        env = {k: v for k, v in os.environ.items() if k not in _STRIP}
        env.update(
            {
                "HOME": str(home),
                "PEPO_HOME": str(root / "pepo-home"),
                "PEPO_WORKSPACES": str(root / "workspaces"),
                "PEPO_SKILLS_HOME": str(root / "skills"),
                "PEPO_AGENT_HOME": str(root / "agent-home"),
                "PEPO_SOCKET": str(self.socket),
                "PEPO_NO_NOTIFY": "1",
                "PEPO_NO_AUTO_RENAME": "1",  # never the real generation agent (autorename.py)
                "PEPO_TRASH": str(root / "trash"),
                "PEPO_AGENT_BLOCKED_AFTER_S": "-1",
                "FAKE_AGENT_STEP_MS": "20",
                "GIT_CONFIG_GLOBAL": str(gitcfg),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid",
                "PATH": str(BIN_DIR) + os.pathsep + env.get("PATH", ""),
            }
        )
        env.update(extra_env)
        self.env = env
        self.home = Path(env["PEPO_HOME"])
        # v2.9: a fresh home shows onboarding. These worlds are someone who finished it long ago,
        # with the checklist row hidden, so the screens under test are the work screens.
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "settings.json").write_text(
            json.dumps(
                {
                    "onboarding": {
                        "closed_at": 1,
                        "outcome": "completed",
                        "last_completed_step": 4,
                        "checklist": {"sidebar_hidden": True},
                    }
                }
            )
        )
        self.daemon_pids: list[int] = []
        self.log: list[str] = []  # every CLI call and its output, for failure reports

    def write_settings(self, **keys: Any) -> None:
        """Put keys into settings.json, keeping the rest (the onboarding record above)."""
        path = self.home / "settings.json"
        current = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps({**current, **keys}))

    # ------------------------------------------------------------------ daemon

    def start_daemon(self) -> int:
        r = self.cli("daemon", "start", timeout=30)
        pid = int(r.stdout.strip().rsplit(" ", 1)[-1].rstrip(")"))
        self.daemon_pids.append(pid)
        return pid

    def stop_daemon(self, keep_terminals: bool = False) -> None:
        """`pepo daemon stop` (terminals keep running in the pty host) when keep_terminals, else
        `pepo daemon stop --all` (terminals and the host end too)."""
        args = ("daemon", "stop") if keep_terminals else ("daemon", "stop", "--all")
        with contextlib.suppress(Exception):
            self.cli(*args, check=False, timeout=30)
        for pid in self.daemon_pids:
            _kill_if_alive(pid)
        self.daemon_pids.clear()

    @property
    def host_pidfile(self) -> Path:
        return self.sock_dir / "pepo-ptyhost.pid"

    def host_pid(self) -> int | None:
        """The pty host of this world (its pidfile is in our own temp socket dir)."""
        try:
            raw = self.host_pidfile.read_text().strip()
        except OSError:
            return None
        if not raw.isdigit():
            return None
        pid = int(raw)
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return None
        return pid

    def close(self) -> None:
        """Stop the daemon and anything it left running. Safe to call twice."""
        self.stop_daemon()
        for pid in self._terminal_pids():
            _kill_if_alive(pid, marker=str(self.root))
        host = self.host_pid()
        if host is not None:
            _kill_if_alive(host, marker=str(self.sock_dir))
        shutil.rmtree(self.sock_dir, ignore_errors=True)

    def _terminal_pids(self) -> list[int]:
        try:
            return [r["pid"] for r in self.rows("SELECT pid FROM terminals") if r["pid"]]
        except sqlite3.Error:
            return []

    # ------------------------------------------------------------------ CLI / client

    def cli(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        check: bool = True,
        timeout: float = 30,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        full = dict(self.env)
        full.update(env or {})
        r = subprocess.run(
            [PEPO, *args],
            env=full,
            cwd=str(cwd or self.root),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        self.log.append(f"$ pepo {' '.join(args)} -> {r.returncode}\n{r.stdout}{r.stderr}")
        if check and r.returncode != 0:
            raise CliError(
                f"pepo {' '.join(args)} exited {r.returncode}\n"
                f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
            )
        return r

    def cli_json(self, *args: str, **kw: Any) -> Any:
        return json.loads(self.cli(*args, **kw).stdout)

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        with SyncClient(socket_path=self.socket, client="test", timeout=15) as c:
            return c.call(method, params or {})

    # ------------------------------------------------------------------ store (read only)

    def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        db = self.home / "pepo.db"
        if not db.exists():
            return []
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    # ------------------------------------------------------------------ fixtures of the world

    def git(self, cwd: Path, *args: str) -> str:
        r = subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True
        )
        return r.stdout.strip()

    def make_repo(self, name: str = "repo") -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        self.git(path, "init", "-q", "-b", "main")
        (path / "README.md").write_text("hello\n")
        self.git(path, "add", "-A")
        self.git(path, "commit", "-q", "-m", "init")
        return path

    def screen(self, terminal_id: str) -> str:
        return "\n".join(self.call("terminal.snapshot", {"terminal_id": terminal_id})["lines"])

    def chat_texts(self, chat_id: str) -> list[tuple[str, str]]:
        """(kind, text) of every chat event with text, oldest first."""
        events = self.call("chat.history", {"chat_id": chat_id})["events"]
        out = []
        for e in events:
            d = e.get("data") or {}
            text = d.get("text") or d.get("content") or ""
            out.append((e["kind"], text if isinstance(text, str) else json.dumps(text)))
        return out

    def chat_dump(self, chat_id: str) -> str:
        events = self.call("chat.history", {"chat_id": chat_id})["events"]
        return "\n".join(f"{e['seq']:>3} {e['kind']}: {json.dumps(e.get('data'))}" for e in events)


def _kill_if_alive(pid: int, marker: str | None = None) -> None:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return
    if marker is not None:
        # a terminal pid: only kill it while it is still one of ours (pids get reused)
        r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
        cmd = r.stdout
        if "fake-agent" not in cmd and marker not in cmd:
            return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + 3
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)

"""Claude Code Agent Teams in pepo terminal tabs (catalog agent `claude-agent-teams`, contracts
v2.14, docs/10-p5.html section 3).

Claude Code can run a team: a lead and teammates, each its own `claude` process. When it sees it
runs inside tmux it asks tmux for a pane per teammate (`split-window`), types the teammate's start
command into it (`send-keys`), and closes it when the teammate is done (`kill-pane`). orca gives
Claude a `tmux` on its PATH that is not tmux at all: a small script that hands every tmux command
to orca, which answers it with its own panes
(tmp/orca/src/main/runtime/terminal/agent-teams/claude-agent-teams-service.ts,
claude-agent-teams-tmux-dispatcher.ts, launch/claude-agent-teams-shim-env.ts).

pepo does the same with its terminal tabs. No tmux server is involved and pepo's own rule holds:
it never splits a tmux window (ROADMAP "tmux"). What is ported:

- the launch environment (createLaunchEnv, claude-agent-teams-service.ts:35-93): Agent Teams on,
  a made-up TMUX and TMUX_PANE=%1, the stand-in's folder first on PATH, TERM_PROGRAM left out;
- the stand-in (unixShimScript, claude-agent-teams-shim-env.ts:142-156): it refuses to run unless
  it was given an absolute program, so a `tmux` planted in a repository can never get the token;
- the command table (ClaudeAgentTeamsTmuxDispatcher.dispatch, :19-80) and the argument reading
  (tmp/orca/src/shared/agent-launch/startup/claude-agent-teams-tmux-compat.ts).

A pane is a pepo terminal: `split-window` opens a new tab in the lead's worktree, `send-keys`
types into it, `capture-pane` reads its screen, `kill-pane` closes it. Differences from orca:

- a teammate's tab is an agent row under the lead (parent_session_id), so the worker list and the
  sidebar show it. Its `claude` is started through a second stand-in named `claude`, only inside a
  teammate's tab, which adds pepo's status hooks for that start. A teammate whose Claude is started
  another way still runs; its row then shows no state.
- there is no layout to keep: `select-layout`, `resize-pane`, `select-pane` and `last-pane` answer
  as tmux would and change nothing. pepo's tabs are chosen by the person.
- teams are remembered in $PEPO_HOME/run/agent-teams.json, because terminals outlive the daemon.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shlex
import stat
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pepo.contracts import paths as P
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import AgentListStatus

if TYPE_CHECKING:
    from pepo.contracts.runtime import DaemonContext

log = logging.getLogger("pepo.agents")

# claude-agent-teams-tmux-compat.ts:6: "no tmux server listens there"
TMUX_DIR = "/tmp/pepo-claude-agent-teams/"
LEADER_PANE = "%1"
SESSION_NAME = "pepo"
ENV_TEAM_ID = "PEPO_AGENT_TEAMS_TEAM_ID"
ENV_TOKEN = "PEPO_AGENT_TEAMS_TOKEN"
ENV_LEADER_PANE = "PEPO_AGENT_TEAMS_LEADER_PANE"
ENV_SHIM_DIR = "PEPO_AGENT_TEAMS_SHIM_DIR"
ENV_PYTHON = "PEPO_AGENT_TEAMS_PYTHON"
ENV_CLAUDE = "PEPO_AGENT_TEAMS_CLAUDE"
ENV_SETTINGS = "PEPO_AGENT_TEAMS_SETTINGS"
ENV_REMOVE_FOR_PANES = ("TERM_PROGRAM",)  # pane-layout.ts:81 envToDelete
CAPTURE_LINES = 1000  # dispatcher capturePane: readTerminal(handle, {limit: 1000})

TMUX_SHIM = """#!/bin/sh
# pepo: Claude Code Agent Teams asks "tmux" for panes; pepo answers with terminal tabs.
# Managed by pepo. Do not edit; changes may be overwritten.
set -eu
pepo_py=${PEPO_AGENT_TEAMS_PYTHON:-}
case $pepo_py in
  /*) ;;
  *)
    echo "pepo agent-teams tmux shim: PEPO_AGENT_TEAMS_PYTHON must be an absolute path" >&2
    exit 127
    ;;
esac
exec "$pepo_py" -m pepo.cli.teams_tmux "$@"
"""

CLAUDE_SHIM = """#!/bin/sh
# pepo: a teammate's Claude Code reports its status the way the lead's does.
# Managed by pepo. Do not edit; changes may be overwritten.
pepo_claude=${PEPO_AGENT_TEAMS_CLAUDE:-}
case $pepo_claude in
  /*) ;;
  *)
    echo "pepo agent-teams claude shim: PEPO_AGENT_TEAMS_CLAUDE must be an absolute path" >&2
    exit 127
    ;;
esac
# Only in a teammate's tab: a `claude` the lead runs as a tool must not report as the lead.
if [ -n "${TMUX_PANE:-}" ] && [ "${TMUX_PANE:-}" != "${PEPO_AGENT_TEAMS_LEADER_PANE:-%1}" ] \\
  && [ -n "${PEPO_AGENT_TEAMS_SETTINGS:-}" ] && [ -r "${PEPO_AGENT_TEAMS_SETTINGS:-}" ]; then
  exec "$pepo_claude" --settings "$PEPO_AGENT_TEAMS_SETTINGS" "$@"
fi
exec "$pepo_claude" "$@"
"""


# ---------------------------------------------------------------------------- tmux arguments


class TmuxError(Exception):
    pass


def split_tmux_command(argv: list[str]) -> tuple[str, list[str]]:
    """(command, its arguments), past tmux's own global flags.
    orca: splitTmuxCommand (claude-agent-teams-tmux-compat.ts:21-41)."""
    value_flags = {"-L", "-S", "-f"}
    bool_flags = {"-V", "-v"}
    i = 0
    while i < len(argv):
        arg = argv[i] or ""
        if arg == "--":
            break
        if not arg.startswith("-") or arg == "-":
            return arg.lower(), argv[i + 1 :]
        if arg in bool_flags:
            return arg, []
        if arg in value_flags:
            i += 1
        i += 1
    raise TmuxError("tmux shim requires a command")


@dataclass
class TmuxArgs:
    flags: set[str] = field(default_factory=set)
    values: dict[str, list[str]] = field(default_factory=dict)
    positional: list[str] = field(default_factory=list)

    def value(self, flag: str) -> str | None:
        got = self.values.get(flag)
        return got[-1] if got else None


def parse_tmux_args(args: list[str], value_flags: list[str], bool_flags: list[str]) -> TmuxArgs:
    """orca: parseTmuxArgs (claude-agent-teams-tmux-compat.ts:42-92). Clustered short flags
    (`-dP`), a value glued to its flag (`-t%2`), and everything after `--` positional."""
    out = TmuxArgs()
    values, bools = set(value_flags), set(bool_flags)
    past = False
    i = 0
    while i < len(args):
        arg = args[i] or ""
        i += 1
        if past:
            out.positional.append(arg)
            continue
        if arg == "--":
            past = True
            continue
        if not arg.startswith("-") or arg == "-" or arg.startswith("--"):
            out.positional.append(arg)
            continue
        cluster = arg[1:]
        cursor, recognized = 0, False
        while cursor < len(cluster):
            flag = f"-{cluster[cursor]}"
            if flag in bools:
                out.flags.add(flag)
                cursor += 1
                recognized = True
                continue
            if flag in values:
                rest = cluster[cursor + 1 :]
                if not rest:
                    rest = args[i] if i < len(args) else ""
                    i += 1
                out.values.setdefault(flag, []).append(rest)
                recognized = True
                cursor = len(cluster)
                continue
            recognized = False
            break
        if not recognized:
            out.positional.append(arg)
    return out


_FORMAT_VAR = re.compile(r"#\{[^}]+\}")


def render_format(fmt: str | None, context: dict[str, str], fallback: str) -> str:
    """orca: renderTmuxFormat (:96-110): known #{names} filled in, unknown ones dropped."""
    if not fmt:
        return fallback
    out = fmt
    for key, value in context.items():
        out = out.replace(f"#{{{key}}}", value)
    return _FORMAT_VAR.sub("", out).strip() or fallback


_SPECIAL_KEYS = {
    "enter": "\r",
    "c-m": "\r",
    "kpenter": "\r",
    "tab": "\t",
    "c-i": "\t",
    "space": " ",
    "bspace": "\x7f",
    "backspace": "\x7f",
    "escape": "\x1b",
    "esc": "\x1b",
    "c-[": "\x1b",
    "c-c": "\x03",
    "c-d": "\x04",
    "c-z": "\x1a",
    "c-l": "\x0c",
}


def send_keys_text(tokens: list[str], literal: bool) -> str:
    """orca: tmuxSendKeysText (:111-151)."""
    if literal:
        return "".join(tokens)
    return "".join(_SPECIAL_KEYS.get(t.lower(), t) for t in tokens)


# ---------------------------------------------------------------------------- teams


@dataclass
class TeamPane:
    pane: str  # "%2"
    terminal_id: str
    index: int
    agent_session_id: str | None = None
    split_from: str | None = None


@dataclass
class Team:
    id: str
    token: str
    worktree_id: str
    cwd: str
    leader_terminal_id: str
    leader_session_id: str
    env: dict[str, str]  # what every pane of the team starts with
    panes: dict[str, TeamPane] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    next_pane: int = 2
    created_at: int = 0

    @property
    def tmux_value(self) -> str:
        return f"{TMUX_DIR}{self.id},0,1"


@dataclass(frozen=True)
class TmuxResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0


def format_context(team: Team, pane: TeamPane) -> dict[str, str]:
    """orca: formatContext (claude-agent-teams-pane-layout.ts:45-65)."""
    return {
        "session_name": SESSION_NAME,
        "session_id": "$0",
        "window_id": "@0",
        "window_index": "0",
        "window_name": "agent-teams",
        "window_active": "1",
        "window_flags": "*",
        "pane_id": pane.pane,
        "pane_index": str(pane.index),
        "pane_active": "1" if pane.pane == LEADER_PANE else "0",
        "pane_title": "",
        "pane_width": "",
        "pane_height": "",
        "pane_left": "",
        "pane_top": "",
        "window_width": "",
        "window_height": "",
    }


def _write_if_changed(path: Path, content: str) -> None:
    """orca: writeIfChanged (claude-agent-teams-shim-env.ts:173-195)."""
    with contextlib.suppress(OSError):
        if path.read_text() == content:
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{now_ms()}.tmp")
    try:
        tmp.write_text(content)
        tmp.chmod(0o755)
        tmp.replace(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


class AgentTeams:
    """service('agent-teams')."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.teams: dict[str, Team] = {}
        self._load()

    # ------------------------------------------------------------------ files

    @property
    def shim_dir(self) -> Path:
        return self.daemon.paths.home / "agent-teams" / "bin"

    @property
    def settings_file(self) -> Path:
        return self.daemon.paths.home / "agent-teams" / "teammate-settings.json"

    @property
    def state_file(self) -> Path:
        return self.daemon.paths.home / "run" / "agent-teams.json"

    def ensure_shims(self) -> Path:
        _write_if_changed(self.shim_dir / "tmux", TMUX_SHIM)
        _write_if_changed(self.shim_dir / "claude", CLAUDE_SHIM)
        return self.shim_dir

    def _save(self) -> None:
        data = {"teams": [asdict(t) for t in self.teams.values()]}
        path = self.state_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            tmp.replace(path)
        except OSError:
            log.exception("could not remember the agent teams")

    def _load(self) -> None:
        try:
            raw = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        running = {
            r[0]
            for r in self.daemon.store.conn.execute(
                "SELECT id FROM terminals WHERE status='running'"
            )
        }
        for item in raw.get("teams") or []:
            try:
                panes = {k: TeamPane(**v) for k, v in (item.pop("panes") or {}).items()}
                team = Team(**item, panes=panes)
            except TypeError:
                continue
            if team.leader_terminal_id not in running:
                continue  # its lead is gone: the team is over
            for pane in [p for p in team.panes.values() if p.terminal_id not in running]:
                self._forget_pane(team, pane)
            self.teams[team.id] = team

    # ------------------------------------------------------------------ launch

    def prepare(
        self,
        *,
        terminal_id: str,
        agent_session_id: str,
        worktree_id: str,
        cwd: str,
        claude: str,
        base_env: dict[str, str],
        hook_settings: dict[str, Any] | None,
    ) -> dict[str, str]:
        """The variables the lead starts with. orca: createLaunchEnv
        (claude-agent-teams-service.ts:35-93). `claude` is the absolute program the lead runs:
        teammates run the same one."""
        shim_dir = self.ensure_shims()
        if hook_settings is not None:
            _write_if_changed(self.settings_file, json.dumps(hook_settings))
        team_id = f"team-{uuid.uuid4()}"
        path = os.pathsep.join(
            p for p in (str(shim_dir), base_env.get("PATH") or os.environ.get("PATH", "")) if p
        )
        team = Team(
            id=team_id,
            token=secrets.token_urlsafe(32),
            worktree_id=worktree_id,
            cwd=cwd,
            leader_terminal_id=terminal_id,
            leader_session_id=agent_session_id,
            env={},
            created_at=now_ms(),
        )
        team.env = {
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1",
            "PATH": path,
            "TMUX": team.tmux_value,
            "TERM": "screen-256color",
            "COLORTERM": base_env.get("COLORTERM") or os.environ.get("COLORTERM") or "truecolor",
            ENV_TEAM_ID: team_id,
            ENV_TOKEN: team.token,
            ENV_LEADER_PANE: LEADER_PANE,
            ENV_SHIM_DIR: str(shim_dir),
            ENV_PYTHON: sys.executable,
            ENV_CLAUDE: claude,
            ENV_SETTINGS: str(self.settings_file) if hook_settings is not None else "",
        }
        leader = TeamPane(LEADER_PANE, terminal_id, 0, agent_session_id)
        team.panes[LEADER_PANE] = leader
        team.order.append(LEADER_PANE)
        self.teams[team_id] = team
        self._save()
        return {**team.env, "TMUX_PANE": LEADER_PANE}

    def discard(self, env: dict[str, str]) -> None:
        """A start that failed after prepare(): the team never ran."""
        if self.teams.pop(env.get(ENV_TEAM_ID, ""), None) is not None:
            self._save()

    def terminal_exited(self, terminal_id: str, _exit_code: int | None = None) -> None:
        """The lead's end ends the team (removeTeamForLeaderHandle, :104-110); a teammate's end
        frees its pane."""
        changed = False
        for team in list(self.teams.values()):
            if team.leader_terminal_id == terminal_id:
                del self.teams[team.id]
                changed = True
                continue
            for pane in [p for p in team.panes.values() if p.terminal_id == terminal_id]:
                self._forget_pane(team, pane)
                changed = True
        if changed:
            self._save()

    def holds(self, terminal_id: str) -> bool:
        return any(
            p.terminal_id == terminal_id for t in self.teams.values() for p in t.panes.values()
        )

    def list(self) -> list[Team]:
        return list(self.teams.values())

    # ------------------------------------------------------------------ the tmux stand-in

    async def tmux(self, *, team_id: str, token: str, env_pane: str, argv: list[str]) -> TmuxResult:
        """orca: handleTmuxCompat (claude-agent-teams-service.ts:124-139)."""
        try:
            team = self.teams.get(team_id)
            if team is None or not secrets.compare_digest(team.token, token or ""):
                raise TmuxError("stale or unauthorized agent team")
            if env_pane not in team.panes:
                raise TmuxError(f"unknown pane: {env_pane}")
            command, args = split_tmux_command(list(argv))
            out = await self._dispatch(team, command, args, env_pane)
            return TmuxResult(True, out)
        except TmuxError as e:
            return TmuxResult(False, "", f"tmux: {e}\n", 1)
        except RpcError as e:
            return TmuxResult(False, "", f"tmux: {e.message}\n", 1)

    async def _dispatch(self, team: Team, command: str, args: list[str], env_pane: str) -> str:
        """orca: ClaudeAgentTeamsTmuxDispatcher.dispatch (:19-80)."""
        if command in ("-V", "-v"):
            return "tmux 3.4\n"
        if command in ("show-options", "show-option", "show"):
            return self._show_options(args)
        if command in ("display-message", "display", "displayp"):
            return self._display_message(team, args, env_pane)
        if command in ("split-window", "splitw"):
            return await self._split_window(team, args, env_pane)
        if command in ("respawn-pane", "respawnp"):
            return await self._respawn_pane(team, args, env_pane)
        if command in ("list-panes", "lsp"):
            return self._list_panes(team, args, env_pane)
        if command in ("send-keys", "send"):
            return await self._send_keys(team, args, env_pane)
        if command in ("capture-pane", "capturep"):
            return self._capture_pane(team, args, env_pane)
        if command in ("kill-pane", "killp"):
            return await self._kill_pane(team, args, env_pane)
        if command in ("select-pane", "selectp"):
            parsed = parse_tmux_args(args, ["-P", "-T", "-t"], [])
            if not (parsed.value("-P") or parsed.value("-T")):
                self._pane(team, parsed.value("-t") or env_pane)  # an unknown pane still fails
            return ""
        if command == "select-layout":
            parsed = parse_tmux_args(args, ["-t"], [])
            self._pane_or_window(team, parsed.value("-t") or env_pane)
            return ""
        if command in (
            "resize-pane",
            "resizep",
            "last-pane",
            "set-option",
            "set",
            "set-window-option",
            "setw",
            "set-hook",
            "refresh-client",
            "attach-session",
            "detach-client",
            "source-file",
            "wait-for",
            "has-session",
            "has",
        ):
            return ""
        raise TmuxError(f"unsupported command: {command}")

    def _pane(self, team: Team, target: str) -> TeamPane:
        pane = team.panes.get(target)
        if pane is None:
            raise TmuxError(f"unknown pane: {target}")
        return pane

    def _pane_or_window(self, team: Team, target: str) -> TeamPane | None:
        """None for the window (resolvePaneOrWindow, :287-292)."""
        if ":" in target or target == SESSION_NAME or target.startswith("@"):
            return None
        return self._pane(team, target)

    def _show_options(self, args: list[str]) -> str:
        parsed = parse_tmux_args(args, ["-t"], ["-g", "-q", "-s", "-v", "-w"])
        name = parsed.positional[-1] if parsed.positional else ""
        if name != "extended-keys":
            raise TmuxError(f"unsupported option: {name}")
        return "on\n" if "-v" in parsed.flags else "extended-keys on\n"

    def _display_message(self, team: Team, args: list[str], env_pane: str) -> str:
        parsed = parse_tmux_args(args, ["-F", "-t"], ["-p"])
        pane = self._pane_or_window(team, parsed.value("-t") or env_pane)
        if pane is None:
            pane = self._pane(team, env_pane)
        fmt = " ".join(parsed.positional) if parsed.positional else parsed.value("-F")
        return render_format(fmt, format_context(team, pane), "") + "\n"

    def _list_panes(self, team: Team, args: list[str], env_pane: str) -> str:
        parsed = parse_tmux_args(args, ["-F", "-t"], [])
        self._pane_or_window(team, parsed.value("-t") or env_pane)
        lines = [
            render_format(parsed.value("-F"), format_context(team, team.panes[p]), p)
            for p in team.order
        ]
        return "\n".join(lines) + "\n"

    def _pty(self) -> Any:
        if not self.daemon.has_service("pty"):
            raise RpcError(ErrorCode.UNAVAILABLE, "pty service not running")
        return self.daemon.service("pty")

    async def _open_pane(
        self, team: Team, pane_id: str, command: str | None, split_from: str | None
    ) -> TeamPane:
        """A teammate's tab: a terminal in the lead's worktree with the team's environment
        (paneEnv, pane-layout.ts:4-10), and an agent row under the lead."""
        from pepo.pty.rpc import default_shell_argv

        pty = self._pty()
        tid = new_id("terminal")
        sid = new_id("agent_session")
        token = secrets.token_urlsafe(24)
        env = {
            **team.env,
            "TMUX_PANE": pane_id,
            ENV_LEADER_PANE: LEADER_PANE,
            P.ENV_CALLER: f"terminal:{tid}",
            P.ENV_CALLER_TOKEN: token,
            P.ENV_AGENT_SESSION_ID: sid,
        }
        from pepo.contracts.launchenv import with_removed

        env = with_removed(env, ENV_REMOVE_FOR_PANES)
        shell = default_shell_argv(self.daemon)
        argv = [shell[0], "-lc", command] if command else shell
        cwd = team.cwd if os.path.isdir(team.cwd) else os.path.expanduser("~")
        conn = self.daemon.store.conn

        def insert_row(terminal_id: str) -> None:
            conn.execute(
                "INSERT INTO agent_sessions(id, agent, mode, worktree_id, terminal_id,"
                " parent_session_id, prompt, list_status, last_text, provider_session_id,"
                " caller_token, created_at, permission) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    "claude",
                    "terminal",
                    team.worktree_id,
                    terminal_id,
                    team.leader_session_id,
                    None,
                    AgentListStatus.IDLE.value,
                    f"Teammate {pane_id}",
                    None,
                    token,
                    now_ms(),
                    "own",
                ),
            )

        await pty.create(
            argv=argv,
            cwd=cwd,
            env=env,
            cols=120,
            rows=36,
            title=f"Claude teammate {pane_id}",
            worktree_id=team.worktree_id,
            kind="agent",
            terminal_id=tid,
            before_spawn=insert_row,
        )
        if self.daemon.has_service("agents"):
            with contextlib.suppress(Exception):
                self.daemon.service("agents")._publish(sid)
        return TeamPane(pane_id, tid, len(team.order), sid, split_from)

    async def _split_window(self, team: Team, args: list[str], env_pane: str) -> str:
        parsed = parse_tmux_args(
            args, ["-c", "-F", "-l", "-t"], ["-P", "-b", "-d", "-f", "-h", "-v"]
        )
        target = self._pane(team, parsed.value("-t") or env_pane)
        pane_id = f"%{team.next_pane}"
        team.next_pane += 1
        command = " ".join(parsed.positional) or None
        pane = await self._open_pane(team, pane_id, command, target.pane)
        team.panes[pane_id] = pane
        team.order.append(pane_id)
        self._save()
        if "-P" not in parsed.flags:
            return ""
        return render_format(parsed.value("-F"), format_context(team, pane), pane_id) + "\n"

    async def _respawn_pane(self, team: Team, args: list[str], env_pane: str) -> str:
        """A PTY cannot swap its program: close the tab and open a new one under the same pane id
        (dispatcher respawnPane, :130-172)."""
        parsed = parse_tmux_args(args, ["-c", "-e", "-t"], ["-k"])
        pane = self._pane(team, parsed.value("-t") or env_pane)
        if pane.pane == LEADER_PANE:
            raise TmuxError("refusing to respawn leader pane")
        command = " ".join(parsed.positional)
        if not command:
            return ""
        await self._close(pane)
        try:
            fresh = await self._open_pane(team, pane.pane, command, pane.split_from)
        except Exception:
            self._forget_pane(team, pane)
            self._save()
            raise
        pane.terminal_id, pane.agent_session_id = fresh.terminal_id, fresh.agent_session_id
        self._save()
        return ""

    async def _send_keys(self, team: Team, args: list[str], env_pane: str) -> str:
        parsed = parse_tmux_args(args, ["-t"], ["-l"])
        pane = self._pane(team, parsed.value("-t") or env_pane)
        text = send_keys_text(parsed.positional, "-l" in parsed.flags)
        if text:
            await self._pty().send(pane.terminal_id, text.encode())
        return ""

    def _capture_pane(self, team: Team, args: list[str], env_pane: str) -> str:
        parsed = parse_tmux_args(args, ["-E", "-S", "-t"], ["-J", "-N", "-p"])
        pane = self._pane(team, parsed.value("-t") or env_pane)
        snap = self._pty().snapshot(pane.terminal_id)
        lines = [ln.rstrip() for ln in snap.lines][-CAPTURE_LINES:]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines) + "\n" if "-p" in parsed.flags else ""

    async def _kill_pane(self, team: Team, args: list[str], env_pane: str) -> str:
        parsed = parse_tmux_args(args, ["-t"], [])
        pane = self._pane(team, parsed.value("-t") or env_pane)
        if pane.pane == LEADER_PANE:
            raise TmuxError("refusing to kill leader pane")
        await self._close(pane)
        self._forget_pane(team, pane)
        self._save()
        return ""

    async def _close(self, pane: TeamPane) -> None:
        pty = self._pty()
        with contextlib.suppress(RpcError):
            await pty.close(pane.terminal_id)
        row = self.daemon.store.conn.execute(
            "SELECT status FROM terminals WHERE id=?", (pane.terminal_id,)
        ).fetchone()
        if row is not None and row[0] == "running":
            # dispatcher killPane: "throw new Error(describeUnconfirmedAgentStop(close))"
            raise TmuxError(f"the terminal of pane {pane.pane} did not stop")

    def _forget_pane(self, team: Team, pane: TeamPane) -> None:
        team.panes.pop(pane.pane, None)
        team.order = [p for p in team.order if p != pane.pane]


def teammate_command(argv: list[str]) -> str:
    """For tests and messages: a tmux argv as one line."""
    return shlex.join(argv)

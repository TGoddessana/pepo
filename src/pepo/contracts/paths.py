"""Where pepo keeps its files. Every path honors env overrides so tests never touch the real home.

PEPO_HOME          default ~/.pepo           (db, socket, bots, logs)
PEPO_WORKSPACES    default ~/pepo/workspaces (new worktrees; orca uses ~/orca/workspaces)
PEPO_SKILLS_HOME   default ~/.agents/skills  (canonical skills, linked into each agent's folder)
PEPO_AGENT_HOME    default ~                 (where ~/.claude/skills etc. live; tests point it at a temp dir)

User settings live in PEPO_HOME/settings.json, a JSON object read when needed (a missing or
invalid file means every default). Keys are the SETTING_* names below.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from pathlib import Path


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser() if raw else default


@dataclass(frozen=True)
class PepoPaths:
    home: Path
    workspaces: Path
    skills_home: Path
    agent_home: Path

    @classmethod
    def from_env(cls) -> PepoPaths:
        user_home = Path.home()
        return cls(
            home=_env_path("PEPO_HOME", user_home / ".pepo"),
            workspaces=_env_path("PEPO_WORKSPACES", user_home / "pepo" / "workspaces"),
            skills_home=_env_path("PEPO_SKILLS_HOME", user_home / ".agents" / "skills"),
            agent_home=_env_path("PEPO_AGENT_HOME", user_home),
        )

    @property
    def db(self) -> Path:
        return self.home / "pepo.db"

    @property
    def run_dir(self) -> Path:
        return self.home / "run"

    @property
    def socket(self) -> Path:
        # Overridable separately: AF_UNIX paths are limited to ~104 bytes on macOS.
        raw = os.environ.get("PEPO_SOCKET")
        return Path(raw) if raw else self.run_dir / "pepo.sock"

    @property
    def pidfile(self) -> Path:
        return self.run_dir / "pepo.pid"

    @property
    def settings(self) -> Path:
        return self.home / "settings.json"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def bots(self) -> Path:
        return self.home / "bots"

    def bot_home(self, folder: str) -> Path:
        return self.bots / folder

    @property
    def connectors(self) -> Path:
        """v2.3: connector state on disk (0700): outbox/ for posts not yet sent."""
        return self.home / "connectors"

    @property
    def outbox(self) -> Path:
        return self.connectors / "outbox"

    @property
    def secrets(self) -> Path:
        """v2.3: the file TokenStore (secrets/tokens.json, 0600; dir 0700)."""
        return self.home / "secrets"

    @property
    def accounts(self) -> Path:
        """v2.13: one folder per signed-in AI provider account, accounts/<provider>/<id>/home
        (0700). The agent's own login keeps its sign-in there; pepo never copies it."""
        return self.home / "accounts"

    @property
    def sessions_db(self) -> Path:
        """v2.13: the session list and its search index, apart from pepo.db so that "Clear search
        data" can drop the searchable copy without touching anything else."""
        return self.home / "sessions.db"

    @property
    def mcp(self) -> Path:
        """v2.13: pepo's MCP server list and the record of what it wrote into each agent's own
        config (0700; servers.json and ledger.json are 0600, they can hold tokens)."""
        return self.home / "mcp"

    def ensure(self) -> None:
        """Create the folders. PEPO_HOME holds chats, bot notes, raw terminal output and the
        searchable copy of agent sessions, so it is the owner's alone (0700), also when it was
        made by an older pepo with the umask's mode."""
        for p in (self.home, self.run_dir, self.logs, self.bots):
            p.mkdir(parents=True, exist_ok=True)
        for p in (self.home, self.logs):
            with contextlib.suppress(OSError):  # a home on a filesystem without modes
                os.chmod(p, 0o700)
        os.chmod(self.run_dir, 0o700)


def private_file(path: Path) -> None:
    """Make `path` exist as an owner-only file (0600) before something else opens it. SQLite
    gives its -wal and -shm files the mode of the database file, so this covers them too."""
    with contextlib.suppress(OSError):
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        for name in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            if name.exists():
                os.chmod(name, 0o600)


# Env vars the daemon sets for every process it launches (agents, shells, bot sessions), so that
# `pepo hook ...` and `pepo bot ...` know which socket to use and who is calling.
ENV_HOME = "PEPO_HOME"
ENV_SOCKET = "PEPO_SOCKET"
ENV_TERMINAL_ID = "PEPO_TERMINAL_ID"
ENV_WORKTREE_ID = "PEPO_WORKTREE_ID"
ENV_AGENT_SESSION_ID = "PEPO_AGENT_SESSION_ID"
# "terminal:<id>" | "chat:<chat_session_id>" | "bot-chat:<bot_chat_id>" | "owner"
ENV_CALLER = "PEPO_CALLER"
# Random secret per launched process; the daemon checks it against the caller on system.hello.
ENV_CALLER_TOKEN = "PEPO_CALLER_TOKEN"

# settings.json keys.
# Pre-write Claude's folder trust (hasTrustDialogAccepted in ~/.claude.json) when pepo launches
# Claude in a worktree pepo made. Default on; only `false` turns it off.
# orca: agentWorkspaceTrustEnabled (tmp/orca/src/shared/settings/default-global-settings.ts:286)
SETTING_AGENT_WORKSPACE_TRUST = "agent_workspace_trust"
# v2.8 orchestration (docs/07 section 5). Read with pepo.settings.orchestration_settings: the
# defaults differ (two are on, one is off), so setting_enabled alone is wrong for the second one.
SETTING_WORKER_PERMISSION = "worker_permission"  # WORKER_PERMISSIONS, default "full-access"
SETTING_COORDINATOR_APPROVALS = "coordinator_approvals"  # default OFF: only `true` turns it on
SETTING_WORKER_AUTO_CLOSE = "worker_auto_close"  # default on
SETTING_RESUME_WORK_ON_RESTART = "resume_work_on_restart"  # default on

"""Where each agent keeps its own files on this computer.

The "System default" home is the person's own: ~/.claude, ~/.codex and friends, or the folder the
agent's own variable names (CLAUDE_CONFIG_DIR, CODEX_HOME ...). orca reads the same variables
(tmp/orca/src/main/claude-accounts/runtime-auth/runtime-paths.ts:14-32,
tmp/orca/src/main/mcp-servers/agent-configs/agent-mcp-config-locations.ts:46-51).

Tests: when PEPO_AGENT_HOME is set it is the home for every agent, and the agents' own variables
are not followed, so a variable left in a developer's shell can never lead a test (or a throwaway
PEPO_HOME) to the real folders. Without it the home is the user's and the variables apply.

An account pepo manages lives in PEPO_HOME/accounts/<provider>/<id>/home (accounts.profile).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from pepo.contracts.paths import PepoPaths

# pepo sets these beside the folder it injects, so its own value is never read back as the
# person's (orca: ORCA_CLAUDE_INJECTED_CONFIG_DIR, src/shared/agent-accounts/claude/
# claude-profile-routing.ts:4-8)
ENV_ACCOUNT = "PEPO_ACCOUNT"  # "<provider>:<account id>" for a process pepo launched
HOME_ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}


def agent_env(env: Mapping[str, str] | None = None) -> Mapping[str, str]:
    """The variables that may move an agent's home: none when PEPO_AGENT_HOME pins it."""
    env = os.environ if env is None else env
    if env.get("PEPO_AGENT_HOME"):
        return {}
    return env


def _own(env: Mapping[str, str], name: str) -> str | None:
    """A home variable the person set; never one pepo injected for a managed account."""
    value = (env.get(name) or "").strip()
    if not value or env.get(ENV_ACCOUNT):
        return None
    return value


def claude_home(paths: PepoPaths, env: Mapping[str, str] | None = None) -> Path:
    own = _own(agent_env(env), "CLAUDE_CONFIG_DIR")
    return Path(own).expanduser() if own else paths.agent_home / ".claude"


def claude_state_file(paths: PepoPaths, config_dir: Path | None = None) -> Path:
    """Claude's global config: .claude.json inside a config dir it was pointed at, else next to
    ~/.claude (orca: claude-folder-trust-file.ts:36-51, pepo.agents.claude_trust)."""
    env = agent_env()
    own = config_dir or (
        Path(_own(env, "CLAUDE_CONFIG_DIR")).expanduser()
        if _own(env, "CLAUDE_CONFIG_DIR")
        else None
    )
    if own is not None:
        legacy = own / ".config.json"
        return legacy if legacy.exists() else own / ".claude.json"
    legacy = paths.agent_home / ".claude" / ".config.json"
    return legacy if legacy.exists() else paths.agent_home / ".claude.json"


def codex_home(paths: PepoPaths, env: Mapping[str, str] | None = None) -> Path:
    own = _own(agent_env(env), "CODEX_HOME")
    return Path(own).expanduser() if own else paths.agent_home / ".codex"


def xdg_config_home(paths: PepoPaths) -> Path:
    own = (agent_env().get("XDG_CONFIG_HOME") or "").strip()
    return Path(own).expanduser() if own else paths.agent_home / ".config"


def xdg_data_home(paths: PepoPaths) -> Path:
    own = (agent_env().get("XDG_DATA_HOME") or "").strip()
    return Path(own).expanduser() if own else paths.agent_home / ".local" / "share"


def account_root(paths: PepoPaths, provider: str) -> Path:
    return paths.accounts / provider


def account_home(paths: PepoPaths, provider: str, account_id: str) -> Path:
    if not account_id or not all(c.isalnum() or c in "-_" for c in account_id):
        raise ValueError("invalid account id")
    return account_root(paths, provider) / account_id / "home"


def account_homes(paths: PepoPaths, provider: str) -> list[Path]:
    """Every account folder of a provider that exists, signed in or not."""
    root = account_root(paths, provider)
    try:
        ids = sorted(os.listdir(root))
    except OSError:
        return []
    return [h for h in (root / i / "home" for i in ids) if h.is_dir() and not h.is_symlink()]


def default_home(paths: PepoPaths, provider: str) -> Path:
    return claude_home(paths) if provider == "claude" else codex_home(paths)

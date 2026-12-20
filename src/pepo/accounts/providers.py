"""The providers of AI Provider Accounts, beyond Claude and Codex (round 2).

Two kinds, as in orca's Accounts page (tmp/orca/src/renderer/src/components/settings/accounts/
AccountsPane.tsx:313-366):

1. Accounts pepo keeps a folder for, switched by what a new launch is given:
   - Claude (CLAUDE_CONFIG_DIR) and Codex (CODEX_HOME): round 1, pepo.accounts.profile.
   - OpenCode and Devin, orca's "managed data accounts" (tmp/orca/src/main/
     managed-data-accounts/service.ts:185-196): the account is a private data folder, given as
     XDG_DATA_HOME and XDG_STATE_HOME; OpenCode also gets OPENCODE_DB=opencode.db and an empty
     OPENCODE_AUTH_CONTENT so an inline login in the environment cannot win over the account.
     pepo's difference: orca signs in to a scratch folder and copies the credential into the
     account; pepo runs the agent's own login with the account folder as its data home, so
     nothing is ever copied (the rule of docs/11 section 4).

2. Sign-ins pepo only reads, to say who is signed in on this computer (orca's Grok, Cursor,
   Copilot and Gemini sections: "Orca only reads it — it never changes your ... login"):
   who, and where pepo read it. Never a token: each reader below takes the identity fields and
   nothing else.

Antigravity: orca keeps copies of the `agy` login and swaps them in the OS keychain
(tmp/orca/src/main/antigravity/native-*-credentials.ts). pepo does not copy or rewrite a
login, so Antigravity is in the second list (is `agy` signed in) and has no account switch.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pepo.contracts.paths import PepoPaths

from . import homes, profile
from .profile import Identity

# ------------------------------------------------------------------ managed accounts


def _data_env(home: Path) -> dict[str, str]:
    return {"XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state")}


def opencode_env(home: Path) -> dict[str, str]:
    return {**_data_env(home), "OPENCODE_DB": "opencode.db", "OPENCODE_AUTH_CONTENT": ""}


def prepare_data_home(home: Path) -> None:
    for sub in ("data", "state"):
        (home / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(home, 0o700)


def opencode_integrations(data_home: Path) -> list[str]:
    """The integrations an OpenCode data folder is signed in to, by id only. OpenCode 1 keeps
    them as the keys of opencode/auth.json; OpenCode 2 in the `credential` table of its database
    (tmp/orca/src/main/managed-data-accounts/credential-capture.ts:31-79 reads the same column)."""
    found: set[str] = set()
    try:
        with open(data_home / "opencode" / "auth.json", encoding="utf-8") as f:
            auth = json.load(f)
        if isinstance(auth, dict):
            found |= {str(k) for k, v in auth.items() if isinstance(v, dict) and v}
    except (OSError, ValueError):
        pass
    db = data_home / "opencode" / "opencode.db"
    if db.is_file():
        try:
            with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
                if "credential" in tables:
                    rows = conn.execute("SELECT integration_id FROM credential LIMIT 65")
                    found |= {str(r[0]) for r in rows if isinstance(r[0], str)}
        except sqlite3.Error:
            pass
    return sorted(found)


def opencode_identity(home: Path) -> Identity | None:
    ids = opencode_integrations(home / "data" if (home / "data").is_dir() else home)
    if not ids:
        return None
    # the integration ids are the account's name: OpenCode has no single email
    return Identity(None, ", ".join(ids), None, plan=None)


def devin_identity(home: Path) -> Identity | None:
    """Signed in when Devin's credentials file is there; who it is, Devin does not write down
    (credential-capture.ts:87-110 accepts the same file)."""
    data = home / "data" if (home / "data").is_dir() else home
    for name in ("devin/credentials.toml", "devin/cli/credentials.toml"):
        try:
            if (data / name).stat().st_size > 0:
                return Identity(None, None, None, plan=None)
        except OSError:
            continue
    return None


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    name: str
    command: str  # the agent's command; Settings > Agents may replace it (agent_cmd_overrides)
    login_args: tuple[str, ...]
    env_of: Callable[[Path], dict[str, str]]  # what a launch on this account folder is given
    env_keys: tuple[str, ...]  # the variables env_of sets (cleared when the selection changes)
    agents: tuple[str, ...]  # catalog agents that run on this provider's account
    # sign-in variables that would win over the account (stripped for a managed launch)
    auth_env: tuple[str, ...] = ()


# orca CLAUDE_AUTH_ENV_VARS (tmp/orca/src/main/claude-accounts/runtime-auth/environment.ts:8-13)
CLAUDE_AUTH_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
)

SPECS: dict[str, ProviderSpec] = {
    "claude": ProviderSpec(
        "claude",
        "Claude",
        "claude",
        ("auth", "login", "--claudeai"),
        lambda home: {"CLAUDE_CONFIG_DIR": str(home)},
        ("CLAUDE_CONFIG_DIR",),
        # a team's lead is Claude Code itself (catalog `claude-agent-teams`): same account
        ("claude", "claude-agent-teams"),
        CLAUDE_AUTH_ENV,
    ),
    "codex": ProviderSpec(
        "codex",
        "Codex",
        "codex",
        ("login",),
        lambda home: {"CODEX_HOME": str(home)},
        ("CODEX_HOME",),
        ("codex",),
    ),
    # orca: `opencode auth login` and `devin auth login --force-manual-token-flow`
    # (tmp/orca/src/cli/accounts/data-account-commands.ts:80-96)
    "opencode": ProviderSpec(
        "opencode",
        "OpenCode",
        "opencode",
        ("auth", "login"),
        opencode_env,
        ("XDG_DATA_HOME", "XDG_STATE_HOME", "OPENCODE_DB", "OPENCODE_AUTH_CONTENT"),
        ("opencode",),
    ),
    "devin": ProviderSpec(
        "devin",
        "Devin",
        "devin",
        ("auth", "login", "--force-manual-token-flow"),
        _data_env,
        ("XDG_DATA_HOME", "XDG_STATE_HOME"),
        ("devin",),
    ),
}
PROVIDER_OF_AGENT = {agent: spec.id for spec in SPECS.values() for agent in spec.agents}


def default_home(paths: PepoPaths, provider: str) -> Path:
    """The person's own folder for this provider (System default)."""
    if provider == "claude":
        return homes.claude_home(paths)
    if provider == "codex":
        return homes.codex_home(paths)
    return homes.xdg_data_home(paths)


def identity(paths: PepoPaths, provider: str, home: Path, *, own: bool = False) -> Identity | None:
    """Who a folder is signed in as. `own`: the person's own folder, whose layout differs for
    the data-home providers (it is the data home itself)."""
    if provider == "claude":
        state = homes.claude_state_file(paths) if own else homes.claude_state_file(paths, home)
        return profile.claude_identity(state)
    if provider == "codex":
        return profile.codex_identity(home)
    if provider == "opencode":
        return opencode_identity(home)
    return devin_identity(home)


def prepare(paths: PepoPaths, provider: str, home: Path) -> None:
    if provider == "claude":
        profile.prepare_claude_home(
            home, homes.claude_home(paths), homes.claude_state_file(paths), paths.agent_home
        )
    elif provider == "codex":
        profile.prepare_codex_home(home, homes.codex_home(paths))
    else:
        home.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        home.mkdir(exist_ok=True, mode=0o700)
        prepare_data_home(home)


def auth_like_headers(value: str | None) -> bool:
    """isAuthLikeCustomHeaders (environment.ts:86-91)."""
    import re

    return bool(value and re.search(r"authorization|x-api-key|api-key|bearer", value, re.I))


def stripped_auth_env(provider: str, env: Mapping[str, str]) -> list[str]:
    """The sign-in variables in `env` that a launch on a managed account must not inherit: they
    would be used before the account (orca applyClaudeEnvPatch with stripAuthEnv:
    environment.ts:36-51)."""
    spec = SPECS.get(provider)
    if spec is None:
        return []
    out = [name for name in spec.auth_env if (env.get(name) or "").strip()]
    if provider == "claude" and auth_like_headers(env.get("ANTHROPIC_CUSTOM_HEADERS")):
        out.append("ANTHROPIC_CUSTOM_HEADERS")
    return out


# ------------------------------------------------------------------ sign-ins pepo only reads


@dataclass
class LocalSignIn:
    provider: str
    name: str
    signed_in: bool = False
    who: str | None = None  # an email or a login name
    detail: str | None = None  # where pepo read it, in words
    usage: bool = False  # pepo can ask this provider for plan usage (pepo.usage.polling)
    error: str | None = None


def _json_file(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            return None
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def grok_sign_in(paths: PepoPaths) -> LocalSignIn:
    """~/.grok/auth.json: the email of the xAI sign-in (tmp/orca/src/main/grok-accounts/
    status.ts)."""
    from pepo.usage.credentials import parse_grok_login

    env = homes.agent_env()
    home = Path(env.get("GROK_HOME", "").strip() or paths.agent_home / ".grok")
    out = LocalSignIn("grok", "Grok", detail="~/.grok/auth.json", usage=True)
    try:
        raw = (home / "auth.json").read_text(encoding="utf-8")
    except OSError:
        return out
    login = parse_grok_login(raw)
    if login is None:
        out.error = "Grok auth file has no sign-in pepo can read"
        return out
    out.signed_in, out.who = True, login.email
    if login.cursor_issued:
        out.usage = False
        out.detail = "~/.grok/auth.json (signed in through Cursor)"
    elif not login.fresh():
        out.error = "Sign-in expired. Run grok once; sign in if it asks."
    return out


def copilot_sign_in(paths: PepoPaths) -> LocalSignIn:
    """Copilot CLI's config.json: lastLoggedInUser, else the first of loggedInUsers
    (tmp/orca/src/main/rate-limits/providers/copilot/copilot-cli-config.ts:27-38,144-156)."""
    env = homes.agent_env()
    home = Path(env.get("COPILOT_HOME", "").strip() or paths.agent_home / ".copilot")
    out = LocalSignIn("copilot", "GitHub Copilot", detail="~/.copilot/config.json", usage=True)
    config = _json_file(home / "config.json")
    if config is None:
        return out
    users = config.get("loggedInUsers") if isinstance(config.get("loggedInUsers"), list) else []
    user = config.get("lastLoggedInUser") or (users[0] if users else None)
    if isinstance(user, dict) and _text(user.get("login")):
        host = (_text(user.get("host")) or "").removeprefix("https://")
        out.signed_in = True
        out.who = user["login"].strip() + (f" ({host})" if host and host != "github.com" else "")
    return out


def gemini_sign_in(paths: PepoPaths) -> LocalSignIn:
    """~/.gemini/google_accounts.json names the active Google account; oauth_creds.json being
    there says the CLI is signed in (tmp/orca/src/main/rate-limits/providers/gemini/
    gemini-oauth-sources.ts:17)."""
    home = paths.agent_home / ".gemini"
    out = LocalSignIn("gemini", "Gemini", detail="~/.gemini")
    accounts = _json_file(home / "google_accounts.json") or {}
    signed = (home / "oauth_creds.json").is_file()
    out.who = _text(accounts.get("active"))
    out.signed_in = signed or bool(out.who)
    if not out.signed_in:
        settings = _json_file(home / "settings.json") or {}
        auth = settings.get("security") if isinstance(settings.get("security"), dict) else settings
        kind = auth.get("auth") if isinstance(auth.get("auth"), dict) else {}
        chosen = _text(kind.get("selectedType")) or _text(settings.get("selectedAuthType"))
        if chosen and "api" in chosen.lower():
            out.signed_in, out.who, out.detail = True, "API key", "~/.gemini/settings.json"
    return out


def cursor_sign_in(paths: PepoPaths) -> LocalSignIn:
    """cursor-agent's cli-config.json carries who is signed in and no token
    (tmp/orca/src/main/rate-limits/providers/cursor/cursor-auth-paths.ts:27-34,
    cursor-auth.ts:56-81)."""
    import sys

    if sys.platform == "darwin":
        root = paths.agent_home / ".cursor"
    else:
        root = homes.xdg_config_home(paths) / "cursor"
    out = LocalSignIn("cursor", "Cursor", detail="cursor-agent (cli-config.json)")
    config = _json_file(root / "cli-config.json") or {}
    info = config.get("authInfo") if isinstance(config.get("authInfo"), dict) else {}
    out.who = _text(info.get("email")) or _text(info.get("displayName"))
    out.signed_in = bool(out.who)
    return out


def antigravity_sign_in(paths: PepoPaths) -> LocalSignIn:
    """Whether `agy` has a stored login: its token file or the marker it leaves when the login
    is in the OS keyring (tmp/orca/src/main/antigravity/agy-credential-presence.ts:40-45). pepo
    does not read the keyring, so it cannot say who."""
    home = paths.agent_home / ".gemini" / "antigravity-cli"
    out = LocalSignIn("antigravity", "Antigravity", detail="agy (~/.gemini/antigravity-cli)")
    try:
        names = set(os.listdir(home))
    except OSError:
        return out
    out.signed_in = "antigravity-oauth-token" in names or any("keyring" in n for n in names)
    return out


LOCAL_SIGN_INS: tuple[Callable[[PepoPaths], LocalSignIn], ...] = (
    antigravity_sign_in,
    gemini_sign_in,
    grok_sign_in,
    cursor_sign_in,
    copilot_sign_in,
)


def local_sign_ins(paths: PepoPaths) -> list[LocalSignIn]:
    out = []
    for read in LOCAL_SIGN_INS:
        try:
            out.append(read(paths))
        except Exception:  # one unreadable file never hides the others
            continue
    return out

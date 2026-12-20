"""An account's folder: what pepo puts in it, what it reads from it, how it goes away.

The idea is orca's (stablyai/orca @ 19f0a42): one folder per account, used as the agent's own
config folder (CLAUDE_CONFIG_DIR / CODEX_HOME). The agent's own login writes the sign-in into
that folder; pepo never copies, moves or prints a sign-in, and the person's own folder (System
default) is never changed by a switch.

What pepo writes on a real machine, all under PEPO_HOME/accounts/<provider>/<id>/:
- home/                         the folder the agent runs with (0700)
- settings-sync.json            Claude: digests of the settings last copied (no values)
Inside home/, Claude (orca: tmp/orca/src/main/claude-accounts/profiles/setup/):
- projects, session-env, file-history, shell-snapshots, todos, paste-cache, tasks, plans,
  transcripts  -> links to the same folders of the person's own Claude folder, so every account
  sees one history and a conversation can go on under another account
  (claude-profile-history.ts:16-27; a missing folder there is created empty)
- every other plain folder of the person's Claude folder (skills, agents, commands, plugins ...)
  -> a link; plain files -> a copy; CLAUDE.md -> one import line (claude-profile-provisioning.ts)
- settings.json -> a copy kept in step key by key (claude-profile-settings.ts:21-109)
- .claude.json  -> the person's settings-like keys merged in; sign-in and per-account state stay
  the account's own (claude-profile-state.ts:1-158)
Inside home/, Codex (orca: tmp/orca/src/main/codex/configuration/homes/codex-home-paths.ts:23-39,
tmp/orca/src/main/codex-accounts/managed-homes/codex-config-mirror.ts):
- sessions, archived_sessions -> links (one history); skills, hooks, plugins, plugin-state,
  profile-v2, themes, prompts -> links; AGENTS.md and config.toml -> copies of the person's own

What pepo reads: the account's email and organization from Claude's `.claude.json`
(`oauthAccount`), and the email and plan claims of Codex's `auth.json` id token. Never a token.

What the agent itself writes there at sign-in: on macOS Claude keeps the sign-in in the login
keychain under "Claude Code-credentials-<8 hex of sha256(folder)>" (orca: runtime-auth/
keychain.ts:74-82), elsewhere in home/.credentials.json; Codex in home/auth.json. Removing an
account deletes its folder and that one keychain item, never the person's own
"Claude Code-credentials".
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import jsonfile

log = logging.getLogger("pepo.accounts")

# claude-profile-history.ts:16-27 ("sessions" is each folder's own live-process registry)
CLAUDE_HISTORY_DIRS = (
    "projects",
    "session-env",
    "file-history",
    "shell-snapshots",
    "todos",
    "paste-cache",
    "tasks",
    "plans",
    "transcripts",
)
# claude-profile-provisioning.ts:27-92: runtime state that stays each account's own
CLAUDE_RUNTIME_STATE = frozenset(
    """.claude.json .claude.json.backup .credentials.json .session_ingress_token active-time.json
    antproto.json api-dumps backups bridge-spawn cache ccr ccr-home-seed.json chrome
    computer-use.lock daemon debug downloads dump-prompts feedback feedback-bundles file-history
    file-transfers gh-pr-status-cache.json hfi-auth.json history.jsonl ide image-cache jobs local
    local-settings logs loop.md mcp-discovery-cache mcp-needs-auth-cache.json mcp-skill-archives
    paste-cache plans policy-limits.json project-settings projects remote remote-control
    remote-settings.json scratch seed-admin server-sessions.json server.lock session-env sessions
    shares shell-snapshots startup-perf state stats-cache.json statsig storage-v2 systemd tasks
    teams telemetry todos traces uploads usage-data""".split()
)
CLAUDE_UNSHARED = CLAUDE_RUNTIME_STATE | {"settings.json", *CLAUDE_HISTORY_DIRS}
# claude-profile-provisioning.ts:100-107: saved copies can hold old keys
_DATA_EXT = r"(json[5cl]?|ya?ml|toml|txt|ini|env|conf|cfg|xml|plist|db|sqlite3?)"
_SAVED_COPY = re.compile(r"\.(bak|backup|orig|old)\d*([-_ ~][^.]*)?(\.[\d\-_:tz]+)*$|\.tmp$|~$")
_WRITE_TEMP = re.compile(r"\.tmp\.(?:[0-9a-f]{8}|\d+\.[0-9a-f]{12})$")
_JSON_BACKUP = re.compile(r"\.json\.(bak|backup|orig|old)\d*(\.[^.]+)*$")
_BACKUP_TAG = re.compile(rf"\.(bak|backup|orig|old)\d*\.{_DATA_EXT}$")
_DATA_COPY = re.compile(rf" (- )?copy( \d+| \(\d+\))?\.{_DATA_EXT}$")
CLAUDE_MEMORY_IMPORT = "@~/.claude/CLAUDE.md\n"

# claude-profile-state.ts:2-65: deliberate configuration is shared, unknown state is the account's
SHARED_CONFIG_KEYS = (
    "apiKeyHelper installMethod autoUpdates autoUpdatesProtectedForNative theme verbose"
    " preferredNotifChannel shiftEnterKeyBindingInstalled editorMode hasUsedBackslashReturn"
    " autoCompactEnabled autoScrollEnabled showTurnDuration externalEditorContext"
    " showMessageTimestamps diffTool env todoFeatureEnabled showExpandedTodos briefTranscript"
    " diffSidebarOpen messageIdleNotifThresholdMs autoConnectIde autoInstallIdeExtension"
    " fileCheckpointingEnabled terminalProgressBarEnabled showStatusInTerminalTab"
    " taskCompleteNotifEnabled inputNeededNotifEnabled agentPushNotifEnabled respectGitignore"
    " claudeInChromeDefaultEnabled hasCompletedClaudeInChromeOnboarding lspRecommendationDisabled"
    " lspRecommendationNeverPlugins copyFullResponse copyOnSelect leftArrowOpensAgents"
    " defaultToAgentsView prStatusFooterEnabled remoteControlAtStartup autoUploadSessions"
    " autoAddRemoteControlDaemonWorker remoteDialogSeen workflowSizeGuideline favoritePlugins"
    " preferTmuxOverIterm2 codeReviewLastEffort codeReviewLastMaxFindings"
    " bypassPermissionsModeAccepted mcpServers"
).split()
SHARED_PROJECT_KEYS = (
    "allowedTools",
    "mcpContextUris",
    "mcpServers",
    "enabledMcpjsonServers",
    "disabledMcpjsonServers",
    "hasClaudeMdExternalIncludesApproved",
    "hasTrustDialogAccepted",
)

# codex-home-paths.ts:23-39
CODEX_HISTORY_DIRS = ("sessions", "archived_sessions")
CODEX_LINKED = ("skills", "hooks", "plugins", "plugin-state", "profile-v2", "themes", "prompts")
CODEX_COPIED = ("AGENTS.md", "config.toml")

CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
SECURITY_BIN = "/usr/bin/security"


@dataclass
class Identity:
    email: str | None = None
    organization: str | None = None
    organization_id: str | None = None
    plan: str | None = None

    def same_login(self, other: Identity) -> bool:
        """orca isSameClaudeLogin (claude-account-folder.ts:82-93): the same email, and the same
        organization when both name one."""
        if not self.email or not other.email:
            return False
        if self.email.strip().lower() != other.email.strip().lower():
            return False
        return (
            not self.organization_id
            or not other.organization_id
            or self.organization_id == other.organization_id
        )


def _str(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


# ------------------------------------------------------------------ links and copies


def _link_dir(source: Path, target: Path) -> str:
    """Make `target` a link to the folder `source` (claude-profile-sharing.ts:16-51). A link or a
    non-empty folder that is someone else's stays ("user-owned")."""
    try:
        canonical = os.path.realpath(source, strict=True)
    except OSError:
        return "absent"
    if os.path.islink(target):
        try:
            return (
                "unchanged" if os.path.realpath(target, strict=True) == canonical else "user-owned"
            )
        except OSError:
            os.unlink(target)  # a broken link
    elif os.path.lexists(target):
        if not os.path.isdir(target) or os.listdir(target):
            return "user-owned"
        os.rmdir(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(source, target, target_is_directory=True)
    return "linked"


def _merge_into_link(source: Path, target: Path) -> str:
    """History: `target` (the account's folder) becomes a link to `source` (the person's); what
    the account's folder already held moves there first, never over an existing entry
    (claude-profile-history.ts mergeClaudeProfileDirectory)."""
    source.mkdir(parents=True, exist_ok=True)
    if os.path.isdir(target) and not os.path.islink(target):
        for name in os.listdir(target):
            dest = source / name
            if not os.path.lexists(dest):
                shutil.move(str(target / name), str(dest))
        if os.listdir(target):
            return "user-owned"  # same-named entries on both sides: keep both, do not link
    return _link_dir(source, target)


def _copy_file(source: Path, target: Path, render: Callable[[bytes], bytes] | None = None) -> str:
    """Files are copied, not linked: programs save by rename, which would replace a link
    (claude-profile-sharing.ts:53-84)."""
    try:
        data = source.read_bytes()
        mode = source.stat().st_mode & 0o777
    except OSError:
        return "absent"
    if render:
        data = render(data)
    if os.path.islink(target):
        return "user-owned"
    try:
        if target.read_bytes() == data:
            return "unchanged"
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".pepo-tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    os.replace(tmp, target)
    return "synced"


def _unshared_file(lower: str) -> bool:
    if lower == "settings.local.json":
        return False
    return bool(
        lower in CLAUDE_UNSHARED
        or _SAVED_COPY.search(lower)
        or _JSON_BACKUP.search(lower)
        or _DATA_COPY.search(lower)
        or _WRITE_TEMP.search(lower)
        or _BACKUP_TAG.search(lower)
    )


def _shared_entry(name: str) -> bool:
    return (
        name not in CLAUDE_UNSHARED
        and not name.startswith(".")
        and not name.startswith("daemon")
        and not name.startswith("agent-memory")
    )


# ------------------------------------------------------------------ claude


def _digests(value: dict[str, Any]) -> dict[str, str]:
    """Digests, not values, so keys in settings are not stored a second time."""
    return {
        k: hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()
        for k, v in value.items()
    }


def sync_claude_settings(source: Path, target: Path, record: Path) -> str:
    """claude-profile-settings.ts:21-109: apply each top-level key the person's settings changed
    since the last sync and keep the rest of the account's copy, so what Claude saves there
    itself (like /model) survives."""
    if os.path.islink(target):
        return "user-owned"
    defaults = jsonfile.read_object(source)
    if defaults == "unreadable":
        return "unreadable"
    defaults = {} if defaults == "missing" else defaults
    assert isinstance(defaults, dict)
    digests = _digests(defaults)
    last = jsonfile.read_object(record)
    current = jsonfile.read_object(target)
    if isinstance(current, dict) and isinstance(last, dict):
        settings = dict(current)
        for key in {*digests, *last}:
            if last.get(key) == digests.get(key):
                continue
            if key in defaults:
                settings[key] = defaults[key]
            else:
                settings.pop(key, None)
    else:
        settings = dict(defaults)  # no record: the person's settings win whole
    outcome = "unchanged"
    if settings != current and not (current == "missing" and not defaults):
        mode = (source.stat().st_mode & 0o777) if source.exists() else 0o600
        jsonfile.write_text_atomic(target, jsonfile.dump(settings), mode)
        outcome = "synced"
    if last != digests:
        jsonfile.write_text_atomic(record, json.dumps(digests) + "\n", 0o600)
    return outcome


def shared_claude_state(source: dict[str, Any]) -> dict[str, Any]:
    """claude-profile-state.ts:79-112 (selectSharedClaudeProfileState)."""
    shared: dict[str, Any] = {k: source[k] for k in SHARED_CONFIG_KEYS if k in source}
    projects = source.get("projects")
    if isinstance(projects, dict):
        picked = {}
        for path, entry in projects.items():
            if isinstance(entry, dict):
                selected = {k: entry[k] for k in SHARED_PROJECT_KEYS if k in entry}
                if selected:
                    picked[path] = selected
        if picked:
            shared["projects"] = picked
    if source.get("hasCompletedOnboarding") is True:
        shared["hasCompletedOnboarding"] = True
    rejected = source.get("customApiKeyResponses")
    if isinstance(rejected, dict) and isinstance(rejected.get("rejected"), list):
        keep = [v for v in rejected["rejected"] if isinstance(v, str)]
        if keep:
            shared["customApiKeyResponses"] = {"rejected": keep}
    return shared


def merge_claude_state(current: dict[str, Any], shared: dict[str, Any]) -> dict[str, Any]:
    """claude-profile-state.ts:114-158 (mergeClaudeProfileState): keys Claude added only in the
    account's folder stay."""
    config = dict(current)
    for key, value in shared.items():
        own = current.get(key)
        if key == "hasCompletedOnboarding":
            config.setdefault(key, True)
        elif key == "customApiKeyResponses" and isinstance(value, dict):
            if own is None or isinstance(own, dict):
                before = (own or {}).get("rejected")
                if before is None or isinstance(before, list):
                    merged = list(before or [])
                    merged += [v for v in value["rejected"] if v not in merged]
                    config[key] = {**(own or {}), "rejected": merged}
        elif key == "projects" and isinstance(value, dict):
            if own is None or isinstance(own, dict):
                projects = dict(own or {})
                for path, entry in value.items():
                    mine = projects.get(path)
                    if isinstance(entry, dict) and (mine is None or isinstance(mine, dict)):
                        trusted = (mine or {}).get("hasTrustDialogAccepted") is True
                        projects[path] = {
                            **(mine or {}),
                            **entry,
                            **({"hasTrustDialogAccepted": True} if trusted else {}),
                        }
                config[key] = projects
        elif key == "mcpServers" and isinstance(own, dict) and isinstance(value, dict):
            config[key] = {**own, **value}
        else:
            config[key] = value
    return config


def prepare_claude_home(
    home: Path, default_home: Path, default_state: Path, user_home: Path
) -> dict[str, str]:
    """Create or refresh one Claude account folder; returns what happened per entry. Safe to run
    before every launch: nothing is written when nothing changed."""
    report: dict[str, str] = {}
    home.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    home.mkdir(exist_ok=True, mode=0o700)
    if os.path.realpath(home) == os.path.realpath(default_home):
        raise ValueError("an account folder cannot be the person's own Claude folder")
    default_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in CLAUDE_HISTORY_DIRS:
        report[name] = _merge_into_link(default_home / name, home / name)
    imported = os.path.realpath(default_home) == os.path.realpath(user_home / ".claude")
    try:
        names = [n for n in sorted(os.listdir(default_home)) if _shared_entry(n)]
    except OSError:
        names = []
    for name in names:
        source, target = default_home / name, home / name
        if source.is_dir():
            report[name] = _link_dir(source, target)
        elif source.is_file() and not _unshared_file(name.lower()):
            if name == "CLAUDE.md" and imported:
                # import ~/.claude memory instead of copying, so it is not loaded twice
                report[name] = _copy_file(source, target, lambda _b: CLAUDE_MEMORY_IMPORT.encode())
            else:
                report[name] = _copy_file(source, target)
    report["settings.json"] = sync_claude_settings(
        default_home / "settings.json", home / "settings.json", home.parent / "settings-sync.json"
    )
    source_state = jsonfile.read_object(default_state)
    if isinstance(source_state, dict):
        shared = shared_claude_state(source_state)
        report[".claude.json"] = jsonfile.update_object(
            home / ".claude.json",
            lambda current: merge_claude_state(current, shared),
            create=True,
            claude_lock=True,
        )
    else:
        report[".claude.json"] = source_state
    return report


def claude_identity(state_file: Path) -> Identity | None:
    """Who a Claude folder is signed in as (claude-account-folder.ts:95-106): `oauthAccount` of
    its .claude.json. None when nobody is."""
    state = jsonfile.read_object(state_file)
    if not isinstance(state, dict):
        return None
    account = state.get("oauthAccount")
    if not isinstance(account, dict):
        return None
    email = _str(account.get("emailAddress"))
    if not email:
        return None
    return Identity(
        email=email,
        organization=_str(account.get("organizationName")),
        organization_id=_str(account.get("organizationUuid")),
    )


def claude_keychain_service(config_dir: str) -> str:
    """Claude 2.1+ names its keychain item after the config folder (keychain.ts:74-82)."""
    digest = hashlib.sha256(unicodedata.normalize("NFC", config_dir).encode()).hexdigest()
    return f"{CLAUDE_KEYCHAIN_SERVICE}-{digest[:8]}"


Runner = Callable[[list[str]], int]


def _run_security(argv: list[str]) -> int:
    return subprocess.run(argv, capture_output=True, timeout=20).returncode


def keychain_in_use() -> bool:
    """Only on macOS, and never under the test switch that also keeps pepo's own tokens in a file."""
    return (
        sys.platform == "darwin"
        and os.path.exists(SECURITY_BIN)
        and os.environ.get("PEPO_TOKEN_STORE") != "file"
    )


def delete_claude_keychain_items(home: Path, user_home: Path, run: Runner | None = None) -> int:
    """Remove the sign-in Claude kept for this account folder (claude-account-folder.ts:230-250).
    Only items named after the folder are touched: the plain "Claude Code-credentials" item is the
    person's own and is never named here."""
    if run is None:
        if not keychain_in_use():
            return 0
        run = _run_security
    spellings: set[str] = set()
    for folder in {str(home), os.path.realpath(home)}:
        trimmed = folder.rstrip("/")
        rest = trimmed[len(str(user_home)) :] if trimmed.startswith(str(user_home) + "/") else None
        for spelling in [trimmed, *([f"~{rest}", f"$HOME{rest}"] if rest else [])]:
            spellings.update((spelling, spelling + "/"))
    deleted = 0
    for spelling in sorted(spellings):
        service = claude_keychain_service(spelling)
        assert service != CLAUDE_KEYCHAIN_SERVICE
        for _ in range(4):  # each call removes one item of that name
            if run([SECURITY_BIN, "delete-generic-password", "-s", service]) != 0:
                break
            deleted += 1
    return deleted


# ------------------------------------------------------------------ codex


def prepare_codex_home(home: Path, default_home: Path) -> dict[str, str]:
    report: dict[str, str] = {}
    home.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    home.mkdir(exist_ok=True, mode=0o700)
    if os.path.realpath(home) == os.path.realpath(default_home):
        raise ValueError("an account folder cannot be the person's own Codex folder")
    default_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in CODEX_HISTORY_DIRS:
        report[name] = _merge_into_link(default_home / name, home / name)
    for name in CODEX_LINKED:
        report[name] = _link_dir(default_home / name, home / name)
    for name in CODEX_COPIED:
        report[name] = _copy_file(default_home / name, home / name)
    return report


def _jwt_claims(token: Any) -> dict[str, Any]:
    """The payload of a JWT, unverified: used only to show who an account is."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    body = token.split(".")[1]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def codex_identity(home: Path) -> Identity | None:
    """Who a Codex folder is signed in as: the email and plan claims of auth.json's id token
    (orca: tmp/orca/src/main/codex-accounts/credentials/codex-auth-identity.ts:160-195). The
    tokens themselves never leave this function. An API key sign-in has no email."""
    auth = jsonfile.read_object(home / "auth.json")
    if not isinstance(auth, dict):
        return None
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    claims = _jwt_claims(tokens.get("id_token") or tokens.get("idToken"))
    auth_claims = claims.get("https://api.openai.com/auth")
    auth_claims = auth_claims if isinstance(auth_claims, dict) else {}
    profile = claims.get("https://api.openai.com/profile")
    profile = profile if isinstance(profile, dict) else {}
    email = _str(claims.get("email")) or _str(profile.get("email"))
    if email:
        return Identity(
            email=email,
            organization_id=_str(auth_claims.get("chatgpt_account_id"))
            or _str(tokens.get("account_id")),
            plan=_str(auth_claims.get("chatgpt_plan_type")),
        )
    if _str(auth.get("OPENAI_API_KEY")):
        return Identity(email=None, plan="API key")
    return None


# ------------------------------------------------------------------ removal


def remove_account_folder(home: Path) -> None:
    """Delete accounts/<provider>/<id>. Links are unlinked first, so a shared history folder is
    never followed and emptied (claude-account-folder.ts:252-282)."""
    folder = home.parent
    _unlink_links(folder)
    shutil.rmtree(folder, ignore_errors=False)


def _unlink_links(folder: Path) -> None:
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        path = folder / name
        if os.path.islink(path):
            with contextlib.suppress(OSError):
                os.unlink(path)
        elif os.path.isdir(path):
            _unlink_links(path)

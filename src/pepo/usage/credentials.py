"""Reading an agent's own sign-in for one request, the way orca's usage polling does, and
nothing more.

This is the only place pepo reads a login secret. The rules (docs/11, "사용량 물어보기"):
- A token is read at the moment a usage request is about to be sent, used for that one request,
  and dropped. It is never stored, logged, published, put in an error or passed on a command
  line. The dataclasses below keep it out of repr().
- Only when the person left usage polling on (Settings > Stats & Usage, orca's default).
- Tests never come here with a real secret: they use `FakeCredentials` or files they wrote
  themselves under PEPO_AGENT_HOME, and the keychain is not touched under PEPO_TOKEN_STORE=file.

What is read, exactly:
- Claude: on macOS the keychain item "Claude Code-credentials" (the person's own sign-in) or
  "Claude Code-credentials-<8 hex>" (an account folder), with /usr/bin/security; else, and when
  the keychain copy is missing or expired, <config dir>/.credentials.json. Field
  claudeAiOauth.accessToken (orca: tmp/orca/src/main/rate-limits/providers/claude/
  claude-oauth-credentials.ts:33-161).
- Codex: <codex home>/auth.json, tokens.access_token and tokens.account_id (codex/
  codex-backend-auth.ts:67-92). An API-key login has no usage to ask about.
- Grok: <grok home>/auth.json, the entry of https://auth.x.ai (grok/grok-auth.ts:63-118).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pepo.accounts import profile

SECURITY_TIMEOUT_S = 10
GROK_ISSUER = "https://auth.x.ai"
GROK_CURSOR_KEY = "cursor::session"
GROK_TOKEN_SKEW_MS = 5 * 60 * 1000


@dataclass(frozen=True)
class ClaudeLogin:
    token: str | None = field(repr=False)
    plan: str | None = None
    expires_at: int | None = None  # ms
    refreshable: bool = False
    source: str = "none"  # keychain | credentials-file | none


@dataclass(frozen=True)
class CodexLogin:
    token: str = field(repr=False)
    account_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class GrokLogin:
    token: str = field(repr=False)
    user_id: str | None = field(default=None, repr=False)
    email: str | None = None
    team_id: str | None = None
    expires_at: int | None = None
    cursor_issued: bool = False

    def fresh(self, now_ms: int | None = None) -> bool:
        if self.expires_at is None:
            return True
        now = int(time.time() * 1000) if now_ms is None else now_ms
        return self.expires_at - now > GROK_TOKEN_SKEW_MS


class Credentials(Protocol):
    def claude(self, config_dir: Path, *, own: bool) -> ClaudeLogin: ...

    def codex(self, home: Path) -> CodexLogin | None: ...

    def grok(self, home: Path) -> GrokLogin | None: ...


def parse_claude_login(raw: str, source: str) -> ClaudeLogin:
    """parseClaudeOAuthCredentialsJson. The plan is what Claude Code last wrote beside the token
    ("pro", "max_20x"), not live billing."""
    try:
        oauth = json.loads(raw).get("claudeAiOauth")
    except (ValueError, AttributeError):
        return ClaudeLogin(None, source="none")
    if not isinstance(oauth, dict):
        return ClaudeLogin(None, source=source)
    plan = oauth.get("subscriptionType")
    plan = plan.strip() if isinstance(plan, str) and plan.strip() else None
    tier = oauth.get("rateLimitTier")
    if plan and plan.lower() == "max" and isinstance(tier, str):
        import re

        found = re.search(r"(?:^|_)max_(\d+x)$", tier.strip(), re.I)
        if found:
            plan = f"max_{found.group(1).lower()}"
    token = oauth.get("accessToken")
    expires = oauth.get("expiresAt")
    return ClaudeLogin(
        token if isinstance(token, str) and token else None,
        plan=plan,
        expires_at=int(expires) if isinstance(expires, (int, float)) else None,
        refreshable=bool(oauth.get("refreshToken")),
        source=source,
    )


def parse_codex_login(raw: str) -> CodexLogin | None:
    try:
        auth = json.loads(raw)
    except ValueError:
        return None
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(token, str) or not token:
        return None  # an API-key login
    account = tokens.get("account_id")
    return CodexLogin(token, account if isinstance(account, str) and account else None)


def _grok_entry(entry: Any) -> GrokLogin | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not entry["key"]:
        return None
    from .records import parse_time

    def text(name: str) -> str | None:
        return entry[name] if isinstance(entry.get(name), str) else None

    return GrokLogin(
        entry["key"],
        user_id=text("user_id"),
        email=text("email"),
        team_id=text("team_id"),
        expires_at=parse_time(entry.get("expires_at")),
    )


def parse_grok_login(raw: str, now_ms: int | None = None) -> GrokLogin | None:
    """parseGrokAuthJson (grok-auth.ts:63-108): a fresh xAI sign-in first, else an expired one;
    a session Cursor issued only when there is no xAI one (its usage cannot be asked)."""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    preferred_seen = False
    expired: GrokLogin | None = None
    fallback: GrokLogin | None = None
    cursor: GrokLogin | None = None
    for key, value in parsed.items():
        preferred = key == GROK_ISSUER or key.startswith(GROK_ISSUER + "::")
        preferred_seen = preferred_seen or preferred
        login = _grok_entry(value)
        if login is None:
            continue
        if key == GROK_CURSOR_KEY:
            cursor = login
        elif preferred:
            if login.fresh(now_ms):
                return login
            expired = expired or login
        elif fallback is None:
            fallback = login
    chosen = expired or (None if preferred_seen else fallback)
    if chosen is not None:
        return chosen
    if cursor is not None:
        return GrokLogin(
            cursor.token, cursor.user_id, cursor.email, cursor.team_id, cursor.expires_at, True
        )
    return None


def _read(path: Path, limit: int = 1 << 20) -> str | None:
    try:
        if path.stat().st_size > limit:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


class SystemCredentials:
    """The real reader: the agents' own files and, on macOS, Claude's keychain item."""

    def _keychain(self, service: str) -> str | None:
        """The secret of one generic-password item. It comes back on stdout of
        /usr/bin/security and is never part of an argument list."""
        if not profile.keychain_in_use():
            return None
        try:
            done = subprocess.run(
                [profile.SECURITY_BIN, "find-generic-password", "-s", service, "-w"],
                capture_output=True,
                timeout=SECURITY_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode != 0:
            return None
        return done.stdout.decode("utf-8", "replace").strip() or None

    def claude(self, config_dir: Path, *, own: bool) -> ClaudeLogin:
        """`own`: the person's own sign-in (System default), whose keychain item has no suffix.
        An account folder only ever reads the item named after that folder."""
        services = [profile.claude_keychain_service(str(config_dir))]
        if own:
            services.append(profile.CLAUDE_KEYCHAIN_SERVICE)
        keychain = ClaudeLogin(None)
        for service in services:
            raw = self._keychain(service)
            if raw:
                keychain = parse_claude_login(raw, "keychain")
                if keychain.token:
                    break
        now = int(time.time() * 1000)
        expired = keychain.expires_at is not None and keychain.expires_at <= now
        if keychain.token and not expired:
            return keychain
        raw = _read(config_dir / ".credentials.json")
        if raw is None:
            return keychain
        file = parse_claude_login(raw, "credentials-file")
        if keychain.token:
            fresher = (
                bool(file.token)
                and file.expires_at is not None
                and file.expires_at > (keychain.expires_at or 0)
            )
            return file if fresher else keychain
        return file if file.token or not keychain.refreshable else keychain

    def codex(self, home: Path) -> CodexLogin | None:
        raw = _read(home / "auth.json")
        return parse_codex_login(raw) if raw else None

    def grok(self, home: Path) -> GrokLogin | None:
        raw = _read(home / "auth.json")
        return parse_grok_login(raw) if raw else None


class FakeCredentials:
    """For tests: logins by folder, and a count of how often each was asked for."""

    def __init__(self) -> None:
        self.claude_logins: dict[str, ClaudeLogin] = {}
        self.codex_logins: dict[str, CodexLogin] = {}
        self.grok_logins: dict[str, GrokLogin] = {}
        self.reads: list[tuple[str, str]] = []

    def claude(self, config_dir: Path, *, own: bool) -> ClaudeLogin:
        self.reads.append(("claude", str(config_dir)))
        return self.claude_logins.get(str(config_dir), ClaudeLogin(None))

    def codex(self, home: Path) -> CodexLogin | None:
        self.reads.append(("codex", str(home)))
        return self.codex_logins.get(str(home))

    def grok(self, home: Path) -> GrokLogin | None:
        self.reads.append(("grok", str(home)))
        return self.grok_logins.get(str(home))


def sandboxed() -> bool:
    """A throwaway agent home (tests, `PEPO_AGENT_HOME=... pepo`): no provider is called unless
    the test names its own stand-in server."""
    return bool(os.environ.get("PEPO_AGENT_HOME"))

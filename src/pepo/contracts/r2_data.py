"""Contracts v2.15: what round 2 adds to the P5 data lane (docs/11-p5-accounts.html, sections
marked "2차"). Kept apart from p5_data.py so the two rounds read separately; rpc.py merges
R2_DATA_METHODS and R2_DATA_TOPICS exactly as it merges the P5 tables.

- sessions.delete, sessions.subagents: orca's Session History delete and its Claude subagent rows.
- usage.poll-limits, usage.polling, usage.set-polling: usage polling (pepo.usage.polling).
- accounts.set-automatic: automatic account switching, its order and its paused accounts. The
  OpenCode and Devin providers, the read-only sign-ins and the stripped sign-in variables are
  additions to AccountsState (p5_data.py).
- mcp.connect (the bridge), mcp.catalog, mcp.sign-in / sign-in-cancel / sign-out (pepo's own
  OAuth sign-in). Bridge delivery, workspaces and Claude local-scope servers are additions to
  McpServer, McpAddParams, McpUpdateParams and DiscoveredMcpServer (p5_data.py).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .p5_data import (
    AccountProvider,
    AccountsState,
    AutomaticSwitch,
    McpRef,
    McpState,
    Nothing,
    P,
    R,
    RateLimitsState,
    SessionRow,
)

# ------------------------------------------------------------------ sessions


class SessionDeleteParams(P):
    """Delete one past session (orca aiVault.deleteSession). Only the owner; the files go to the
    Trash, Codex and OpenCode 2 delete their own session through their CLI."""

    id: str


class SessionDeleted(R):
    """orca AiVaultDeleteSessionResult (ai-vault-session-deletion.ts:11-15). `reason` is orca's
    rejection code, `message` says it in words."""

    outcome: Literal["deleted", "rejected", "failed"]
    reason: str | None = None
    message: str | None = None
    removed: list[str] = Field(default_factory=list)
    trashed: bool = False  # the files are in the Trash and can be put back from there


class SessionSubagentsParams(P):
    id: str  # the parent session


class SessionSubagent(R):
    """One Claude Task transcript under its parent (orca AiVaultSessionSubagentInfo,
    ai-vault-types.ts:104-112)."""

    agent_id: str
    title: str
    agent_type: str | None = None
    status: Literal["running", "completed", "failed", "stopped"] | None = None
    file_path: str
    model: str | None = None
    message_count: int = 0
    total_tokens: int = 0
    created_at: int | None = None
    updated_at: int | None = None
    modified_at: int


class SessionSubagents(R):
    parent: SessionRow
    subagents: list[SessionSubagent] = Field(default_factory=list)


# ------------------------------------------------------------------ usage polling


class LimitsPollParams(P):
    """Ask the providers for plan usage now (orca's "Refresh usage"). Only the owner: it reads
    each account's own sign-in for the one request (pepo.usage.credentials)."""

    provider: str | None = None  # claude | codex | grok | copilot; None: all of them
    force: bool = True  # ask even when the account was asked a moment ago


class UsagePollingParams(P):
    """orca's "Claude usage polling" switch (claudeOAuthUsageEnabled)."""

    enabled: bool


class UsagePollingState(R):
    claude_enabled: bool = True
    interval_ms: int = 15 * 60 * 1000
    providers: list[str] = Field(default_factory=list)  # the providers pepo asks now
    # False in a sandbox home with no stand-in server: nothing is asked there
    can_ask: bool = True


# ------------------------------------------------------------------ accounts


class AccountAutomaticParams(P):
    """orca's "Switch accounts automatically" (automaticAccountSwitching, off by default), the
    order accounts are tried in (providerAccountOrder) and the accounts left out (pausedAccounts).
    Only the given fields change."""

    enabled: bool | None = None
    provider: AccountProvider | None = None  # for order / paused
    order: list[str] | None = None  # account ids, first tried first
    paused: list[str] | None = None  # account ids automatic switching skips


# ------------------------------------------------------------------ mcp


class McpConnectParams(P):
    """What `pepo mcp connect <server>` asks when an agent starts it. `server` is the server's id
    (what pepo writes into the agents' files) or its name."""

    server: str
    worktree_id: str | None = None  # the workspace the agent runs in (PEPO_WORKTREE_ID)
    agent: str | None = None


class McpConnection(R):
    """orca McpServerConnection (mcp-servers.ts:137-145). It carries a token and secret env: it
    is answered to the bridge only and is never logged or published."""

    on: bool = False
    name: str = ""
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)


class McpCatalogVariable(R):
    key: str
    label: str
    default: str
    choices: list[dict[str, str]] = Field(default_factory=list)  # name, place, value
    placeholder: str = ""
    hint: str = ""


class McpCatalogEntry(R):
    """One well-known server (orca McpServerCatalogEntry, mcp-server-catalog.ts:13-18)."""

    id: str
    name: str
    line: str
    url: str
    sign_in: Literal["browser", "none"]
    category: str
    variable: McpCatalogVariable | None = None
    header_keys: list[str] = Field(default_factory=list)  # a token the person pastes
    added: bool = False  # already in pepo's list


class McpCatalog(R):
    categories: list[str] = Field(default_factory=list)
    entries: list[McpCatalogEntry] = Field(default_factory=list)


class McpSignIn(R):
    """A sign-in pepo started: open `url` in a browser. pepo listens on 127.0.0.1 for the answer
    and publishes mcp.changed when the server is signed in (or the sign-in failed)."""

    server_id: str
    name: str
    url: str
    expires_in_s: int = 300


R2_DATA_METHODS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "sessions.delete": (SessionDeleteParams, SessionDeleted),
    "sessions.subagents": (SessionSubagentsParams, SessionSubagents),
    "usage.poll-limits": (LimitsPollParams, RateLimitsState),
    "usage.polling": (Nothing, UsagePollingState),
    "usage.set-polling": (UsagePollingParams, UsagePollingState),
    "accounts.set-automatic": (AccountAutomaticParams, AccountsState),
    "mcp.connect": (McpConnectParams, McpConnection),
    "mcp.catalog": (Nothing, McpCatalog),
    "mcp.sign-in": (McpRef, McpSignIn),
    "mcp.sign-in-cancel": (McpRef, McpState),
    "mcp.sign-out": (McpRef, McpState),
}

R2_DATA_TOPICS: dict[str, type[BaseModel]] = {
    # pepo switched accounts by itself because the selected one hit its limit, or could not
    "accounts.auto-switched": AutomaticSwitch,
}

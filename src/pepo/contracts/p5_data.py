"""Contracts v2.13: the data half of P5 (docs/11-p5-accounts.html).

Four domains, each a daemon package with its own `rpc.py`:

- usage.*     Stats & Usage: tokens and estimated cost read from the agents' own records, pepo's
              own counters, and the plan usage (rate limit windows) the agents report.
- sessions.*  Agent Session Search: the agents' past sessions, full-text search, transcripts,
              resume.
- accounts.*  AI Provider Accounts: several accounts per provider, one selected; switching moves
              new launches and, by the person's choice, running agents.
- mcp.*       MCP servers: one list, written into each agent's own config in its own format.

Words and shapes follow orca 19f0a42 (the path is next to each model). Nothing here carries a
secret: an account is its folder and its email, an MCP server's env and headers go out as key
names only.

rpc.py adds METHODS and TOPICS from this module, so the models here do not import rpc.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class P(BaseModel):
    """Params: unknown fields are refused (same rule as rpc.P)."""

    model_config = ConfigDict(extra="forbid")


class R(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Nothing(P):
    pass


class Done(R):
    ok: bool = True


# ------------------------------------------------------------------ usage

# orca: src/shared/agent-usage/analytics/claude-usage-types.ts:1-3 ('orca' | 'all' there)
UsageScope = Literal["pepo", "all"]
UsageRange = Literal["7d", "30d", "90d", "all"]
# orca StatsPane.tsx:70 UsageTab: overview, claude, codex, opencode (muse and grok are not pepo
# agents, docs/11 section 2)
# v2.15: "muse" (orca's Muse usage pane; Muse gives no prices, so its cost stays unpriced)
UsageProvider = Literal["claude", "codex", "opencode", "muse"]
USAGE_PROVIDERS: tuple[str, ...] = ("claude", "codex", "opencode", "muse")


class UsageScanState(R):
    """orca ClaudeUsageScanState (claude-usage-types.ts:5-12)."""

    provider: str
    enabled: bool = False
    scanning: bool = False
    last_scan_started_at: int | None = None
    last_scan_completed_at: int | None = None
    last_scan_error: str | None = None
    has_data: bool = False
    files: int = 0


class UsageTotals(R):
    """Token sums. cache_read is Claude's cache read and Codex's cached input; cache_write is
    Claude only; reasoning is Codex only (part of output there)."""

    sessions: int = 0
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float | None = None
    # a model with no price was seen, so its tokens are missing from estimated_cost_usd
    has_unpriced_models: bool = False


class UsageSummary(UsageTotals):
    provider: str  # a provider id or "all"
    scope: UsageScope = "all"
    range: UsageRange = "30d"
    cache_reuse_rate: float | None = None
    top_model: str | None = None
    top_project: str | None = None
    active_days: int = 0


class UsageDailyPoint(R):
    day: str  # YYYY-MM-DD, local time
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0


class UsageBreakdownRow(UsageTotals):
    key: str
    label: str
    provider: str | None = None


class UsageSessionRow(R):
    """orca ClaudeUsageSessionRow (claude-usage-types.ts:52-64)."""

    provider: str
    session_id: str
    last_active_at: int
    duration_minutes: int = 0
    project_label: str = ""
    model: str | None = None
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0


class UsageQuery(P):
    provider: Literal["all", "claude", "codex", "opencode", "muse"] = "all"
    scope: UsageScope = "all"
    range: UsageRange = "30d"
    project_id: str | None = None  # only sessions under this pepo project
    sessions: int = Field(default=10, ge=0, le=200)  # recent sessions to return


class UsageSnapshot(R):
    scan: list[UsageScanState] = Field(default_factory=list)
    summary: UsageSummary
    providers: list[UsageSummary] = Field(default_factory=list)  # one per provider with data
    daily: list[UsageDailyPoint] = Field(default_factory=list)
    models: list[UsageBreakdownRow] = Field(default_factory=list)
    projects: list[UsageBreakdownRow] = Field(default_factory=list)
    recent_sessions: list[UsageSessionRow] = Field(default_factory=list)


class UsageRefreshParams(P):
    provider: Literal["all", "claude", "codex", "opencode", "muse"] = "all"
    force: bool = False  # read every file again, not only what changed


class UsageEnableParams(P):
    """orca's "Enable Claude" / "Enable Codex" switch (scanState.enabled). The owner's call."""

    provider: UsageProvider
    enabled: bool


class UsageScanStates(R):
    scan: list[UsageScanState] = Field(default_factory=list)


class StatsSummary(R):
    """pepo's own counters (orca StatsAggregates, src/main/stats/types.ts:15-23)."""

    total_agents_spawned: int = 0
    total_agent_time_ms: int = 0
    total_prs_created: int = 0
    first_event_at: int | None = None


class RateLimitWindow(R):
    """orca RateLimitWindow (src/shared/agent-usage/rate-limits/rate-limit-types.ts:4-13)."""

    name: str  # "session" (5 hours) | "weekly" | the provider's own word
    used_percent: float
    window_minutes: int | None = None
    resets_at: int | None = None  # ms


class ProviderLimits(R):
    provider: str
    account_id: str | None = None  # None = System default
    account_label: str | None = None
    plan: str | None = None
    windows: list[RateLimitWindow] = Field(default_factory=list)
    updated_at: int | None = None
    # "live-session": an agent's own report (Claude's status line, a Codex session record).
    # v2.15 "usage-api": asked from the provider with the account's own sign-in (usage polling)
    source: Literal["live-session", "usage-api"] = "live-session"
    active: bool = True  # the account new launches use
    # v2.15: why the last usage poll of this account gave no reading (never a secret)
    error: str | None = None
    checked_at: int | None = None


class RateLimitsState(R):
    limits: list[ProviderLimits] = Field(default_factory=list)


class LimitsReportParams(P):
    """An agent's own report of its plan usage. Claude: the status line JSON it hands every
    status line command (`rate_limits.five_hour` / `seven_day`); orca reads the same payload
    (src/shared/agent-usage/rate-limits/claude-statusline-rate-limits.ts:66-104)."""

    provider: Literal["claude"] = "claude"
    config_dir: str | None = None  # CLAUDE_CONFIG_DIR of the reporting session
    payload: dict[str, Any] = Field(default_factory=dict)


class UsageUpdatedEvent(R):
    kind: Literal["scan", "limits", "stats"]
    provider: str | None = None
    limits: list[ProviderLimits] | None = None  # with kind "limits": the plan usage as it is now


# ------------------------------------------------------------------ sessions

# orca: src/shared/ai-vault/contracts/ai-vault-types.ts:60-64
SessionScope = Literal["workspace", "project", "all"]
SessionSort = Literal["updated", "created"]
SessionSearchSort = Literal["relevance", "newest"]
# v2.15: every agent orca's Session History reads, with orca's labels and order
# (tmp/orca/src/shared/ai-vault/contracts/ai-vault-types.ts:6-33,66-93). pepo.sessions.sources
# holds where each keeps its sessions and how they are read.
SESSION_AGENT_LABELS: dict[str, str] = {
    "claude": "Claude",
    "codebuddy": "CodeBuddy",
    "qoder": "Qoder",
    "codex": "Codex",
    "hermes": "Hermes",
    "pi": "Pi",
    "omp": "OMP",
    "prime-agent": "Prime Agent",
    "cursor": "Cursor",
    "gemini": "Gemini",
    "antigravity": "Antigravity",
    "rovo": "Rovo Dev",
    "copilot": "GitHub Copilot",
    "opencode": "OpenCode",
    "opencode2": "OpenCode 2",
    "zcode": "ZCode",
    "grok": "Grok",
    "openclaw": "OpenClaw",
    "devin": "Devin",
    "droid": "Droid",
    "cline": "Cline",
    "kimi": "Kimi",
    "muse": "Muse",
    "jcode": "Jcode",
    "kiro": "Kiro",
    "dsh": "DeepSeek Harness",
}
SESSION_AGENTS: tuple[str, ...] = tuple(SESSION_AGENT_LABELS)


class SessionRow(R):
    """One past agent session (orca AiVaultSession, ai-vault-types.ts:118-170)."""

    id: str  # "<agent>:<session id>"
    agent: str
    session_id: str
    title: str
    title_kind: Literal["named", "fallback"] = "fallback"
    cwd: str | None = None
    branch: str | None = None
    model: str | None = None
    file_path: str
    created_at: int | None = None
    updated_at: int | None = None
    modified_at: int
    message_count: int = 0
    total_tokens: int = 0
    resume_command: str = ""
    # the pepo worktree whose folder is this session's cwd, when there is one
    worktree_id: str | None = None
    project_id: str | None = None
    project_label: str | None = None
    # v2.15 (contracts/r2_data.py): whether sessions.delete takes this session (orca's list of
    # deletable agents), and how many Claude subagent transcripts it has (sessions.subagents)
    can_delete: bool = False
    can_resume: bool = True
    subagents: int = 0


class SessionIndexStatus(R):
    """orca AiVaultSearchStatus (ai-vault-search-contract.ts). `enabled` is the search switch;
    the list of sessions works either way."""

    enabled: bool = False
    history_days: int | None = None
    scanning: bool = False
    sessions: int = 0
    indexed_sessions: int = 0
    indexed_messages: int = 0
    last_scan_at: int | None = None
    last_error: str | None = None
    size_bytes: int = 0


class SessionListParams(P):
    scope: SessionScope = "all"
    worktree_id: str | None = None  # for scope "workspace"
    project_id: str | None = None  # for scope "project"
    agent: str | None = None
    sort: SessionSort = "updated"
    # typed text narrows by title, folder and branch; `repo:` and `path:` as in sessions.search
    query: str | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    refresh: bool = False  # look for new and changed sessions first


class SessionList(R):
    sessions: list[SessionRow] = Field(default_factory=list)
    total: int = 0
    # v2.15: the agents that have a session in this scope, in orca's order (the agent filter)
    agents: list[str] = Field(default_factory=list)
    status: SessionIndexStatus = Field(default_factory=SessionIndexStatus)


class SessionSearchParams(P):
    """Free text is matched in what the person and the agent wrote (tool output is not indexed,
    as in orca: ai-vault-search-types.ts:12-16). `repo:name` and `path:text` narrow by the
    session's project and folder (ai-vault-search-query-operators.ts)."""

    query: str
    scope: SessionScope = "all"
    worktree_id: str | None = None
    project_id: str | None = None
    agent: str | None = None
    sort: SessionSearchSort = "relevance"
    limit: int = Field(default=30, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class SessionHit(R):
    session: SessionRow
    snippet: str | None = None  # the matching text, the match between « and »
    role: str | None = None
    message_index: int | None = None
    timestamp: int | None = None
    matches: int = 1  # matching messages in this session


class SessionSearchResult(R):
    hits: list[SessionHit] = Field(default_factory=list)
    total: int = 0
    status: SessionIndexStatus = Field(default_factory=SessionIndexStatus)


class SessionShowParams(P):
    id: str
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=200, ge=1, le=2000)
    tools: bool = False  # include tool calls and their results
    # v2.15: read one of the session's Claude subagent transcripts (sessions.subagents) instead
    subagent: str | None = None


class SessionMessage(R):
    index: int
    role: Literal["user", "assistant", "system", "tool", "unknown"]
    text: str
    timestamp: int | None = None


class SessionTranscript(R):
    session: SessionRow
    messages: list[SessionMessage] = Field(default_factory=list)
    total: int = 0


class SessionResumeParams(P):
    id: str
    # where to resume; default: the pepo worktree whose folder is the session's own
    worktree_id: str | None = None


class SessionResumed(R):
    worktree_id: str
    agent_session_id: str | None = None  # None: the agent runs in a plain terminal
    terminal_id: str | None = None
    command: str


class SessionRef(P):
    id: str


class SessionSearchSetParams(P):
    """orca AiVaultSetSearchEnabledParams: the search switch and how far back it reads."""

    enabled: bool | None = None
    history_days: int | None = Field(default=None, ge=1, le=3650)
    all_history: bool = False  # True: every session, whatever history_days was


class SessionIndexEvent(R):
    status: SessionIndexStatus


# ------------------------------------------------------------------ accounts

# v2.15: OpenCode and Devin, orca's "managed data accounts" (pepo.accounts.providers)
AccountProvider = Literal["claude", "codex", "opencode", "devin"]
ACCOUNT_PROVIDERS: tuple[str, ...] = ("claude", "codex", "opencode", "devin")
# orca: src/shared/agent-accounts/claude/claude-account-switch-settings.ts:1
SwitchPolicy = Literal["ask", "restart", "keep"]


class Account(R):
    """One signed-in account pepo keeps a folder for (orca ClaudeManagedAccountSummary /
    CodexManagedAccountSummary, src/shared/agent-accounts/managed-account-types.ts)."""

    id: str
    provider: str
    label: str  # the name the person gave it, else its email
    display_name: str | None = None
    email: str | None = None
    organization: str | None = None
    plan: str | None = None
    home: str  # the folder the agent runs with (CLAUDE_CONFIG_DIR / CODEX_HOME)
    needs_sign_in: bool = False
    created_at: int = 0
    last_authenticated_at: int | None = None


class SystemDefault(R):
    """The person's own sign-in, which pepo never changes."""

    home: str
    email: str | None = None
    organization: str | None = None
    plan: str | None = None


class ProviderAccounts(R):
    provider: str
    name: str
    accounts: list[Account] = Field(default_factory=list)
    active_account_id: str | None = None  # None = System default
    system_default: SystemDefault
    # sign-in variables set in pepo's own environment (names only): the agent uses them before
    # any account, so a switch would not take effect while they are set
    env_overrides: list[str] = Field(default_factory=list)
    # v2.15: the same variables when a managed account is selected: pepo takes them out of the
    # launch (orca stripAuthEnv), so the account is what the agent signs in with
    stripped_env: list[str] = Field(default_factory=list)
    # v2.15, automatic switching: accounts the person paused, and accounts that hit a limit
    # (account id, "" for System default -> when its limit resets, ms)
    paused: list[str] = Field(default_factory=list)
    cooling_down: dict[str, int] = Field(default_factory=dict)


class LocalSignIn(R):
    """v2.15: a sign-in pepo only reads, to say who is signed in on this computer (orca's Grok,
    Cursor, Copilot and Gemini sections of the Accounts page). Never a token."""

    provider: str
    name: str
    signed_in: bool = False
    who: str | None = None
    detail: str | None = None  # where pepo read it
    usage: bool = False  # pepo can ask this provider for plan usage
    error: str | None = None


class AutomaticSwitch(R):
    """v2.15: the last automatic account switch, or why none was made."""

    provider: str
    at: int
    from_label: str = ""
    to_label: str | None = None  # None: no switch
    reason: str | None = None  # why not: no-other-account | cooling-down | not-signed-in | paused


class AccountsState(R):
    providers: list[ProviderAccounts] = Field(default_factory=list)
    switch_policy: SwitchPolicy = "ask"
    # v2.15
    automatic_switching: bool = False
    local_sign_ins: list[LocalSignIn] = Field(default_factory=list)
    last_automatic_switch: AutomaticSwitch | None = None


class AccountProviderRef(P):
    provider: AccountProvider


class AccountRef(P):
    provider: AccountProvider
    account_id: str


class AccountAddParams(P):
    provider: AccountProvider
    account_id: str | None = None  # sign in again to this account


class AccountSignIn(R):
    """How to sign in: run `argv` with `env` in a terminal, then call accounts.finish. pepo makes
    the folder; the agent's own login command writes the sign-in into it."""

    provider: str
    account_id: str
    home: str
    argv: list[str]
    env: dict[str, str] = Field(default_factory=dict)


class AccountRenameParams(P):
    provider: AccountProvider
    account_id: str
    name: str | None = None  # None or "": back to the email


class AccountSelectParams(P):
    provider: AccountProvider
    account_id: str | None = None  # None = System default
    # what to do with agents still running on another account: "policy" follows the setting
    running: Literal["policy", "restart", "idle", "keep"] = "policy"


class AccountSession(R):
    """A running agent and the account it started with (orca AccountSwitchPromptSessions,
    src/renderer/src/lib/provider-accounts/account-switch-prompt.ts:28-34)."""

    agent_session_id: str
    worktree_id: str | None = None
    title: str = ""
    account_id: str | None = None
    account_label: str = ""
    busy: bool = False
    can_restart: bool = True
    # why it cannot move: "no-session" | "unknown-account" | "worker"
    reason: str | None = None


class AccountSwitchResult(R):
    state: AccountsState
    provider: str
    account_id: str | None = None
    account_label: str = ""
    restarted: list[str] = Field(default_factory=list)  # agent session ids started anew
    held: list[AccountSession] = Field(default_factory=list)  # still on another account
    moved_chats: int = 0  # chats that go on with the new account at their next message


class AccountSessionsParams(P):
    provider: AccountProvider


class AccountSessions(R):
    sessions: list[AccountSession] = Field(default_factory=list)  # not on the selected account


class AccountRestartParams(P):
    provider: AccountProvider
    agent_session_ids: list[str] | None = None  # None: every session that can move


class AccountsChangedEvent(R):
    provider: str


# ------------------------------------------------------------------ mcp

# orca: src/main/mcp-servers/agent-configs/agent-mcp-config-locations.ts:11-23
MCP_AGENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "opencode",
    "gemini",
    "copilot",
    "pi",
    "grok",
    "cursor",
    "droid",
    "amp",
    "antigravity",
)
McpScope = Literal["user", "project"]


class McpAgent(R):
    id: str
    name: str
    user_file: str
    project_file: str | None = None  # relative to a project folder; None: no project scope
    format: Literal["json", "toml"]
    present: bool = False  # its user config exists on this computer


class McpWorkspaces(R):
    """v2.15: where a server is on (orca McpServerWorkspaces, mcp-servers.ts:24-45): a project in
    `on` has it, one in `off` does not, any other follows `later`. "All workspaces" is the
    default. Keys are pepo project ids: a choice holds for every worktree of the project."""

    later: bool = True
    on: list[str] = Field(default_factory=list)
    off: list[str] = Field(default_factory=list)


class McpServer(R):
    """A server in pepo's list (orca McpServer, src/shared/mcp-servers/mcp-servers.ts:115-135)."""

    id: str
    name: str
    transport: Literal["http", "command"]
    detail: str  # the URL, or the command line that starts it
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env_keys: list[str] = Field(default_factory=list)  # names only, values stay in the daemon
    url: str | None = None
    header_keys: list[str] = Field(default_factory=list)
    scope: McpScope = "user"
    project_id: str | None = None
    enabled: bool = True
    agents_off: list[str] = Field(default_factory=list)  # on for every other agent
    # per agent: "written" | "off" | "no-project-file" | "name-taken" | "unreadable" | "missing"
    status: dict[str, str] = Field(default_factory=dict)
    created_at: int = 0
    updated_at: int = 0
    # v2.15. bridge: the agents' files name `pepo mcp connect <id>` and the definition (with its
    # env, headers and pepo's sign-in) stays with pepo. workspaces apply to a bridged server.
    bridge: bool = False
    workspaces: McpWorkspaces = Field(default_factory=McpWorkspaces)
    # present on a server pepo signs in to itself (OAuth): signed-in | signed-out | signing-in
    sign_in: str | None = None
    catalog: str | None = None  # the catalog entry it was added from


class DiscoveredMcpServer(R):
    """A server found in an agent's own config that pepo did not write (orca DiscoveredMcpServer,
    mcp-servers.ts:147-168)."""

    key: str
    name: str
    transport: Literal["http", "command"]
    detail: str
    agents: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    scope: McpScope = "user"
    project_id: str | None = None
    disabled: bool = False
    # False: pepo cannot carry it over exactly (a key it would drop, a value the agent fills in)
    importable: bool = True
    # v2.15: for a Claude local-scope server, the folders it is limited to (orca projectNames)
    project_names: list[str] = Field(default_factory=list)


class McpState(R):
    servers: list[McpServer] = Field(default_factory=list)
    discovered: list[DiscoveredMcpServer] = Field(default_factory=list)
    agents: list[McpAgent] = Field(default_factory=list)


class McpListParams(P):
    project_id: str | None = None  # also look in this project's own files


class McpAddParams(P):
    name: str
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    scope: McpScope = "user"
    project_id: str | None = None
    agents: list[str] | None = None  # None: every agent
    # v2.15: deliver through `pepo mcp connect` (None: yes for a server pepo signs in to)
    bridge: bool | None = None
    catalog: str | None = None  # add this catalog entry (mcp.catalog); name and url come from it
    variable: str | None = None  # the value of the entry's blank (a site, a host)


class McpUpdateParams(P):
    id: str
    name: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    enabled: bool | None = None
    agents_off: list[str] | None = None
    project_id: str | None = None  # for McpState.discovered
    # v2.15
    bridge: bool | None = None
    workspaces: McpWorkspaces | None = None


class McpRef(P):
    id: str
    project_id: str | None = None  # for McpState.discovered


class McpImportParams(P):
    """Take a server an agent already has into pepo's list (orca mcpServers.move / copy):
    "move" also takes it out of the agents' own configs it came from, where pepo can."""

    key: str
    mode: Literal["copy", "move"] = "copy"
    project_id: str | None = None


class McpChangedEvent(R):
    reason: str = "changed"


# ------------------------------------------------------------------ registry (merged by rpc.py)

P5_DATA_METHODS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "usage.summary": (UsageQuery, UsageSnapshot),
    "usage.refresh": (UsageRefreshParams, UsageScanStates),
    "usage.set-enabled": (UsageEnableParams, UsageScanStates),
    "usage.stats": (Nothing, StatsSummary),
    "usage.limits": (Nothing, RateLimitsState),
    "usage.report-limits": (LimitsReportParams, Done),
    "sessions.list": (SessionListParams, SessionList),
    "sessions.search": (SessionSearchParams, SessionSearchResult),
    "sessions.show": (SessionShowParams, SessionTranscript),
    "sessions.resume": (SessionResumeParams, SessionResumed),
    "sessions.status": (Nothing, SessionIndexStatus),
    "sessions.set-search": (SessionSearchSetParams, SessionIndexStatus),
    "sessions.reindex": (Nothing, SessionIndexStatus),
    "sessions.clear-index": (Nothing, SessionIndexStatus),
    "accounts.list": (Nothing, AccountsState),
    "accounts.add": (AccountAddParams, AccountSignIn),
    "accounts.finish": (AccountRef, AccountsState),
    "accounts.cancel": (AccountRef, Done),
    "accounts.select": (AccountSelectParams, AccountSwitchResult),
    "accounts.remove": (AccountRef, AccountsState),
    "accounts.rename": (AccountRenameParams, AccountsState),
    "accounts.sessions": (AccountSessionsParams, AccountSessions),
    "accounts.restart-sessions": (AccountRestartParams, AccountSwitchResult),
    "mcp.list": (McpListParams, McpState),
    "mcp.add": (McpAddParams, McpState),
    "mcp.update": (McpUpdateParams, McpState),
    "mcp.remove": (McpRef, McpState),
    "mcp.import": (McpImportParams, McpState),
    "mcp.sync": (McpListParams, McpState),
}

P5_DATA_TOPICS: dict[str, type[BaseModel]] = {
    "usage.updated": UsageUpdatedEvent,
    "sessions.index": SessionIndexEvent,
    "accounts.changed": AccountsChangedEvent,
    "mcp.changed": McpChangedEvent,
}

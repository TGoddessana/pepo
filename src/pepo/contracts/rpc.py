"""JSON-RPC 2.0 over a Unix socket (docs/06 section 4).

Wire
- Socket: PepoPaths.socket (mode 0600). One JSON object per line, UTF-8 (NDJSON).
- Request:  {"jsonrpc":"2.0","id":1,"method":"worktree.create","params":{...}}
- Response: {"jsonrpc":"2.0","id":1,"result":{...}} or {"jsonrpc":"2.0","id":1,"error":{code,message,data}}
- Push:     {"jsonrpc":"2.0","method":"event","params":{"topic":"agent.status","seq":12,"data":{...}}}
  after system.subscribe. seq is daemon-wide and increasing.
- The first call on a connection should be system.hello; without it the caller is the owner
  (the socket is 0600, so only the user can connect). A hello with caller+token binds the caller
  identity used by bot.* and orchestration.* writes (orca: src/shared/bots/bot-items.ts:60).

terminal.attach switches the connection to binary frames after its response line:
  frame = 1 byte type + 4 byte big-endian length + payload
  client -> daemon: b"d" input bytes, b"r" JSON {"cols","rows"}, b"x" detach (empty),
                    b"h" JSON {"before": seq|null, "limit"} (scrollback request, readonly too)
  daemon -> client: b"d" output bytes, b"x" JSON {"exit_code"} (terminal exited),
                    b"h" JSON {"start","lines","first","total","limit","clears"} (the answer)
Scrollback: lines that leave the top of the main screen (scroll region at the top row; never the
alt screen) are kept by the daemon, numbered from 0 (`seq`; `total` = lines counted so far, the
newest kept is total-1, the oldest kept is `first`; at most `limit` kept, orca's default 5000).
Each line is plain text with SGR only (pen starts at default per line). `before` null = the
newest lines; `lines` covers seq start .. start+len-1, at most frames.HISTORY_PAGE_MAX. The
answer is queued after the output already sent, so a client that counts lines leaving its own
copy of the screen maps its count to `total` exactly. ED 3 (`CSI 3 J`) erases the kept lines and
bumps `clears`. Kept across a daemon restart with the saved screen; rebuilt from the raw log tail
after a crash, as far as it reaches.
On attach (P0 S1, spikes/s1/REPORT.md), with redraw="auto":
  1. the response line,
  2. one b"d" frame = the snapshot: sync-update on, main buffer, alt-screen switch + alt buffer when
     active, SGR pen, cursor, then the input modes the app had turned on (DEC 1/7/12/1000-1006/
     1015/2004, modifyOtherKeys `>4;N m`, kitty keyboard push stack, cursor visibility). Replaying
     the input modes is required: SIGWINCH alone leaves Shift+Enter and Ctrl+] broken,
  3. the client is registered in the same synchronous step (no byte lost or doubled),
  4. the PTY is resized to the client size; if unchanged, nudged rows-1 and back so the app
     repaints (skipped when other clients are attached).
Terminal queries (DA1/DA2, CPR, XTVERSION, DECRQM, OSC 10/11, `CSI ? u`): the daemon answers them
from its own vt state and strips them from what it sends to clients, so a client (`pepo attach` or the
pyte widget) never answers and the app never gets two replies (decision after P0 S1 + S3).
Size rule: the most recent attach or resize wins; when that client leaves, the most recent
remaining client's size applies. The client must reset the pane's terminal modes when it exits
(including SIGHUP/SIGTERM, e.g. a closed terminal window or tmux kill-pane). Under extended keys Ctrl+] arrives
as ESC[93;5u or ESC[27;5;93~ as well as 0x1d.

Each method below has a params model and a result model. Handlers live in each domain package's
`rpc.py` (see pepo/contracts/runtime.py). Method names are stable; add fields, never rename.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .automations import Automation, AutomationRun, EventTrigger
from .connectors import (
    AccessRequest,
    ConnectorConfig,
    ConnectorStatus,
    ExternalThread,
    OutboxEntry,
    Suggestion,
)
from .models import (
    ActivityEntry,
    AgentMode,
    AgentSession,
    ApprovalDecision,
    Bot,
    BotActivityEntry,
    BotChat,
    BotGroup,
    BotGroupMessage,
    BotItem,
    BotItemEvent,
    BotMember,
    BotOverview,
    ChatEvent,
    ChatSession,
    DecisionGate,
    Dispatch,
    LayoutState,
    LayoutValue,
    Message,
    NeedsYouEntry,
    PermissionDecision,
    PermissionMode,
    Project,
    Question,
    Run,
    Skill,
    Task,
    Terminal,
    WorkerApproval,
    WorkerOutputEntry,
    WorkerView,
    Worktree,
)
from .p5_data import P5_DATA_METHODS, P5_DATA_TOPICS, SwitchPolicy
from .r2_data import R2_DATA_METHODS, R2_DATA_TOPICS
from .status import (
    GroupReplyMode,
    ItemLinkKind,
    ItemStatus,
    Liveness,
    MessagePriority,
    MessageType,
    TaskStatus,
    TerminalState,
    WorkerState,
)

CONTRACT_VERSION = "2.15.0"

# Frame types for terminal.attach
from .frames import FRAME_DATA, FRAME_EXIT, FRAME_RESIZE  # noqa: E402,F401  (re-export)


class P(BaseModel):
    """Params/result base: unknown fields are refused on params, so typos fail loudly."""

    model_config = ConfigDict(extra="forbid")


class R(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Empty(P):
    pass


class Ok(R):
    ok: bool = True


# ------------------------------------------------------------------ errors


class ErrorCode:
    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL = -32603
    # pepo
    NOT_FOUND = 1001
    CONFLICT = 1002  # exists already, version mismatch (item_changed)
    REFUSED = 1003  # policy: who-can-ask, closed item, paused bot, not owner
    UNAVAILABLE = 1004  # agent binary missing, git failed, tmux absent
    BAD_STATE = 1005  # transition not allowed
    WORKSPACE_FAILED = 1006
    GENERATION_CANCELLED = 1007


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data:
            out["data"] = self.data
        return out


# ------------------------------------------------------------------ system


Caller = str  # "owner" | "terminal:<id>" | "chat:<id>" | "bot-chat:<id>"


class HelloParams(P):
    client: Literal["tui", "cli", "attach", "hook", "agent", "test"]
    version: str | None = None
    caller: Caller | None = None
    token: str | None = None


class HelloResult(R):
    daemon_version: str
    contract_version: str
    pid: int
    caller: Caller


class StatusResult(R):
    pid: int
    uptime_ms: int
    projects: int
    terminals_running: int
    agents_working: int
    needs_you: int


class SubscribeParams(P):
    topics: list[str]  # see TOPICS; "*" for all


# ------------------------------------------------------------------ project / worktree


class ProjectAddParams(P):
    path: str
    name: str | None = None


class ProjectRef(P):
    project_id: str


class ProjectList(R):
    projects: list[Project]


class WorktreeCreateParams(P):
    project_id: str
    name: str  # also the default branch name
    branch: str | None = None  # default: name
    base: str | None = None  # default: project default_base or current HEAD
    comment: str | None = None
    # run the setup hook; v2.9: None = the project's "When to run" for a start nobody is asked
    # about (run only when run-by-default; orca automation-setup-decision.ts:4-11)
    run_setup: bool | None = None


class HookOutcome(R):
    """Result of an orca.yaml / pepo.yaml hook run (lane B, workspace/hooks.py)."""

    hook: str  # "setup" | "archive"
    status: Literal["ok", "failed", "timeout", "skipped", "none", "running"]
    file: str | None = None
    exit_code: int | None = None
    log_path: str | None = None
    started_at: int | None = None
    duration_ms: int | None = None
    output_tail: str | None = None
    error: str | None = None


class WorktreeCreated(Worktree):
    setup: HookOutcome | None = (
        None  # setup runs in the background: "running" here, final via event
    )
    # v2.11: {"status": "updated"|"nothing_to_do"|"skipped_not_fast_forward"|"skipped_error"}
    # when "Keep local main up to date" ran for this workspace's base
    base_refresh: dict[str, Any] | None = None


class WorktreeRemoved(Ok):
    archive: HookOutcome | None = None
    branch_deleted: bool | None = None
    branch_note: str | None = None


class WorkspaceRequest(P):
    worktree_id: str
    action: str = Field(min_length=1, max_length=64)
    data: dict[str, Any] = Field(default_factory=dict)


class SourceRequest(WorkspaceRequest):
    action: Literal[
        "status",
        "diff",
        "notes",
        "note_add",
        "note_edit",
        "note_delete",
        "send",
        "stage",
        "unstage",
        "discard",
        "discard_preview",
        "resolve",
        "remove",
        "remotes",
        "commit",
        "generate",
        "cancel",
        "fetch",
        "pull",
        "push",
        "publish",
        # v2.11 (docs/09): orca's remaining sync rows, paused operations, branch helpers
        "fast_forward",
        "sync",
        "force_push",
        "rebase_base",
        "refresh_base",
        "op_continue",
        "op_abort",
        "rename_branch",
    ]


class ReviewRequest(WorkspaceRequest):
    action: Literal[
        "view",
        "summary",
        "generate",
        "cancel",
        "create",
        "threads",
        "diff",
        "checks",
        "logs",
        "rerun",
        "failed",
        "fix",
        "comment",
        "request",
        "inline",
        "reply",
        "approve",
        "edit",
        "reviewer",
        "unrequest",
        "disable",
        "close",
        "reopen",
        "ready",
        "draft",
        "merge",
        "squash",
        "rebase",
        # v2.11 (docs/09): the rest of orca's PR page
        "files",
        "viewed",
        "issue",
        "link_issue",
        "labels",
        "label",
        "assignees",
        "assign",
        "react",
        "resolve",
        "unresolve",
        "push_target",
        "mentions",  # v2.14: who a comment can @mention
    ]


class LocalRequest(WorkspaceRequest):
    action: Literal[
        "ports",
        "tree",
        "open",
        "mkdir",
        "touch",
        "rename",
        "delete",
        "terminate",
        # v2.11 (docs/09): combined search, trash with undo
        "search",
        "trash",
        "restore",
        "trashed",
    ]


class BoardRequest(P):
    """v2.11: `lane` is any configured status id (custom columns), `ids` carries a multi-card
    selection, `force` the protected workspaces the person confirmed by name."""

    action: Literal[
        "list",
        "scan",
        "move",
        "pin",
        "raise",
        "remove",
        # v2.11 (docs/09)
        "columns",
        "column_add",
        "column_rename",
        "column_remove",
        "column_move",
        "column_icon",  # v2.14
        "link",
        "sync",
        "dismiss",
        "undismiss",
        "archive",
        "unarchive",
        "archived",
        "run",
        "report",
        "preview",
    ]
    worktree_id: str | None = None
    lane: str | None = Field(default=None, max_length=64)
    confirmed: dict[str, str] = Field(default_factory=dict)
    manual: bool = False
    ids: list[str] = Field(default_factory=list, max_length=500)
    force: dict[str, str] = Field(default_factory=dict)  # worktree id -> its name, typed back
    label: str | None = Field(default=None, max_length=64)
    position: int | None = None
    issue: str | None = Field(default=None, max_length=64)  # Linear identifier, "" unlinks
    pinned: bool | None = None
    filters: dict[str, Any] = Field(default_factory=dict)
    project_id: str | None = None
    policy: dict[str, Any] | None = None


class AssistRequest(P):
    """v2.11 workspace.assist: what can write commit messages, PR text and branch names, and
    which models each one offers (orca CommitMessageAgentCapability,
    tmp/orca/src/shared/source-control/ai/generation/commit-message-agent-spec.ts:109-115)."""

    action: Literal["agents", "models"]
    agent: str | None = None
    refresh: bool = False


class WorkspaceResult(R):
    model_config = ConfigDict(extra="allow")


class WorkspaceEvent(R):
    worktree_id: str
    domain: str
    action: str


class WorktreeListParams(P):
    project_id: str | None = None
    include_archived: bool = False


class WorktreeList(R):
    worktrees: list[Worktree]


class WorktreeRemoveParams(P):
    worktree_id: str
    force: bool = False  # also skips a failed archive hook (orca: --allow-failed-archive-hook)
    delete_branch: bool = False


# ------------------------------------------------------------------ terminal


class TerminalCreateParams(P):
    worktree_id: str | None = None
    cwd: str | None = None  # default: worktree path, else $HOME
    argv: list[str] | None = None  # default: $SHELL -l
    title: str | None = None
    cols: int = 120
    rows: int = 36
    env: dict[str, str] = Field(default_factory=dict)


class TerminalRef(P):
    terminal_id: str


class TerminalListParams(P):
    worktree_id: str | None = None
    include_exited: bool = False


class TerminalList(R):
    terminals: list[Terminal]


class TerminalSendParams(P):
    terminal_id: str
    text: str  # sent as-is; add "\r" to press Enter


class TerminalResizeParams(P):
    terminal_id: str
    cols: int
    rows: int


class TerminalSnapshot(R):
    terminal_id: str
    cols: int
    rows: int
    lines: list[str]  # plain text screen
    # exactly the attach redraw bytes (see module docstring): screen, then the sequences that turn
    # the modes below back on, so a client fed only `ansi` ends in the same state (P0 S1, S3)
    ansi: str | None = None
    cursor: tuple[int, int] = (0, 0)  # (x, y)
    alt_screen: bool = False
    cursor_visible: bool = True
    modes: list[int] = Field(
        default_factory=list
    )  # DEC private modes on: 1, 7, 12, 1000-1006, 2004, 1004 ...
    kitty_flags: int = 0  # top of the kitty keyboard push stack
    modify_other_keys: int = 0  # `CSI > 4 ; N m`
    title: str | None = None


class TerminalAttachParams(P):
    terminal_id: str
    cols: int
    rows: int
    redraw: Literal["auto", "snapshot", "winch", "none"] = "auto"
    readonly: bool = False


# ------------------------------------------------------------------ agent


class AgentLaunchParams(P):
    worktree_id: str
    agent: str = "claude"
    prompt: str | None = None
    mode: AgentMode = "terminal"
    model: str | None = None
    permission_mode: PermissionMode | None = None
    parent_session_id: str | None = None


class AgentListParams(P):
    worktree_id: str | None = None
    include_ended: bool = False


class AgentList(R):
    agents: list[AgentSession]


class AgentRef(P):
    agent_session_id: str


# ------------------------------------------------------------------ hook


class HookIngestParams(P):
    source: str  # "claude" | "fake" | v2.12: any pepo.agents.hook_specs target
    terminal_id: str | None = None
    agent_session_id: str | None = None
    # raw hook payload. "hook_event_name" is required for Claude; for the other agents `pepo
    # hook <agent> <Event>` fills it in when the agent's own payload has none (v2.12)
    event: dict[str, Any]


class HookIngestResult(R):
    ok: bool = True
    state: str | None = None
    # v2.8: what `pepo hook` prints for the agent (Claude's hookSpecificOutput), e.g. the answer to
    # a PermissionRequest. None: print nothing, the agent goes on as it would without pepo.
    response: dict[str, Any] | None = None


# ------------------------------------------------------------------ chat (structured sessions)


class ChatStartParams(P):
    cwd: str
    agent: str = "claude"
    title: str | None = None
    model: str | None = None
    permission_mode: PermissionMode = "default"
    system_prompt: str | None = None  # appended to the agent's own
    prompt: str | None = None  # first turn
    resume: str | None = None  # provider session id


class ChatRef(P):
    chat_id: str


class ChatSendParams(P):
    chat_id: str
    text: str
    author: str | None = None  # "owner" or "Maya via Slack"


class ChatHistoryParams(P):
    chat_id: str
    after_seq: int = 0
    limit: int = 500


class ChatHistory(R):
    chat: ChatSession
    events: list[ChatEvent]


class PermissionRespondParams(P):
    chat_id: str
    request_id: str
    decision: PermissionDecision


class QuestionAnswerParams(P):
    chat_id: str
    request_id: str
    answers: dict[str, str | list[str]]  # question text -> label(s) or free text


# ------------------------------------------------------------------ bot


class BotCreateParams(P):
    name: str
    soul: str | None = None  # SOUL.md body: identity and purpose
    agent: str = "claude"
    model: str | None = None
    permission_mode: PermissionMode = "default"
    template: str | None = None  # v2.3: template id (bot.template.list); soul/name fill from it
    # v2.7: with `template`, what the bot is for in the owner's words: it takes the place of the
    # template's own description; the rest of the template's SOUL.md stays
    purpose: str | None = None


class BotRef(P):
    bot: str  # id or name


class BotList(R):
    bots: list[Bot]


class BotDetail(R):
    bot: Bot
    chats: list[BotChat]
    needs_you: int
    working: int
    chat_status: dict[str, str] = Field(default_factory=dict)  # chat session id -> ChatTurnStatus


class BotUpdateParams(P):
    bot: str
    name: str | None = None
    model: str | None = None
    permission_mode: PermissionMode | None = None
    stale_days: int | None = None
    members: list[BotMember] | None = None  # who may ask (max 200), owner only
    look_around: dict[str, Any] | None = None  # v2.3: partial models.LookAround (on, every ...)
    tidy_up: dict[str, Any] | None = None  # v2.3: partial models.TidyUp


class BotDeleteParams(P):
    bot: str
    purge: bool = False  # also delete the home folder (orca deleteFolder)


class BotPauseParams(P):
    bot: str
    paused: bool = True


class BotChatOpenParams(P):
    bot: str
    kind: Literal["home", "chat"] = "home"
    title: str | None = None


class BotChatOpened(R):
    bot_chat: BotChat
    chat: ChatSession


class BotChatSendParams(P):
    bot_chat_id: str
    text: str


class BotReplyParams(P):
    """`pepo bot reply`: the bot posts an interim message to whoever asked: a note in its chat,
    and (v2.3) the Slack / Telegram / Discord thread, PR or issue the current turn came from."""

    text: str
    files: list[str] = Field(default_factory=list)


class BotReplied(Ok):
    posted_to: str | None = None  # v2.3: place label when it went outside ("#eng · Slack")


# ------------------------------------------------------------------ bot.item


class AskInput(P):
    context: str | None = None
    questions: list[Question]  # 1..5


class ItemAddParams(P):
    title: str
    description: str | None = None
    done_means: str | None = None
    status: Literal["planned", "working"] = "working"
    bot: str | None = None  # owner only: add for a bot; bots add for themselves
    links: list[str] = Field(default_factory=list)  # dispatch:<id>, pr:<owner/repo#n>, URL, file


class ItemRef(P):
    number: int | None = None  # one of number / uid
    uid: str | None = None  # NeedsYouEntry.ref for items
    bot: str | None = None


class ItemSetParams(P):
    number: int
    bot: str | None = None
    status: ItemStatus | None = None
    title: str | None = None
    description: str | None = None
    done_means: str | None = None
    note: str | None = None  # wait text for waiting, close note for done
    reason: str | None = None  # cancel reason / done --force reason
    comment: str | None = None
    ask: AskInput | None = None  # only with status needs_you
    force: bool = False
    expected_version: int | None = None


class ItemCloseParams(P):
    number: int
    bot: str | None = None
    note: str | None = None
    reason: str | None = None
    force: bool = False


class ItemCommentParams(P):
    number: int
    bot: str | None = None
    text: str


class ItemLinkParams(P):
    number: int
    bot: str | None = None
    kind: ItemLinkKind
    ref: str


class ItemListParams(P):
    bot: str | None = None
    status: list[ItemStatus] | None = None
    include_closed: bool = False
    limit: int = 50


class ItemList(R):
    items: list[BotItem]


class ItemShow(R):
    item: BotItem
    events: list[BotItemEvent]


class ItemAnswerParams(P):
    """The owner answers a Needs you ask; mails the bot chat and moves the item to working."""

    number: int
    bot: str | None = None
    answers: dict[str, str | list[str]] = Field(default_factory=dict)
    comment: str | None = None
    snooze_until: int | None = None


# ------------------------------------------------------------------ bot.group


class GroupCreateParams(P):
    name: str
    bots: list[str]
    reply_mode: GroupReplyMode = GroupReplyMode.MENTIONS
    default_bot: str | None = None


class GroupRef(P):
    group_id: str


class GroupStopParams(P):
    group_id: str
    bot: str | None = None  # stop one member only (orca BotGroupStop.botId)


class GroupPostParams(P):
    group_id: str
    text: str


class GroupPosted(R):
    message: BotGroupMessage
    woke: list[str]  # bot ids given a turn


class GroupMembers(R):
    group: BotGroup
    messages: list[BotGroupMessage] = Field(default_factory=list)


class GroupList(R):
    groups: list[BotGroup]


class GroupMembersParams(P):
    group_id: str
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


# ------------------------------------------------------------------ automations (v2.3, lane J)


class AutomationCreateParams(P):
    """`pepo automations create`. Schedule: `trigger` is a preset (hourly, daily, weekdays,
    weekly; with `time` "HH:MM" and `day` 0-6 for weekly), a 5-field cron, or an RRULE body
    (FREQ=...; no "RRULE:" prefix). None with `on` or `once_by`: event-only or a wait.
    Times are in `timezone` (default: the daemon's local zone). Parsing happens in the daemon
    so the CLI and the TUI agree (tmp/orca/src/cli/specs/automations.ts:38-95)."""

    name: str
    prompt: str
    bot: str | None = None  # id or name; exactly one of bot / project
    runs_in: Literal["new", "chat"] | None = None
    chat: str | None = None  # bot_chats id to continue (runs_in chat)
    # "chat" | "thread" | "none" | "channel:<connector id>:<channel id>" | "linear:<ENG-123>"
    results_to: str | None = None
    project: str | None = None  # id, name or path
    agent: str = "claude"
    mode: Literal["terminal", "chat"] = "terminal"
    workspace_mode: Literal["existing", "new_per_run"] = "new_per_run"
    worktree: str | None = None
    base_branch: str | None = None
    model: str | None = None
    trigger: str | None = None
    time: str | None = None
    day: int | None = None
    timezone: str | None = None
    on: list[EventTrigger] = Field(default_factory=list)
    once: bool = False  # a wait: runs once on its first event or at once_by, then is removed
    once_by: int | None = None
    precheck: str | None = None
    precheck_timeout_s: int | None = None
    enabled: bool = True
    missed_run_grace_minutes: int | None = None
    # v2.5: results to the Home Chat start a turn; off (the default), they wait there as a note
    # the bot reads with the owner's next message (orca letBotReact)
    let_bot_react: bool | None = None


class AutomationEditParams(P):
    id: str
    name: str | None = None
    prompt: str | None = None
    runs_in: Literal["new", "chat"] | None = None
    chat: str | None = None
    results_to: str | None = None
    trigger: str | None = None
    time: str | None = None
    day: int | None = None
    timezone: str | None = None
    on: list[EventTrigger] | None = None
    once_by: int | None = None
    precheck: str | None = None  # "" removes it
    precheck_timeout_s: int | None = None
    enabled: bool | None = None
    missed_run_grace_minutes: int | None = None
    let_bot_react: bool | None = None  # v2.5


class AutomationRef(P):
    id: str


class AutomationListParams(P):
    bot: str | None = None
    include_disabled: bool = True


class AutomationList(R):
    automations: list[Automation]


class AutomationDetail(R):
    automation: Automation
    runs: list[AutomationRun] = Field(default_factory=list)  # newest first, at most 20
    schedule_text: str | None = None  # "Weekdays at 09:00 (Asia/Seoul)"
    results_text: str | None = None  # "results to: #eng (Slack)"


class AutomationRunRef(P):
    run_id: str


class AutomationRunsParams(P):
    automation_id: str | None = None
    bot: str | None = None
    status: list[str] | None = None
    limit: int = 50
    before: int | None = None  # scheduled_for cursor


class AutomationRunList(R):
    runs: list[AutomationRun]


class TriggerOptions(R):
    sources: dict[str, list[str]]  # automations.EVENT_KINDS, only connected sources first


# ------------------------------------------------------------------ connectors (v2.3, lanes K L M)


class ConnectorListParams(P):
    bot: str | None = None


class ConnectorList(R):
    connectors: list[ConnectorConfig]
    statuses: list[ConnectorStatus] = Field(default_factory=list)


class ConnectorAddParams(P):
    bot: str
    kind: Literal["slack", "telegram", "discord", "github", "linear"]
    label: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict)  # never tokens


class ConnectorRef(P):
    connector_id: str


class ConnectorUpdateParams(P):
    connector_id: str
    label: str | None = None
    settings: dict[str, Any] | None = None  # merged into the stored settings
    enabled: bool | None = None


class ConnectorSetTokenParams(P):
    """The only way a token enters pepo. The CLI reads it with a hidden prompt or from stdin,
    never from argv. The daemon stores it in the TokenStore and never sends it back."""

    connector_id: str
    key: str  # one of connectors.SECRET_KEYS[kind]
    value: str


class ConnectorOfferParams(P):
    """v2.7: from a bot's chat only: show the owner a Connect card there."""

    kind: Literal["slack", "telegram", "discord", "github", "linear"]


class ConnectorOffered(R):
    state: Literal["offered", "connected"]  # connected: it already is, no card
    offer_id: str | None = None
    connector_id: str | None = None


class ConnectorResolveOfferParams(P):
    """v2.7: the owner answered the card. "connected" needs a connected connector of that kind."""

    offer_id: str
    outcome: Literal["connected", "skipped"]


class ConnectorThreadsParams(P):
    bot: str | None = None
    limit: int = 100


class ConnectorThreads(R):
    threads: list[ExternalThread]


class ConnectorOutbox(R):
    entries: list[OutboxEntry]


# ------------------------------------------------------------------ people, look around (v2.3, N)


class AccessListParams(P):
    bot: str | None = None
    status: Literal["pending", "approved", "denied"] | None = "pending"


class AccessList(R):
    requests: list[AccessRequest]


class AccessDecideParams(P):
    request_id: str
    deliver: bool = True  # approve: also hand the held message to the bot


class SuggestParams(P):
    """`pepo bot suggest` from a Look around chat (or the owner, with bot)."""

    title: str
    ask: str
    why: str | None = None
    link: str | None = None
    bot: str | None = None


class SuggestionListParams(P):
    bot: str | None = None
    status: Literal["new", "started", "dismissed"] | None = "new"
    limit: int = 50


class SuggestionList(R):
    suggestions: list[Suggestion]
    looked_at: dict[str, int] = Field(default_factory=dict)  # bot id -> last look


class SuggestionRef(P):
    id: str


class BotTemplate(R):
    id: str
    name: str
    category: str
    description: str
    soul: str | None = None  # only in bot.template.get
    # v2.6: the "Comes with" preview (catalog.json, orca's words). Lists, so the New bot screen
    # can draw them without a second call.
    watches: str | None = None
    does: str | None = None
    reports: str | None = None
    first_chat: str | None = None
    connectors: list[str] = Field(default_factory=list)  # ConnectorKind
    schedules: list[str] = Field(default_factory=list)  # the schedules' names
    events: list[str] = Field(default_factory=list)  # the event triggers' names
    example: list[str] = Field(default_factory=list)


class BotTemplateList(R):
    templates: list[BotTemplate]


class BotTemplateRef(P):
    id: str


# ------------------------------------------------------------------ v2.6 bots home


class BotActivityListParams(P):
    """Newest first. bot None: every bot (the Bots home "Just now"). before: an entry's `at`,
    for the next page."""

    bot: str | None = None
    limit: int = Field(default=20, ge=1, le=200)
    before: int | None = None


class BotActivityList(R):
    entries: list[BotActivityEntry]


class BotOverviewParams(P):
    bot: str | None = None  # one bot; None: every bot


class BotOverviewList(R):
    bots: list[BotOverview]  # in bot.list order
    at: int  # when it was computed (for relative times)


# ------------------------------------------------------------------ orchestration
# v2.8: every command of `pepo orchestration` is one method here with the same name. A result's
# `next` is the command (or instruction) the caller should follow now; the daemon decides it, so
# the CLI and a later MCP server say the same thing.


class MutationParams(P):
    """v2.8. request_id: the caller's id for this one change. Sent again with the same id, the
    recorded outcome comes back instead of a second change (CLI --retry-request, request-show).
    orca: tmp/orca/src/shared/orchestration/orchestration-mutation-request.ts"""

    request_id: str | None = None


class RunCreateParams(MutationParams):
    objective: str
    coordinator: str | None = None  # default: the caller's handle


class RunReceipt(Run):
    next: str | None = None


class RunUseParams(MutationParams):
    run_id: str


class RunListParams(P):
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None


class RunList(R):
    runs: list[Run]
    next_cursor: str | None = None
    next: str | None = None


class RunShowParams(P):
    run_id: str


class RunDetail(R):
    """Everything a Run screen needs: Tasks in dependency order, every worker, gates."""

    run: Run
    tasks: list[Task]
    workers: list[WorkerView]
    gates: list[DecisionGate]
    next: str | None = None


class TaskCreateParams(MutationParams):
    run_id: str
    spec: str
    title: str | None = None
    deps: list[str] = Field(default_factory=list)
    parent_id: str | None = None


class TaskReceipt(Task):
    next: str | None = None


class TaskListParams(P):
    run_id: str | None = None
    status: list[str] | None = None


class TaskList(R):
    tasks: list[Task]
    run_id: str | None = None
    next: str | None = None


class TaskUpdateParams(MutationParams):
    task_id: str = ""  # v2.8 empty with note: the caller's own active Task
    status: str | None = None
    result: str | None = None
    note: str | None = None  # passive worker progress (orca task-update --note)


class WorkerStartParams(MutationParams):
    """Start a worker agent on a task: new worktree (or given), agent launched with the task spec
    and the orchestration preamble, a dispatch recorded, bot_work recorded when a bot calls."""

    task_id: str | None = None
    spec: str | None = None  # shorthand: creates a run+task when task_id is absent
    run_id: str | None = None  # v2.8: the Run for --spec (default: the caller's bound Run)
    project_id: str | None = None
    worktree_id: str | None = None  # reuse; else a new one
    worktree_name: str | None = None
    # v2.8 True: a new worktree also with retry_of, which otherwise reuses the retried worker's
    new_worktree: bool | None = None
    agent: str | None = None  # v2.8 None: the retried worker's agent, else "claude"
    # v2.8 None: "chat" for a bot (and a bot's worker), else "terminal"
    mode: AgentMode | None = None
    item: int | None = None  # link the dispatch to this bot item
    model: str | None = None
    title: str | None = None  # task title (orca --task-title)
    # v2.8
    terminal_id: str | None = None  # give the Task to this open terminal agent (borrowed)
    keep_open: bool | None = None  # None: kept open in a new worktree unless a bot started it
    retry_of: str | None = None  # the failed Dispatch; its failure count carries over
    effort: str | None = None
    base_branch: str | None = None
    deps: list[str] = Field(default_factory=list)
    parent_id: str | None = None
    setup: Literal["run", "skip", "inherit"] | None = None
    comment: str | None = None
    display_name: str | None = None
    timeout_ms: int | None = Field(default=None, ge=1)
    for_message: str | None = None  # the question this worker is started to answer


class WorkerStarted(R):
    dispatch: Dispatch
    worktree_id: str
    agent_session_id: str | None = None  # v2.8 None: the start failed or is not confirmed
    # v2.8
    state: Literal["ready", "failed", "start_unknown"] = "ready"
    run_created: bool = False
    delivery: Literal["started", "follow_up", "reopened", "started_fresh"] = "started"
    permission_mode: str | None = None
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class WorkerRef(P):
    dispatch_id: str


class WorkerActParams(MutationParams):
    dispatch_id: str


class WorkerStopParams(WorkerActParams):
    pass


class WorkerStopped(Ok):
    """v2.8: ok stays True so older callers keep working; read state."""

    dispatch_id: str | None = None
    state: WorkerState | None = None  # stopped | stop_unknown | the outcome it already had
    process_action: Literal["none", "closed_agent_terminal", "interrupted_chat"] = "none"
    helpers: list[str] = Field(default_factory=list)  # Dispatches stopped with it
    kept_helpers: list[str] = Field(default_factory=list)  # kept open by the user: still running
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class WorkerReleased(Ok):
    """v2.8: worker-release and worker-keep-open (orca: worker-terminal-resource-presentation.ts)."""

    dispatch_id: str
    state: Literal["released", "already_released", "retained", "release_pending", "release_unknown"]
    reason: str | None = None  # why it is retained: user_requested | borrowed | unsupervised ...
    process_action: Literal["none", "closed_agent_terminal", "released_chat"] = "none"
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class WorkerAbandoned(Ok):
    dispatch_id: str
    state: WorkerState
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class WorkerShown(WorkerView):
    """v2.8: worker-show."""

    approvals: list[WorkerApproval] = Field(default_factory=list)  # open ones


class WorkerReadParams(P):
    dispatch_id: str
    source: Literal["auto", "transcript", "terminal"] = "auto"
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=500)


class WorkerOutput(R):
    """v2.8: worker-read (orca: orchestration-worker-output.ts). source is the one actually read."""

    dispatch_id: str
    source: Literal["transcript", "terminal"]
    entries: list[WorkerOutputEntry] = Field(default_factory=list)  # transcript
    lines: list[str] = Field(default_factory=list)  # terminal
    cursor: str | None = None  # pass it back for what came after
    limited: bool = False  # older output was left out
    fallback_reason: str | None = None  # why auto read the terminal
    archived: bool = False  # the worker is closed; read from what it left
    liveness: Liveness = Liveness.UNVERIFIABLE
    worker_state: WorkerState | None = None
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class ApprovalAnswerParams(MutationParams):
    """approve / deny: the coordinator's answer to a worker's permission prompt, this once."""

    dispatch_id: str
    approval_id: str
    reason: str


class ApprovalAnswered(Ok):
    approval: WorkerApproval
    reason_message_id: str | None = None  # the reason went as mail (the prompt took none)
    next: str | None = None


class ApprovalDecideParams(P):
    """A person's answer in the TUI (orchestration.approval-decide). Only a connection that said
    client "tui" and has no agent caller is a person."""

    approval_id: str
    decision: ApprovalDecision
    reason: str | None = None


class ApprovalListParams(P):
    dispatch_id: str | None = None
    chat_id: str | None = None  # workers this chat (or its bot chat) coordinates
    open_only: bool = True


class ApprovalList(R):
    approvals: list[WorkerApproval]


class SendParams(MutationParams):
    # handle: "chat:<id>" | "terminal:<id>" | "bot:<name>" | "dispatch:<id>" | "run:<id>" |
    # "coordinator"; v2.8 groups: "@all" | "@idle" | "@<agent>" | "@worktree:<id>"
    to: str
    subject: str
    body: str = ""
    type: MessageType = MessageType.STATUS
    priority: MessagePriority = MessagePriority.NORMAL
    run_id: str | None = None
    thread_id: str | None = None
    payload: dict[str, Any] | None = None
    # v2.8
    interrupt: bool = False  # stop the worker's current turn so this is its next input
    delivery: Literal["queue", "immediate"] = "queue"  # immediate: refuse instead of waiting
    chat: str | None = None  # with bot:<name>: the chat it lands in, or "new"
    item: int | None = None  # with bot:<name>: the item's chat; with dispatch:<id>: its follow-up
    files: list[str] = Field(default_factory=list)  # with item
    for_message: str | None = None  # with dispatch:<id>: the question the worker is to answer


class Sent(R):
    # v2.8: None when a group had no one to reach or the send became a finished worker's new Task
    message: Message | None = None
    messages: list[Message] = Field(default_factory=list)  # a group: one per recipient
    # "stop requested" | "stopped current turn" | "unavailable; sent as normal mail"
    interrupt: str | None = None
    follow_up: WorkerStarted | None = None  # a finished worker took it as a new Task
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class ReplyParams(MutationParams):
    message_id: str
    body: str
    type: MessageType = MessageType.STATUS


class AskParams(MutationParams):
    """A worker asks its coordinator and waits (decision gate)."""

    question: str = ""
    options: list[str] = Field(default_factory=list)
    timeout_s: int = 600
    resume: str | None = None  # v2.8: wait again on this open question (its message id)


class AskResult(R):
    answer: str | None
    timed_out: bool = False
    message_id: str | None = None  # v2.8
    next: str | None = None


class CheckParams(MutationParams):
    """Read the caller's unread mail and acknowledge it (orca `orchestration check`)."""

    peek: bool = False
    # v2.8
    all: bool = False  # recent mail, read or not; marks nothing
    types: list[MessageType] = Field(default_factory=list)  # filters peek / all; wakes wait
    wait: bool = False
    timeout_ms: int = Field(default=600_000, ge=1, le=1_800_000)


class Inbox(R):
    messages: list[Message]
    timed_out: bool = False  # v2.8, check --wait
    next: str | None = None


class InboxParams(P):
    # default: caller. v2.8: "run:<id>" is that Run's coordinator mailbox, "dispatch:<id>" the
    # worker's, also after it closed
    handle: str | None = None
    unread_only: bool = True
    run_id: str | None = None  # v2.8: all mail in this Run, its workers' included
    limit: int = Field(default=200, ge=1, le=1000)


class GateCreateParams(MutationParams):
    task_id: str
    question: str
    options: list[str] = Field(default_factory=list)


class GateReceipt(DecisionGate):
    task_status: TaskStatus | None = None
    next: str | None = None


class GateResolveParams(MutationParams):
    gate_id: str
    resolution: str


class GateListParams(P):
    task_id: str | None = None
    status: Literal["pending", "resolved", "timeout"] | None = None
    run_id: str | None = None


class GateList(R):
    gates: list[DecisionGate]
    run_id: str | None = None
    next: str | None = None


class DispatchParams(MutationParams):
    """Give a Task to an already open agent terminal (or chat). The worker is unsupervised: pepo
    never closes or stops its process."""

    task_id: str
    to: str | None = None
    run_id: str | None = None
    inject: bool = False  # type the brief into it now
    dry_run: bool = False
    return_preamble: bool = False


class DispatchReceipt(R):
    dispatch: Dispatch | None = None  # None for dry_run
    injected: bool = False
    dry_run: bool = False
    preamble: str | None = None
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None


class DispatchShowParams(P):
    task_id: str
    preamble: bool = False


class DispatchShown(R):
    dispatch: Dispatch | None = None  # the newest attempt
    attempts: list[Dispatch] = Field(default_factory=list)  # oldest first
    preamble: str | None = None
    next: str | None = None


class Brief(R):
    dispatch_id: str
    task_id: str
    text: str


class RequestShowParams(P):
    request_id: str


class RequestShown(R):
    request_id: str
    state: Literal["completed", "pending", "absent"]
    method: str | None = None
    receipt: dict[str, Any] | None = None
    interpretation: str
    created_at: int | None = None
    updated_at: int | None = None
    next: str | None = None


class ResetParams(MutationParams):
    scope: Literal["all", "tasks", "messages"]


class ResetDone(Ok):
    scope: Literal["all", "tasks", "messages"]
    removed: dict[str, int] = Field(default_factory=dict)  # table -> rows
    next: str | None = None


class WorkerListParams(P):
    run_id: str | None = None
    coordinator: str | None = None  # a handle; default: all (owner) or the caller's own
    chat_id: str | None = None  # the chat and its bot chat as coordinators (worker dock)
    active_only: bool = False
    # v2.8
    terminal_state: TerminalState | None = None
    limit: int | None = Field(default=None, ge=1, le=100)  # None: every row (older callers)
    cursor: str | None = None


class WorkerList(R):
    dispatches: list[Dispatch]
    # v2.8, same rows and order as dispatches
    workers: list[WorkerView] = Field(default_factory=list)
    next_cursor: str | None = None
    scope: Literal["flag", "bound", "all"] | None = None  # which Run the rows come from
    next: str | None = None


class RunCurrent(R):
    run: Run | None = None
    next: str | None = None  # v2.8


WorkerPermission = Literal["own", "ask", "accept-edits", "auto", "full-access"]


class OrchestrationSettings(R):
    """v2.8. settings.json keys of docs/07 section 5, with their defaults filled in."""

    worker_permission: WorkerPermission = "full-access"
    coordinator_approvals: bool = False
    worker_auto_close: bool = True
    resume_work_on_restart: bool = True


# v2.9 (docs/08): the whole settings page. Keys are settings.json keys; orca names in comments.
AgentSurface = Literal["terminal", "chat"]  # orca agentDefaultSurface
ThemeChoice = Literal["system", "dark", "light"]  # orca theme
GlyphsChoice = Literal["auto", "unicode", "ascii"]
ShortcutPolicy = Literal["pepo-first", "terminal-first"]  # orca terminalShortcutPolicy
OnboardingOutcome = Literal["completed", "dismissed"]


class NotificationSettings(BaseModel):
    """orca notifications.* (tmp/orca/src/shared/notifications/notification-settings-defaults.ts:3-17).
    sound: None = no sound, "system" = the platform default, else a macOS sound name."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    agent_task_complete: bool = True
    agent_needs_input: bool = True
    terminal_bell: bool = False
    suppress_when_focused: bool = True
    sound: str | None = "system"


class OnboardingChecklist(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dismissed: bool = False  # skipped from onboarding
    sidebar_hidden: bool = False  # "Hide" on the sidebar row (orca ui.setupGuideSidebarDismissed)
    # the person turned notifications on or sent a test (orca: "notifications enabled or tested");
    # setup checklist step 1 needs it, the defaults being on already
    notifications_done: bool = False


class OnboardingState(BaseModel):
    """orca OnboardingState (tmp/orca/src/shared/onboarding/onboarding-state-types.ts:24-32).
    None in Settings: never seen; the daemon marks old users completed at start (docs/08 s1)."""

    model_config = ConfigDict(extra="ignore")

    version: int = 1
    closed_at: int | None = None  # ms; None while it should show
    outcome: OnboardingOutcome | None = None
    last_completed_step: int = -1  # 0-based page index
    checklist: OnboardingChecklist = Field(default_factory=OnboardingChecklist)


class Settings(OrchestrationSettings):
    """v2.9. Every settings.json key with its default filled in (docs/08 section 4).
    `from_env` names keys an environment variable overrides now: key -> variable."""

    # "auto" follows the default agent; any generator id (workspace/generators.py) or "custom"
    source_agent: str | None = None
    source_model: str | None = None
    commit_prompt: str | None = None
    pr_prompt: str | None = None
    source_order: Literal["changes-first", "staged-first"] = "changes-first"
    branch_prefix: Literal["git-username", "custom", "none"] = "git-username"
    branch_prefix_custom: str | None = None
    compare_upstream: bool = False
    # v2.11 (docs/09). orca: sourceControlAi (source-control-ai-settings.ts:46-66)
    source_thinking: str | None = None  # effort level, when the model has one
    source_args: str | None = None  # extra launch arguments for the generator
    source_custom_command: str | None = None  # "custom" agent: a command, {prompt} or stdin
    commit_agent: str | None = None  # per action override; None = source_agent
    commit_model: str | None = None
    pr_agent: str | None = None
    pr_model: str | None = None
    branch_agent: str | None = None
    branch_model: str | None = None
    branch_prompt: str | None = None
    pr_draft_default: bool = False  # orca prCreationDefaults.draft
    pr_use_template: bool = True  # orca prCreationDefaults.useTemplate
    pr_generate_on_open: bool = False  # orca prCreationDefaults.generateDetailsOnOpen
    pr_open_after_create: bool = False  # orca prCreationDefaults.openAfterCreate
    auto_rename_branch: bool = True  # orca autoRenameBranchFromWork
    refresh_local_base: bool = False  # orca refreshLocalBaseRefOnWorktreeCreate
    # Board: None = orca's four default statuses; else [{"id","label","color"}]
    workspace_statuses: list[dict[str, str]] | None = None
    board_sync_task_status: bool = True
    cleanup_inactive_action: Literal["delete", "archive"] = "archive"
    cleanup_workers: bool = False
    cleanup_automations: bool = False
    cleanup_bots: bool = True
    cleanup_inactive: bool = False
    cleanup_inactive_days: int = Field(default=30, ge=1, le=3650)
    cleanup_merged: bool = False
    cleanup_unchanged: bool = False
    cleanup_days: int = Field(default=1, ge=1, le=3650)
    cleanup_keep_ignored: bool = True
    # Agents
    agent_default_surface: AgentSurface = "terminal"
    default_agent: str | None = None  # None = Auto (first detected); "blank" = Blank Terminal
    agent_permission_default: WorkerPermission = "full-access"  # orca agentPermissionDefault
    agent_permission_overrides: dict[str, WorkerPermission] = Field(default_factory=dict)
    agent_cmd_overrides: dict[str, str] = Field(default_factory=dict)
    agent_default_args: dict[str, list[str]] = Field(default_factory=dict)
    disabled_agents: list[str] = Field(default_factory=list)
    agent_workspace_trust: bool = True
    # v2.12 (docs/10): per-agent environment (orca agentDefaultEnv), and the agents whose status
    # hooks pepo keeps in the agent's own config (orca installs these for every agent; pepo only
    # for the ones named here, default none: Claude and Codex get theirs per run instead)
    agent_default_env: dict[str, dict[str, str]] = Field(default_factory=dict)
    managed_agent_hooks: list[str] = Field(default_factory=list)
    # v2.14: ACP agents whose chats (the ones the person starts) share one agent process
    # (pepo.chat.acp_pool; orca's `sharedServer` launch flag, off for every agent it ships)
    acp_shared_servers: list[str] = Field(default_factory=list)
    # Orchestration
    nested_worker_max_depth: int = 4
    # General
    workspace_dir: str | None = None  # None = PEPO_WORKSPACES or ~/pepo/workspaces
    nest_workspaces: bool = True
    skip_close_running_confirm: bool = False
    skip_delete_worktree_confirm: bool = False
    skip_delete_automation_confirm: bool = False
    skip_delete_chat_confirm: bool = False
    skip_new_home_chat_confirm: bool = False
    # Terminal
    terminal_default_shell: str | None = None  # None = the system shell
    terminal_default_shell_args: list[str] | None = None  # None = ["-l"]
    terminal_scrollback_rows: int | None = None  # None = pepo's built-in value
    terminal_scroll_on_input: bool = True
    terminal_word_separators: str | None = None
    # Interface
    theme: ThemeChoice = "system"
    glyphs: GlyphsChoice = "auto"
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)
    # pepo-first in orca (its keys are Cmd); pepo keys are Ctrl keys a shell uses (^K ^L ^B ^N),
    # so a terminal tab keeps them by default (user decision 2026-12-14, docs/08 s2)
    terminal_shortcut_policy: ShortcutPolicy = "terminal-first"
    # Onboarding
    onboarding: OnboardingState | None = None
    # v2.13 (docs/11): usage tracking per provider (orca scanState.enabled, off until turned on),
    # session search (orca aiVaultSearch), what an account switch does with running agents
    usage_enabled: dict[str, bool] = Field(default_factory=dict)
    session_search_enabled: bool = False
    session_search_history_days: int | None = Field(default=None, ge=1, le=3650)
    account_switch_running_sessions: SwitchPolicy = "ask"
    # v2.15 (docs/11 round 2). orca's names and defaults: claudeOAuthUsageEnabled (true),
    # automaticAccountSwitching (off), providerAccountOrder, pausedAccounts
    claude_oauth_usage_enabled: bool = True
    automatic_account_switching: bool = False
    provider_account_order: dict[str, list[str]] = Field(default_factory=dict)
    paused_accounts: dict[str, list[str]] = Field(default_factory=dict)
    from_env: dict[str, str] = Field(default_factory=dict)


class SettingsUpdateParams(P):
    """Only the given keys change; nested objects (notifications, onboarding) are replaced whole.
    A person's call (the TUI) only: an agent must not give itself more power (docs/07, docs/08)."""

    worker_permission: WorkerPermission | None = None
    coordinator_approvals: bool | None = None
    worker_auto_close: bool | None = None
    resume_work_on_restart: bool | None = None
    source_agent: str | None = Field(default=None, max_length=64)
    source_model: str | None = None
    commit_prompt: str | None = None
    pr_prompt: str | None = None
    source_order: Literal["changes-first", "staged-first"] | None = None
    branch_prefix: Literal["git-username", "custom", "none"] | None = None
    branch_prefix_custom: str | None = None
    compare_upstream: bool | None = None
    # v2.11
    source_thinking: str | None = Field(default=None, max_length=32)
    source_args: str | None = Field(default=None, max_length=2000)
    source_custom_command: str | None = Field(default=None, max_length=2000)
    commit_agent: str | None = Field(default=None, max_length=64)
    commit_model: str | None = None
    pr_agent: str | None = Field(default=None, max_length=64)
    pr_model: str | None = None
    branch_agent: str | None = Field(default=None, max_length=64)
    branch_model: str | None = None
    branch_prompt: str | None = None
    pr_draft_default: bool | None = None
    pr_use_template: bool | None = None
    pr_generate_on_open: bool | None = None
    pr_open_after_create: bool | None = None
    auto_rename_branch: bool | None = None
    refresh_local_base: bool | None = None
    workspace_statuses: list[dict[str, str]] | None = None
    board_sync_task_status: bool | None = None
    cleanup_inactive_action: Literal["delete", "archive"] | None = None
    cleanup_workers: bool | None = None
    cleanup_automations: bool | None = None
    cleanup_bots: bool | None = None
    cleanup_inactive: bool | None = None
    cleanup_inactive_days: int | None = Field(default=None, ge=1, le=3650)
    cleanup_merged: bool | None = None
    cleanup_unchanged: bool | None = None
    cleanup_days: int | None = Field(default=None, ge=1, le=3650)
    cleanup_keep_ignored: bool | None = None
    # v2.9
    agent_default_surface: AgentSurface | None = None
    default_agent: str | None = None
    agent_permission_default: WorkerPermission | None = None
    agent_permission_overrides: dict[str, WorkerPermission] | None = None
    agent_cmd_overrides: dict[str, str] | None = None
    agent_default_args: dict[str, list[str]] | None = None
    disabled_agents: list[str] | None = None
    agent_workspace_trust: bool | None = None
    agent_default_env: dict[str, dict[str, str]] | None = None  # v2.12
    managed_agent_hooks: list[str] | None = None  # v2.12
    acp_shared_servers: list[str] | None = None  # v2.14
    nested_worker_max_depth: int | None = Field(default=None, ge=1, le=10)
    workspace_dir: str | None = None
    nest_workspaces: bool | None = None
    skip_close_running_confirm: bool | None = None
    skip_delete_worktree_confirm: bool | None = None
    skip_delete_automation_confirm: bool | None = None
    skip_delete_chat_confirm: bool | None = None
    skip_new_home_chat_confirm: bool | None = None
    terminal_default_shell: str | None = None
    terminal_default_shell_args: list[str] | None = None
    terminal_scrollback_rows: int | None = Field(default=None, ge=100, le=200_000)
    terminal_scroll_on_input: bool | None = None
    terminal_word_separators: str | None = None
    theme: ThemeChoice | None = None
    glyphs: GlyphsChoice | None = None
    notifications: NotificationSettings | None = None
    terminal_shortcut_policy: ShortcutPolicy | None = None
    onboarding: OnboardingState | None = None
    # v2.13
    usage_enabled: dict[str, bool] | None = None
    session_search_enabled: bool | None = None
    session_search_history_days: int | None = Field(default=None, ge=1, le=3650)
    account_switch_running_sessions: SwitchPolicy | None = None
    # v2.15
    claude_oauth_usage_enabled: bool | None = None
    automatic_account_switching: bool | None = None
    provider_account_order: dict[str, list[str]] | None = None
    paused_accounts: dict[str, list[str]] | None = None
    # keys to put back to their default (removed from settings.json); "" values are not defaults
    reset: list[str] | None = None


# ------------------------------------------------------------------ v2.9 agents / projects


class AgentDetected(R):
    """agent.detect: one catalog agent on this computer (orca AgentDetectionCatalog)."""

    id: str  # catalog id
    name: str  # "Claude Code"
    command: str  # what pepo runs (agent_cmd_overrides or the catalog's)
    path: str | None = None  # resolved on PATH; None = not found
    version: str | None = None  # first line of `<command> --version`, when it answers in 5 s
    chat: bool = False  # can open as a chat
    disabled: bool = False  # in disabled_agents
    # v2.12 (docs/10 section 3): the whole catalog row, for Settings > Agents and `pepo agent`
    chat_kind: str | None = None  # "claude" (Agent SDK) | "codex" (app-server) | "acp"
    prompt_mode: str = "argv"  # how a first prompt reaches it (catalog.PROMPT_MODES)
    permissions: list[str] = Field(default_factory=list)  # choices it supports, "own" first
    resume: bool = False  # a terminal of it can reopen a conversation
    # status hooks: "per-run" (injected at each start), "managed" (pepo can keep them in the
    # agent's own config, see managed_agent_hooks), None (no hooks: its state is not read)
    hooks: str | None = None
    hooks_state: str | None = None  # managed only: installed | partial | not_installed | error
    min_chat_version: str | None = None  # oldest CLI that serves its ACP chat
    login: list[str] = Field(default_factory=list)  # the command that signs it in


class AgentHookRef(P):
    """v2.12 agent.hooks.install / agent.hooks.remove."""

    agent: str


class AgentHookStatus(R):
    """v2.12. One agent's status hooks (orca AgentHookInstallStatus,
    shared/agent-hook-listener/configuration/agent-hook-types.ts:39-47)."""

    agent: str
    mode: Literal["per-run", "managed"]
    state: Literal["installed", "partial", "not_installed", "error", "per-run"]
    config_path: str | None = None  # the file the managed hooks live in
    events: list[str] = Field(default_factory=list)  # the events pepo hooks
    detail: str | None = None  # what is missing or wrong, in words
    kept: bool = False  # in managed_agent_hooks: pepo reinstalls them when it starts


class AgentHookStatusList(R):
    hooks: list[AgentHookStatus]


class AgentDetectList(R):
    agents: list[AgentDetected]


# ------------------------------------------------------------------ v2.14 agents, round 2
# (docs/10-p5.html: Claude Code Agent Teams, ACP model lists)


class AgentTeamsTmuxParams(P):
    """agent.teams.tmux: one tmux command from a Claude Code Agent Team (pepo.agents.teams)."""

    team_id: str
    token: str
    env_pane: str = ""  # TMUX_PANE of the tab that asks
    argv: list[str] = Field(default_factory=list)  # the words after `tmux`


class AgentTeamsTmuxResult(R):
    ok: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0


class AgentTeamPane(R):
    pane: str  # "%1" is the lead
    terminal_id: str
    agent_session_id: str | None = None
    leader: bool = False


class AgentTeam(R):
    id: str
    worktree_id: str
    leader_terminal_id: str
    leader_session_id: str
    panes: list[AgentTeamPane] = Field(default_factory=list)


class AgentTeamList(R):
    teams: list[AgentTeam]


class AgentModelsParams(P):
    """agent.models: the models an ACP agent offers, asked from the agent (pepo.agents.acp_models)."""

    agent: str
    refresh: bool = False  # ask again, whatever was remembered


class AgentModel(R):
    id: str  # what `--model` and chat.start take
    name: str
    description: str | None = None
    current: bool = False  # the one a new chat of the agent starts with


class AgentModelList(R):
    agent: str
    models: list[AgentModel] = Field(default_factory=list)
    current: str | None = None
    detail: str | None = None  # why the list is empty (signed out, too old, lists none)
    cached: bool = False


class ProjectHookSettings(BaseModel):
    """orca repo.hookSettings (repo-hook-settings-defaults.ts:4-14). Scripts here are local only;
    command_source says how they combine with the checkout's pepo.yaml / orca.yaml."""

    model_config = ConfigDict(extra="ignore")

    setup_script: str = ""
    archive_script: str = ""
    setup_run_policy: Literal["ask", "run-by-default", "skip-by-default"] = "run-by-default"
    command_source: Literal["local-only", "run-both", "committed-only"] = "committed-only"


class ProjectUpdateParams(P):
    project_id: str
    display_name: str | None = None  # "" clears it
    default_base: str | None = None
    worktree_dir: str | None = None  # "" clears it
    hook_settings: ProjectHookSettings | None = None
    # v2.11: {"mode":"inherit"} clears it, {"mode":"off"}, {"mode":"custom","rules":{...}}
    cleanup_policy: dict[str, Any] | None = None


# ------------------------------------------------------------------ skills


class SkillList(R):
    skills: list[Skill]


class SkillRef(P):
    name: str


class SkillBody(R):
    name: str
    body: str


class SkillInstallParams(P):
    names: list[str] | None = None  # default: all bundled
    agents: list[str] = Field(default_factory=lambda: ["claude"])
    # v2.9: move a same-named folder pepo did not install to ~/.agents/.pepo-skill-backups first
    # (orca "Replace with Orca's", bundled-skill-summary.ts:132-153)
    replace: bool = False


class SkillInstalled(R):
    installed: list[str]  # paths written or linked


# ------------------------------------------------------------------ layout / attention


class LayoutKey(P):
    key: str = "main"


class LayoutSetParams(P):
    key: str = "main"
    value: LayoutValue
    if_rev: int | None = None  # CONFLICT when the stored rev differs


class NeedsYouList(R):
    entries: list[NeedsYouEntry]


class ActivityListParams(P):
    kind: Literal["needs_you", "done", "failed"] | None = None
    unread_only: bool = False
    limit: int = 100


class ActivityList(R):
    entries: list[ActivityEntry]


class ActivityReadParams(P):
    ids: list[str]


# ------------------------------------------------------------------ registry


# method -> (params model, result model)
METHODS: dict[str, tuple[type[P], type[BaseModel]]] = {
    "system.hello": (HelloParams, HelloResult),
    "system.status": (Empty, StatusResult),
    "system.subscribe": (SubscribeParams, Ok),
    "system.unsubscribe": (SubscribeParams, Ok),
    "system.shutdown": (Empty, Ok),
    "project.add": (ProjectAddParams, Project),
    "project.list": (Empty, ProjectList),
    "project.remove": (ProjectRef, Ok),
    "worktree.create": (WorktreeCreateParams, WorktreeCreated),
    "workspace.source": (SourceRequest, WorkspaceResult),
    "workspace.review": (ReviewRequest, WorkspaceResult),
    "workspace.local": (LocalRequest, WorkspaceResult),
    "workspace.board": (BoardRequest, WorkspaceResult),
    "workspace.assist": (AssistRequest, WorkspaceResult),
    "worktree.list": (WorktreeListParams, WorktreeList),
    "worktree.remove": (WorktreeRemoveParams, WorktreeRemoved),
    "terminal.create": (TerminalCreateParams, Terminal),
    "terminal.list": (TerminalListParams, TerminalList),
    "terminal.send": (TerminalSendParams, Ok),
    "terminal.resize": (TerminalResizeParams, Ok),
    "terminal.close": (TerminalRef, Ok),
    "terminal.snapshot": (TerminalRef, TerminalSnapshot),
    "terminal.attach": (TerminalAttachParams, Ok),
    "agent.launch": (AgentLaunchParams, AgentSession),
    "agent.list": (AgentListParams, AgentList),
    "agent.stop": (AgentRef, Ok),
    "hook.ingest": (HookIngestParams, HookIngestResult),
    "chat.start": (ChatStartParams, ChatSession),
    "chat.send": (ChatSendParams, Ok),
    "chat.interrupt": (ChatRef, Ok),
    "chat.history": (ChatHistoryParams, ChatHistory),
    "chat.permission.respond": (PermissionRespondParams, Ok),
    "chat.question.answer": (QuestionAnswerParams, Ok),
    "bot.create": (BotCreateParams, Bot),
    "bot.list": (Empty, BotList),
    "bot.get": (BotRef, BotDetail),
    "bot.update": (BotUpdateParams, Bot),
    "bot.pause": (BotPauseParams, Bot),
    "bot.delete": (BotDeleteParams, Ok),
    "bot.chat.open": (BotChatOpenParams, BotChatOpened),
    # v2.7: open the Home Chat of a bot the owner just made; with no message in it yet, the bot
    # greets and asks its first question
    "bot.kickoff": (BotRef, BotChatOpened),
    "bot.chat.send": (BotChatSendParams, Ok),
    "bot.reply": (BotReplyParams, BotReplied),
    "bot.item.add": (ItemAddParams, BotItem),
    "bot.item.set": (ItemSetParams, BotItem),
    "bot.item.done": (ItemCloseParams, BotItem),
    "bot.item.cancel": (ItemCloseParams, BotItem),
    "bot.item.comment": (ItemCommentParams, BotItem),
    "bot.item.link": (ItemLinkParams, BotItem),
    "bot.item.list": (ItemListParams, ItemList),
    "bot.item.show": (ItemRef, ItemShow),
    "bot.item.answer": (ItemAnswerParams, BotItem),
    "bot.group.create": (GroupCreateParams, BotGroup),
    "bot.group.post": (GroupPostParams, GroupPosted),
    "bot.group.stop": (GroupStopParams, Ok),
    "bot.group.members": (GroupMembersParams, GroupMembers),
    "bot.group.list": (Empty, GroupList),
    # v2.3 automations (lane J); names follow orca's CLI (tmp/orca/src/cli/specs/automations.ts)
    "automations.list": (AutomationListParams, AutomationList),
    "automations.show": (AutomationRef, AutomationDetail),
    "automations.create": (AutomationCreateParams, Automation),
    "automations.edit": (AutomationEditParams, Automation),
    "automations.remove": (AutomationRef, Ok),
    "automations.run": (AutomationRef, AutomationRun),
    "automations.cancel-run": (AutomationRunRef, AutomationRun),
    "automations.runs": (AutomationRunsParams, AutomationRunList),
    "automations.trigger-options": (Empty, TriggerOptions),
    # v2.3 connectors (lane K, kinds in K L M)
    "connectors.list": (ConnectorListParams, ConnectorList),
    "connectors.add": (ConnectorAddParams, ConnectorConfig),
    "connectors.update": (ConnectorUpdateParams, ConnectorConfig),
    "connectors.remove": (ConnectorRef, Ok),
    "connectors.set-token": (ConnectorSetTokenParams, ConnectorStatus),
    "connectors.test": (ConnectorRef, ConnectorStatus),
    "connectors.offer": (ConnectorOfferParams, ConnectorOffered),  # v2.7
    "connectors.resolve-offer": (ConnectorResolveOfferParams, Ok),  # v2.7
    "connectors.threads": (ConnectorThreadsParams, ConnectorThreads),
    "connectors.outbox": (Empty, ConnectorOutbox),
    # v2.3 people, look around, tidy up, templates (lane N)
    "bot.access.list": (AccessListParams, AccessList),
    "bot.access.approve": (AccessDecideParams, AccessRequest),
    "bot.access.deny": (AccessDecideParams, AccessRequest),
    "bot.suggest": (SuggestParams, Suggestion),
    "bot.suggestion.list": (SuggestionListParams, SuggestionList),
    "bot.suggestion.start": (SuggestionRef, Suggestion),
    "bot.suggestion.dismiss": (SuggestionRef, Suggestion),
    "bot.look-around.run": (BotRef, Ok),
    "bot.tidy-up.run": (BotRef, Ok),
    "bot.template.list": (Empty, BotTemplateList),
    "bot.template.get": (BotTemplateRef, BotTemplate),
    # v2.6 bots home (lane O)
    "bot.activity.list": (BotActivityListParams, BotActivityList),
    "bot.overview": (BotOverviewParams, BotOverviewList),
    "orchestration.run-create": (RunCreateParams, RunReceipt),
    "orchestration.run-use": (RunUseParams, RunReceipt),
    "orchestration.run-current": (Empty, RunCurrent),
    "orchestration.run-list": (RunListParams, RunList),
    "orchestration.run-show": (RunShowParams, RunDetail),
    "orchestration.task-create": (TaskCreateParams, TaskReceipt),
    "orchestration.task-list": (TaskListParams, TaskList),
    "orchestration.task-update": (TaskUpdateParams, TaskReceipt),
    "orchestration.worker-start": (WorkerStartParams, WorkerStarted),
    "orchestration.worker-list": (WorkerListParams, WorkerList),
    "orchestration.worker-show": (WorkerRef, WorkerShown),
    "orchestration.worker-read": (WorkerReadParams, WorkerOutput),
    "orchestration.worker-stop": (WorkerStopParams, WorkerStopped),
    "orchestration.worker-keep-open": (WorkerActParams, WorkerReleased),
    "orchestration.worker-release": (WorkerActParams, WorkerReleased),
    "orchestration.worker-abandon": (WorkerActParams, WorkerAbandoned),
    "orchestration.approve": (ApprovalAnswerParams, ApprovalAnswered),
    "orchestration.deny": (ApprovalAnswerParams, ApprovalAnswered),
    "orchestration.send": (SendParams, Sent),
    "orchestration.reply": (ReplyParams, Sent),
    "orchestration.ask": (AskParams, AskResult),
    "orchestration.check": (CheckParams, Inbox),
    "orchestration.inbox": (InboxParams, Inbox),
    "orchestration.gate-create": (GateCreateParams, GateReceipt),
    "orchestration.gate-resolve": (GateResolveParams, GateReceipt),
    "orchestration.gate-list": (GateListParams, GateList),
    "orchestration.dispatch": (DispatchParams, DispatchReceipt),
    "orchestration.dispatch-show": (DispatchShowParams, DispatchShown),
    "orchestration.brief": (WorkerRef, Brief),
    "orchestration.request-show": (RequestShowParams, RequestShown),
    "orchestration.reset": (ResetParams, ResetDone),
    # v2.8, for the TUI (no CLI command): a person's answer, the open prompts, the settings
    "orchestration.approval-decide": (ApprovalDecideParams, ApprovalAnswered),
    "orchestration.approval-list": (ApprovalListParams, ApprovalList),
    "settings.get": (Empty, Settings),  # v2.9: all settings (was OrchestrationSettings)
    "settings.update": (SettingsUpdateParams, Settings),
    "agent.detect": (Empty, AgentDetectList),  # v2.9
    # v2.12 (docs/10 section 4): status hooks kept in an agent's own config, by the person's choice
    "agent.hooks.status": (Empty, AgentHookStatusList),
    "agent.hooks.install": (AgentHookRef, AgentHookStatus),
    "agent.hooks.remove": (AgentHookRef, AgentHookStatus),
    # v2.14 (docs/10 section 3)
    "agent.teams.tmux": (AgentTeamsTmuxParams, AgentTeamsTmuxResult),
    "agent.teams.list": (Empty, AgentTeamList),
    "agent.models": (AgentModelsParams, AgentModelList),
    "project.update": (ProjectUpdateParams, Project),  # v2.9
    "notify.test": (Empty, Ok),  # v2.9
    "skills.list": (Empty, SkillList),
    "skills.get": (SkillRef, SkillBody),
    "skills.install": (SkillInstallParams, SkillInstalled),
    "layout.get": (LayoutKey, LayoutState),
    "layout.set": (LayoutSetParams, LayoutState),
    "needs_you.list": (Empty, NeedsYouList),
    "activity.list": (ActivityListParams, ActivityList),
    "activity.read": (ActivityReadParams, Ok),
    # v2.13: usage.*, sessions.*, accounts.*, mcp.* (contracts/p5_data.py, docs/11)
    **P5_DATA_METHODS,
    # v2.15: round 2 of the data lane (contracts/r2_data.py, docs/11)
    **R2_DATA_METHODS,
}


# ------------------------------------------------------------------ events (push)


# topic -> payload model. Topics are dotted; "*" subscribes to all.
class AgentStatusEvent(R):
    agent: AgentSession
    transition: str | None = None  # AgentTransition when this change is news


class ChatEventPush(R):
    event: ChatEvent
    chat_status: str | None = None


class ItemChangedEvent(R):
    item: BotItem
    event: BotItemEvent | None = None


class BotActivityEvent(R):
    bot_id: str
    bot_chat_id: str | None = None
    status: str  # ChatTurnStatus of the bot chat, or "paused"
    text: str | None = None  # "Replying…", "fixing checkout rounding"


class OrchestrationMessageEvent(R):
    message: Message


class NeedsYouChangedEvent(R):
    count: int
    entries: list[NeedsYouEntry]


class LayoutChangedEvent(R):
    layout: LayoutState


class TerminalChangedEvent(R):
    terminal: Terminal


class WorktreeChangedEvent(R):
    worktree: Worktree
    removed: bool = False
    setup: HookOutcome | None = None
    archive: HookOutcome | None = None


class ActivityChangedEvent(R):
    unread: int
    entry: ActivityEntry | None = None  # set when a new entry was recorded
    read_ids: list[str] = Field(default_factory=list)


class ProjectChangedEvent(R):
    project: Project
    removed: bool = False


class BotChangedEvent(R):
    bot: Bot
    removed: bool = False
    chats: list[BotChat] = Field(default_factory=list)  # the bot's open chats (not when removed)


class GroupMessageEvent(R):
    message: BotGroupMessage
    group: BotGroup


class DispatchChangedEvent(R):
    dispatch: Dispatch


class ApprovalEvent(R):
    """v2.8: a worker's permission prompt opened or closed."""

    approval: WorkerApproval


class SettingsChangedEvent(R):
    settings: Settings  # v2.9: all settings
    changed: list[str] = Field(default_factory=list)  # v2.9: the keys this change touched


class AutomationChangedEvent(R):
    automation: Automation
    removed: bool = False


class AutomationRunEvent(R):
    run: AutomationRun


class ConnectorStatusEvent(R):
    status: ConnectorStatus


class ConnectorChangedEvent(R):
    connector: ConnectorConfig
    removed: bool = False


class AccessChangedEvent(R):
    request: AccessRequest


class SuggestionChangedEvent(R):
    suggestion: Suggestion
    removed: bool = False  # v2.4


class BotActivityEntryEvent(R):
    """v2.6: a new line in a bot's activity (bot.activity.list). The older topic "bot.activity"
    keeps meaning the bot chat's turn status."""

    entry: BotActivityEntry


TOPICS: dict[str, type[R]] = {
    "agent.status": AgentStatusEvent,
    "chat.event": ChatEventPush,
    "bot.item.changed": ItemChangedEvent,
    "bot.activity": BotActivityEvent,
    "orchestration.message": OrchestrationMessageEvent,
    "needs_you.changed": NeedsYouChangedEvent,
    "layout.changed": LayoutChangedEvent,
    # additions beyond docs/06 (needed so the TUI can refresh without polling)
    "terminal.changed": TerminalChangedEvent,
    "workspace.updated": WorkspaceEvent,
    "worktree.changed": WorktreeChangedEvent,
    "project.changed": ProjectChangedEvent,
    "activity.changed": ActivityChangedEvent,
    "bot.changed": BotChangedEvent,
    "bot.group.message": GroupMessageEvent,
    "orchestration.dispatch": DispatchChangedEvent,
    # v2.3
    "automation.changed": AutomationChangedEvent,
    "automation.run": AutomationRunEvent,
    "connector.status": ConnectorStatusEvent,
    "connector.changed": ConnectorChangedEvent,
    "bot.access.changed": AccessChangedEvent,
    "bot.suggestion.changed": SuggestionChangedEvent,
    # v2.6
    "bot.activity.entry": BotActivityEntryEvent,
    # v2.8. "orchestration.dispatch" also goes out when a worker closes or its auto_close_at moves.
    "orchestration.approval": ApprovalEvent,
    "settings.changed": SettingsChangedEvent,
    **P5_DATA_TOPICS,  # v2.13
    **R2_DATA_TOPICS,  # v2.15
}


def make_request(req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}


def make_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def make_error(req_id: Any, err: RpcError) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": err.to_json()}


def make_event(topic: str, seq: int, data: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {"topic": topic, "seq": seq, "data": data},
    }


def dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")

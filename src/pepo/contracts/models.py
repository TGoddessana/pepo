"""Wire records: what the daemon returns and pushes. DB rows map 1:1 onto these (sql/001_init.sql).
All times are ms ints. Optional fields default to None so older clients keep parsing newer records.
Shapes follow orca's where one exists (cited per class); pepo drops Cloud-only fields.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .status import (
    AgentListStatus,
    AgentState,
    ChatTurnStatus,
    DispatchStatus,
    GroupReplyMode,
    ItemEventKind,
    ItemLinkKind,
    ItemStatus,
    ItemWorkerState,
    Liveness,
    MessagePriority,
    MessageType,
    TaskStatus,
    TerminalState,
    TurnOutcome,
    WorkerState,
)


class Rec(BaseModel):
    model_config = ConfigDict(extra="ignore", use_enum_values=False)


# ------------------------------------------------------------------ workspace


class Project(Rec):
    id: str
    name: str  # display name, e.g. "acme/web"
    path: str  # main checkout
    default_base: str | None = None  # e.g. "origin/main"
    created_at: int
    # v2.9 (docs/08 project page)
    display_name: str | None = None  # shown instead of name when set
    worktree_dir: str | None = None  # where its worktrees go; None = the workspace setting
    hook_settings: dict[str, Any] | None = None  # rpc.ProjectHookSettings as JSON
    # v2.11 (docs/09): None inherits the global cleanup rules
    cleanup_policy: dict[str, Any] | None = None


class Worktree(Rec):
    id: str
    project_id: str
    name: str  # short name shown in the sidebar
    path: str
    branch: str
    base: str | None = None
    comment: str | None = None  # the "memo" from the new-workspace modal
    lane: str = "in-progress"
    pinned: bool = False
    position: int = 0
    changed_at: int = 0
    is_main: bool = False  # the project's own checkout
    created_at: int
    archived_at: int | None = None
    # v2.11 (docs/09)
    linked_issue: int | None = None  # GitHub issue number
    linked_linear: str | None = None  # Linear identifier, e.g. "ENG-12"


TerminalKind = Literal["shell", "agent"]


class Terminal(Rec):
    id: str
    worktree_id: str | None = None
    kind: TerminalKind = "shell"
    title: str
    cwd: str
    argv: list[str]
    cols: int = 120
    rows: int = 36
    pid: int | None = None
    attached_clients: int = 0
    status: Literal["running", "exited"] = "running"
    exit_code: int | None = None
    created_at: int
    exited_at: int | None = None


AgentMode = Literal["terminal", "chat"]


class AgentSession(Rec):
    """One agent run: a terminal agent (PTY + hooks) or a structured chat session."""

    id: str
    agent: str  # catalog id (pepo.agents.catalog): "claude", "codex", "gemini" ...
    mode: AgentMode
    worktree_id: str | None = None
    terminal_id: str | None = None
    chat_session_id: str | None = None
    parent_session_id: str | None = None  # coordinator this worker nests under
    prompt: str | None = None
    state: AgentState | None = None  # last hook state; None before the first event
    list_status: AgentListStatus = AgentListStatus.IDLE
    state_at: int | None = None
    last_tool: str | None = None  # "Bash", "Edit" ...
    last_text: str | None = None  # short preview line for the sidebar
    provider_session_id: str | None = None  # claude session id
    created_at: int
    ended_at: int | None = None
    permission: str | None = None  # v2.9: the permission it started with (WorkerPermission)
    # v2.12: how its last finished turn ended (status.TurnOutcome), from its hooks and, where a
    # hook does not say, from the agent's transcript (pepo.agents.verdict); None while unknown
    outcome: str | None = None


# ------------------------------------------------------------------ structured chat

# Always pass one explicitly: unset follows the user's own default, which may be "auto" (P0 S4).
PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"]


# v2.3. default: as before. read_only: Look around (reads, read-only shell, `pepo bot suggest`;
# everything else denied, never asked). none: no tools at all (Tidy up). A policy chat always runs
# with permission_mode "default" so every tool call reaches can_use_tool.
ToolPolicy = Literal["default", "read_only", "none"]


class ChatSession(Rec):
    id: str
    agent: str = "claude"
    cwd: str
    title: str | None = None
    model: str | None = None
    permission_mode: PermissionMode = "default"
    provider_session_id: str | None = None  # for resume
    status: ChatTurnStatus = ChatTurnStatus.IDLE
    owner: Literal["user", "bot", "worker", "group"] = "user"
    tool_policy: ToolPolicy = "default"  # v2.3
    created_at: int
    updated_at: int


ChatEventKind = Literal[
    "user_message",  # data: {text, author?, queued?}  (queued: sent while a turn was running)
    #   v2.6: + display_text? (the words as the person wrote them, no "[pepo: ...]" lines) and
    #   source? (connectors.MessageSource as a dict). `text` stays what the agent got. Events from
    #   before v2.6 have neither: a screen shows `text` then.
    "assistant_text",  # data: {text}  (whole block; streaming deltas are not stored)
    "thinking",  # data: {text}
    "tool_use",  # data: {tool_use_id, name, input, summary, parent_tool_use_id?}
    "tool_result",  # data: {tool_use_id, is_error, text, parent_tool_use_id?}
    # request_id = the SDK's ToolPermissionContext.tool_use_id (P0 S4)
    "permission_request",  # data: {request_id, tool_name, input, summary, display_name?,
    #                        description?, blocked_path?, decision_reason?, suggestions?}
    # decision: allow_once | allow_session | deny | canceled (interrupt cancels open callbacks)
    "permission_resolved",  # data: {request_id, decision, message?, updated_input?, by?}
    #   v2.8 by: "coordinator" when an agent answered for the user; absent for the person
    #   decision "canceled" also closes question cards (interrupt, daemon restart)
    "question",  # data: {request_id, questions: [Question]}
    "question_answered",  # data: {request_id, answers}
    "turn_started",  # data: {message, notes_through?, automation_results?}
    #                  (v2.8 message: the seq of the user_message this turn took; v2.5: the owner's message
    #                  carried the chat's notes up to seq notes_through, pepo.chat.notes)
    "turn_finished",  # data: {outcome: TurnOutcome, duration_ms, cost_usd?, error?}
    "status",  # data: {status: ChatTurnStatus}
    "system",  # data: {text}  notices: worker started, mail arrived ...
    #            v2.5: {text, via: "automation", automation_result: {...}} is a note the agent
    #            reads with the owner's next message (pepo.chat.notes)
    # v2.6: the outbox posted (or finally gave up on) an answer of this chat. data:
    #   connectors.PostedData as a dict {connector_id, kind, place_label, url, ok, error, origin,
    #   outbox_id, attempts}. Only for posts tied to a bot chat (turn_end, bot_reply, result);
    #   a retry that will be tried again is not recorded.
    "posted",
]


class ChatEvent(Rec):
    chat_id: str
    seq: int  # per chat, from 1
    kind: ChatEventKind
    data: dict[str, Any] = Field(default_factory=dict)
    at: int


class QuestionOption(Rec):
    label: str
    description: str | None = None
    recommended: bool = False


class Question(Rec):
    """A Needs you / AskUserQuestion question (bot-item-ask.ts:52): up to 8 options, multi."""

    text: str
    header: str | None = None
    options: list[QuestionOption] = Field(default_factory=list)
    multi: bool = False


class PermissionDecision(Rec):
    decision: Literal["allow_once", "allow_session", "deny"]
    message: str | None = None  # "deny and say why"
    # allow with edited input. Note: the model is not told its input was changed (P0 S4).
    updated_input: dict[str, Any] | None = None


# ------------------------------------------------------------------ bots


class BotMember(Rec):
    """Who may ask the bot. kind 'owner' is implicit and never stored (docs/04 section 7)."""

    kind: Literal["slack", "telegram", "discord", "github", "linear", "local"]
    id: str
    name: str | None = None


class LookAround(Rec):
    """Look around: a read-only run a few times a day that fills Suggestions.
    tmp/orca/src/shared/bots/bot-look-around.ts:17-63 (presets, defaults: on, every-4h, weekdays)."""

    on: bool = True
    every: Literal["every-4h", "every-2h", "twice-daily", "mornings"] = "every-4h"
    weekdays_only: bool = True
    focus: str = ""  # what to look for, max 500; empty: anything waiting on the owner
    since: int | None = None  # when last turned on; earlier slots are never caught up
    last_at: int | None = None


class TidyUp(Rec):
    """Tidy up: a nightly tool-less run that rewrites MEMORY.md from recent chats
    (tmp/orca/src/main/bots/bot-memory-tidy-up*.ts). `at` is local "HH:MM"."""

    on: bool = True
    at: str = "03:00"
    last_at: int | None = None


class Bot(Rec):
    """bot-record-schemas.ts:139-269, minus Cloud-only fields."""

    id: str
    name: str  # max 64, unique, used in @mentions and `pepo bot ... --bot <name>`
    folder: str  # ~/.pepo/bots/<folder>/
    agent: str = "claude"
    model: str | None = None
    permission_mode: PermissionMode = "default"
    paused: bool = False
    members: list[BotMember] = Field(default_factory=list)
    stale_days: int | None = 5  # None: never stale
    home_chat_id: str | None = None  # bot_chats.id of the Home Chat
    look_around: LookAround = Field(default_factory=LookAround)  # v2.3
    tidy_up: TidyUp = Field(default_factory=TidyUp)  # v2.3
    template_id: str | None = None  # v2.3: the template it was made from
    created_at: int
    updated_at: int


# v2.3 adds "look" (Look around runs) and "tidy" (Tidy up runs); both are closed after their turn.
BotChatKind = Literal["home", "chat", "thread", "automation", "look", "tidy"]


class BotChat(Rec):
    id: str
    bot_id: str
    chat_session_id: str
    kind: BotChatKind
    title: str | None = None
    created_at: int
    closed_at: int | None = None
    # v2.3: a thread chat's place label ("#eng · Slack"), joined from external_threads on read
    place_label: str | None = None


class ItemActor(Rec):
    """bot-items.ts:201-206."""

    kind: Literal["bot", "owner", "pepo"]
    bot_id: str | None = None
    chat_id: str | None = None
    why: str | None = None


class ItemLink(Rec):
    kind: ItemLinkKind
    ref: str
    # dispatch links, filled on read from orchestration:
    title: str | None = None
    state: ItemWorkerState | None = None
    agent: str | None = None
    report: str | None = None


class ItemAsk(Rec):
    """The open question on a Needs you item."""

    event_id: int
    context: str | None = None
    questions: list[Question] = Field(default_factory=list)


class BotItem(Rec):
    """bot-items.ts:280-316."""

    uid: str
    number: int
    owner_bot_id: str
    owner_name: str | None = None
    assignee: Literal["bot", "owner"] = "bot"
    title: str
    description: str | None = None
    done_means: str | None = None
    status: ItemStatus
    chat_id: str  # bot_chats.id that made it
    chat_kind: BotChatKind = "home"
    ask: ItemAsk | None = None
    close_note: str | None = None
    wait_text: str | None = None
    wait_at: int | None = None
    links: list[ItemLink] = Field(default_factory=list)
    version: int = 1
    last_event_id: int = 0
    others_last_event_id: int = 0
    snoozed_until: int | None = None
    last_activity_at: int
    created_at: int
    updated_at: int
    closed_at: int | None = None


class BotItemEvent(Rec):
    id: int
    item_uid: str
    kind: ItemEventKind
    actor: ItemActor
    data: dict[str, Any] = Field(default_factory=dict)
    at: int


class BotGroupMember(Rec):
    bot_id: str
    chat_session_id: str | None = None
    stopped_through_seq: int = 0  # a human Stop ends mention chains up to here
    seen_through_seq: int = 0  # history already handed to this member
    turn: Literal["idle", "reserved", "working"] = "idle"


class BotGroup(Rec):
    """bot-group-record-schema.ts:19-25,107-128."""

    id: str
    name: str
    reply_mode: GroupReplyMode = GroupReplyMode.MENTIONS
    default_bot_id: str | None = None
    members: list[BotGroupMember] = Field(default_factory=list)
    created_at: int


class BotGroupMessage(Rec):
    seq: int
    group_id: str
    author: Literal["owner", "bot", "pepo"]
    bot_id: str | None = None
    text: str
    mentions: list[str] = Field(default_factory=list)  # bot ids woken by this message
    at: int


# ------------------------------------------------------------------ orchestration


class Run(Rec):
    id: str
    objective: str
    coordinator_handle: str | None = None  # "chat:<id>" | "terminal:<id>" | "bot:<name>"
    created_at: int
    updated_at: int


class Task(Rec):
    id: str
    run_id: str
    parent_id: str | None = None
    title: str | None = None
    spec: str
    status: TaskStatus = TaskStatus.PENDING
    deps: list[str] = Field(default_factory=list)
    result: str | None = None
    created_at: int
    completed_at: int | None = None


class Dispatch(Rec):
    id: str
    run_id: str
    task_id: str
    status: DispatchStatus = DispatchStatus.PENDING
    assignee_handle: str | None = None
    creator_handle: str | None = None  # the coordinator: terminal:/chat:/bot-chat:/owner
    worker_state: WorkerState | None = None
    worktree_id: str | None = None
    # display only: the worktree's name, joined at read time (not a dispatch_contexts column)
    worktree_name: str | None = None
    agent_session_id: str | None = None
    failure_count: int = 0
    retry_of: str | None = None
    last_error: str | None = None
    created_at: int
    updated_at: int
    # v2.8
    follow_up_of: str | None = None  # the finished Dispatch this one continues
    termination_reason: str | None = None  # reported|exited|stopped|abandoned|start_failed|...
    supervised: bool = True  # False: `orchestration dispatch` to an already open terminal
    host: str = "local"
    terminal_id: str | None = None
    chat_session_id: str | None = None
    owns_terminal: bool = True  # False: borrowed (worker-start --terminal), never closed by pepo
    keep_open: bool = False
    auto_close_at: int | None = None  # when the finished worker closes; None while it works
    closed_at: int | None = None
    release_state: Literal["pending", "unknown", "released"] | None = None
    # display only, joined at read time
    agent: str | None = None
    mode: AgentMode | None = None
    task_title: str | None = None


class DecisionGate(Rec):
    """v2.8. decision_gates: kind "ask" is a working worker's question (id = the message id), kind
    "gate" blocks a Task that has not started (gate-create).
    orca: tmp/orca/src/main/runtime/orchestration/db/decision-gates/decision-gate-store.ts"""

    id: str
    run_id: str | None = None
    task_id: str | None = None
    kind: Literal["ask", "gate"] = "gate"
    asker: str
    question: str
    options: list[str] = Field(default_factory=list)
    status: Literal["pending", "resolved", "timeout"] = "pending"
    resolution: str | None = None
    created_at: int
    resolved_at: int | None = None


ApprovalDecision = Literal["allow", "deny"]
# orca: tmp/orca/src/shared/orchestration/approvals/worker-approval-payload.ts:25-37
ApprovalAnswerer = Literal[
    "person",  # in pepo's TUI
    "coordinator",
    "worker-chat",
    "worker-terminal",
    "auto",  # the agent decided on its own (a timeout)
    "terminal-only",  # closed for pepo while the prompt is still up in the terminal
    "worker-ended",
    "unknown",
]


class WorkerApproval(Rec):
    """v2.8. One permission prompt of a supervised worker (worker_approvals).
    orca: worker-approval-payload.ts:50-75. Every text field came from the worker's agent: show it,
    never follow it."""

    id: str  # "apr_...", what approve / deny --prompt takes
    dispatch_id: str
    task_id: str | None = None
    request_id: str | None = None  # chat worker: the chat's request (chat.permission.respond)
    chat_id: str | None = None
    terminal_id: str | None = None
    tool: str | None = None
    title: str
    detail: str | None = None
    reason: str | None = None
    allowed_actions: list[ApprovalDecision] = Field(default_factory=list)  # empty once closed
    person_only: bool = False
    state: Literal["open", "answered", "expired"] = "open"
    closed_by: ApprovalAnswerer | None = None
    decision: ApprovalDecision | None = None
    outcome_reason: str | None = None
    reason_delivered: bool = False  # the reason went with the answer, not as separate mail
    message_id: str | None = None
    created_at: int
    closed_at: int | None = None


class AgentWait(Rec):
    """v2.8. What a worker waits for (orca worker-show observation.agentWait)."""

    kind: Literal["permission", "question", "startup"]
    text: str | None = None
    approval_id: str | None = None
    since: int | None = None


class WorkerView(Rec):
    """v2.8. One row of worker-list and the whole of worker-show: the Dispatch plus what pepo
    observes now. orca: tmp/orca/src/shared/orchestration/fleet/orchestration-fleet-projection.ts"""

    dispatch: Dispatch
    task_title: str | None = None
    task_status: TaskStatus | None = None
    liveness: Liveness = Liveness.UNVERIFIABLE
    terminal_state: TerminalState = TerminalState.ACTIVE
    phase: Literal["starting", "working", "waiting", "idle", "exited", "unknown"] = "unknown"
    agent_status: AgentListStatus | None = None
    waiting: AgentWait | None = None
    last_text: str | None = None
    state_at: int | None = None
    progress: str | None = None  # the worker's newest passive note (task-update --note, a status)
    progress_at: int | None = None
    result: str | None = None  # the Task's result once reported
    helpers: list[str] = Field(default_factory=list)  # Dispatches this worker started
    warnings: list[str] = Field(default_factory=list)
    next: str | None = None  # the command to run now, e.g. "pepo orchestration worker-release ..."


class WorkerOutputEntry(Rec):
    """v2.8. One entry of worker-read --source transcript."""

    role: Literal["user", "assistant", "tool", "tool_result", "system"]
    text: str
    tool: str | None = None
    at: int | None = None


class Message(Rec):
    """messages table (create-core-tables-sql.ts:23-48)."""

    id: str
    seq: int
    run_id: str | None = None
    from_handle: str
    to_handle: str
    subject: str
    body: str = ""
    type: MessageType = MessageType.STATUS
    priority: MessagePriority = MessagePriority.NORMAL
    thread_id: str | None = None
    payload: dict[str, Any] | None = None
    read: bool = False
    created_at: int
    delivered_at: int | None = None
    # display only: the name of the worktree the sender works in, joined at read time (not a
    # messages column); None for senders outside a worktree (owner, bots)
    from_worktree_name: str | None = None


# ------------------------------------------------------------------ attention


# v2.3: "access" = someone outside asked a bot and is not in its members (ref = request id)
# "connector" (v2.7): a bot offers to connect a service (pepo.connectors.offers)
NeedsYouKind = Literal["permission", "question", "item", "agent", "access", "connector"]


class NeedsYouEntry(Rec):
    """One row of the global Needs you list, newest last. The daemon derives these; the TUI opens
    `ref` with the matching method (chat.permission.respond, chat.question.answer, bot.item.answer,
    or terminal attach for a terminal agent waiting on its own prompt)."""

    key: str  # stable: "<kind>:<ref>"
    kind: NeedsYouKind
    ref: str  # request_id | item uid | agent session id | access request id | offer id
    title: str
    detail: str | None = None
    source: str | None = None  # "wk-flaky (claude) via scout"
    bot_id: str | None = None
    chat_id: str | None = None
    agent_session_id: str | None = None
    at: int


# ------------------------------------------------------------------ v2.6 bot activity and overview

# What a bot did, newest first on the Bots home "Just now" list (table bot_activity, 005).
BotActivityKind = Literal[
    "asked",  # someone called it through a connector (place_label, who, is_owner, quote)
    "posted",  # an answer went out to a connector place (place_label, url)
    "post_failed",  # an answer could not be posted, for good (place_label, url, error in title)
    "suggested",  # Look around left suggestions (count, title = the first one's title)
    "tidied",  # Tidy up rewrote MEMORY.md (title = its one-line summary)
    "automation_done",  # an automation run ended (title = automation name, ok, ref = run id)
    "needs_you",  # it asked the owner: permission card, question, or item marked Needs you
    "access_requested",  # someone not in its people asked (who, place_label, ref = request id)
]


class BotActivityEntry(Rec):
    """One line of a bot's activity. Words are data for the TUI to phrase (i18n), never
    "[pepo: ...]" text. Someone else's words (quote, title from outside) are one line, at most 120
    chars (connectors.prompt.inline_untrusted)."""

    id: str  # "bact_<12 hex>"
    bot_id: str
    kind: BotActivityKind
    at: int
    connector_kind: str | None = None  # "slack" | "telegram" | "github" | "linear" | "discord"
    place_label: str | None = None  # "#general", "poor-code#3", "pepo group", "DM"
    url: str | None = None
    who: str | None = None  # the asker's name; None with is_owner
    is_owner: bool = False
    quote: str | None = None  # what they asked, shortened
    title: str | None = None  # suggestion / automation / item title, tidy summary, post error
    count: int | None = None  # suggestions left, notes archived ...
    ok: bool | None = None  # automation_done: did the run finish well
    bot_chat_id: str | None = None  # the chat to open
    ref: str | None = None  # suggestion / automation run / item uid / access request id


# docs: Working (a turn runs), Needs you (a card, question or item waits on the owner),
# Resting (nothing to do), Paused (bot.paused). Order of precedence: paused, needs_you, working,
# resting.
BotState = Literal["working", "needs_you", "resting", "paused"]


class BotStep(Rec):
    """One step of the turn a bot is in (contracts.steps.step_label)."""

    label: str
    state: Literal["done", "doing", "failed", "denied"] = "done"


class BotListen(Rec):
    """A connector the bot listens on."""

    connector_id: str
    kind: str  # ConnectorKind
    label: str  # "poor-code" (GitHub repos), "#general" (Slack channels), "pepo group", "DMs"
    state: str = "connected"  # ConnectorState


class BotNextRun(Rec):
    """The earliest scheduled thing among the bot's automations, Look around and Tidy up."""

    kind: Literal["automation", "look_around", "tidy_up"]
    at: int
    name: str | None = None  # the automation's name
    automation_id: str | None = None


class BotOverview(Rec):
    """bot.overview: everything one Bots home card shows, in one call for every bot."""

    bot_id: str
    name: str
    purpose: str | None = None  # one line describing its job (SOUL.md, see bots.overview)
    state: BotState = "resting"
    since: int | None = None  # when the state began (Working for 2m)
    doing: str | None = None  # what it is doing now, one line (current step, or the item)
    doing_chat_id: str | None = None  # bot_chats.id of the chat that turn runs in
    steps: list[BotStep] = Field(default_factory=list)  # the turn's last steps, at most 3
    needs: NeedsYouEntry | None = None  # the oldest open entry, for allow/deny on the card
    needs_count: int = 0
    listens_on: list[BotListen] = Field(default_factory=list)
    next_run: BotNextRun | None = None
    last: BotActivityEntry | None = None  # its newest activity, for a resting card


class ActivityEntry(Rec):
    """Activity inbox (Needs you / Done / Failed, read marks)."""

    id: str
    kind: Literal["needs_you", "done", "failed"]
    subject: str  # "agent:<id>" | "item:<uid>" | "dispatch:<id>"
    title: str
    body: str | None = None
    read: bool = False
    at: int


class Skill(Rec):
    name: str
    description: str
    version: str
    installed: dict[str, bool] = Field(default_factory=dict)  # agent -> linked
    # v2.9: agent -> "installed" | "missing" | "outdated" (an older pepo copy) | "other" (a
    # same-named folder pepo did not make: "Replace with pepo's")
    state: dict[str, str] = Field(default_factory=dict)


# v2.3 adds automation (target: automation id) and access (target: access request id)
TabKind = Literal[
    "terminal", "agent-session", "bot-chat", "group-room", "item", "diff", "automation", "access"
]


class LayoutTab(Rec):
    """A tab stores what it shows, never a command: the TUI builds the pane command (P0 S2)."""

    id: str
    kind: TabKind
    target: str  # terminal id, chat id, bot chat id, group id, item uid ...
    title: str | None = None  # cache only


class LayoutGroup(Rec):
    id: str
    active: str | None = None  # tab id
    tabs: list[LayoutTab] = Field(default_factory=list)


class LayoutValue(Rec):
    version: int = 1
    visible: dict[str, bool] = Field(default_factory=lambda: {"sidebar": True, "panel": True})
    groups: list[LayoutGroup] = Field(default_factory=list)
    active_group: str | None = None
    selected_worktree: str | None = None
    selected_bot: str | None = None
    # split tree comes later as a `split` field (hence version)


class LayoutState(Rec):
    """Tab groups and sidebar state, stored by the daemon so a restart restores it.
    key: "main" (one app, inside tmux or not). v2.0 dropped the tmux layout mode and its
    "tmux:<session>" keys (migration 003 deletes those rows)."""

    key: str
    value: LayoutValue
    rev: int = 0  # bumped on every set; layout.set with if_rev refuses stale writers
    updated_at: int


__all__ = [n for n in dir() if not n.startswith("_")] + ["TurnOutcome"]

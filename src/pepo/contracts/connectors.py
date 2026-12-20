"""Connectors (contracts v2.3, P3 lanes K L M N): Slack, Telegram, Discord, GitHub and Linear talk to
bots directly from the daemon. No Orca Cloud: who-can-ask is checked here (docs/04 section 7).

The seam, ported from orca's external conversations (MIT, see THIRD_PARTY_NOTICES.md):
- a thread gets its own bot chat (kind "thread"); a DM goes to the bot's Home Chat
  (tmp/orca/src/main/external-conversations/external-conversation-bots.ts:28-55);
- the prompt carries who asked and where ("asked by <name> via <Kind>"; owner writes on GitHub /
  Linear end with "asked by <name> via <Bot>", tmp/orca/src/main/bots/bot-owner-writes.ts:23-44);
- when the turn ends its last assistant text is posted back to the place, through an outbox kept
  on disk so a daemon restart still sends it (tmp/orca/src/main/connector-cloud/
  connector-turn-events.ts:115);
- `pepo bot reply` from a chat whose current turn came from outside posts to that place.

Who may ask: the owner (pepo itself, the TUI, the CLI) always; a person from outside only when
bot.members lists `<kind>:<id>` (tmp/orca/cloud/packages/connector-contract/src/bot-askers.ts:14-26).
Anyone else gets ACCESS_NOTICE and an access request the owner approves or denies.

Flow of one inbound message (lane K's hub, service "connectors"):
  connector (lane K/L/M) -> hub.deliver(IncomingMessage)
    -> bot paused/gone: ignored (a notice says so)
    -> AccessService.check(bot, person) false: AccessService.request(...) + ACCESS_NOTICE, refused
    -> thread chat (find by ExternalThread.key, else BotService.ensure_chat(kind="thread")) or
       the Home Chat for a DM; turn origin recorded; BotService.wake(..., author=label)
    -> ChatService turn end -> last assistant text -> outbox -> Connector.post(...)
  connector -> hub.emit(ConnectorEvent) -> AutomationService.on_event (event triggers)

Secrets: tokens live only in the TokenStore, never in SQLite, settings, logs, events or RPC results.
RPC takes a token in (connector.set-token) and never returns one. `redact()` masks known token
shapes; the daemon log handler runs every record through it.

Fake servers for tests: every connector reads its API base from an env var (API_BASE_ENV); the
real default applies when unset. GitHub runs `gh` (PEPO_GH_BIN overrides the binary, tests point it
at a fake that talks to a fake HTTP server).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

ConnectorKind = Literal["slack", "telegram", "discord", "github", "linear"]
CONNECTOR_KINDS: tuple[str, ...] = ("slack", "telegram", "discord", "github", "linear")
KIND_LABEL = {
    "slack": "Slack",
    "telegram": "Telegram",
    "discord": "Discord",
    "github": "GitHub",
    "linear": "Linear",
}

# Token names each kind keeps in the TokenStore. GitHub uses the owner's `gh auth`, so none.
SECRET_KEYS: dict[str, tuple[str, ...]] = {
    "slack": ("bot_token", "app_token"),  # xoxb- (chat.postMessage), xapp- (Socket Mode)
    "telegram": ("bot_token",),  # from BotFather
    "discord": ("bot_token",),
    "github": (),
    "linear": ("api_key",),  # personal API key, lin_api_...
}

# Real API roots; tests point these env vars at fake servers.
API_BASE_ENV = {
    "slack": "PEPO_SLACK_API_URL",  # default https://slack.com/api
    "telegram": "PEPO_TELEGRAM_API_URL",  # default https://api.telegram.org
    "discord": "PEPO_DISCORD_API_URL",  # default https://discord.com/api/v10
    "linear": "PEPO_LINEAR_API_URL",  # default https://api.linear.app/graphql
}
API_BASE_DEFAULT = {
    "slack": "https://slack.com/api",
    "telegram": "https://api.telegram.org",
    "discord": "https://discord.com/api/v10",
    "linear": "https://api.linear.app/graphql",
}
ENV_GH_BIN = "PEPO_GH_BIN"  # default "gh"
ENV_TOKEN_STORE = "PEPO_TOKEN_STORE"  # "keychain" | "file"; default: keychain on macOS, else file
ENV_POLL_S = "PEPO_CONNECTOR_POLL_S"  # GitHub / Linear poll interval override (tests)

DEFAULT_POLL_S = 60
OUTBOX_RETRY_DELAYS_MS = (2_000, 10_000, 30_000, 120_000, 600_000)  # then every 10 min
OUTBOX_MAX_AGE_MS = 24 * 60 * 60_000  # orca: requests wait up to a day (docs/04 section 3)
POST_MAX_CHARS = {
    "slack": 39_000,
    "telegram": 4_096,
    "discord": 2_000,
    "github": 65_000,
    "linear": 50_000,
}  # longer posts are split by the connector

ACCESS_NOTICE = (
    "I only take requests from people my owner added. I asked my owner to let you in; "
    "please ask them if it is urgent."
)
PAUSED_NOTICE = "I'm paused right now, so I can't take this. Please ask my owner."


def bot_handle(name: str) -> str:
    """The bot's name as a label / mention handle: lower case, runs of anything but a-z 0-9
    become "-". "Scout Bot" -> "scout-bot". Labels are `bot:<handle>`."""
    h = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return h or "bot"


# ------------------------------------------------------------------ records


class _M(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ConnectorConfig(_M):
    """One connection of one bot (table connectors). `settings` holds only non-secret values.
    Every kind: owner_id = the owner's own account on that service (Slack user id, Telegram user
    id, Discord user id, GitHub login, Linear user id); a message from it counts as the owner's
    (always allowed, no "asked by" label). The hub checks it before AccessService.check.
    Keys per kind:
      slack:    team_id, team_name, bot_user_id (learned on connect), channels (list, optional)
      telegram: bot_username, telegram_bot_id (learned on connect)
      discord:  application_id, bot_user_id (learned), guild_ids (list, optional)
      github:   repos (["owner/name"]), label (default "bot:<handle>"),
                mention (default "@<handle>", matched in comment text), login (learned)
      linear:   team_keys (["ENG"]), label (default "bot:<handle>"), viewer_id (learned)
    """

    id: str  # "conn_<12 hex>"
    bot_id: str
    kind: ConnectorKind
    label: str | None = None  # "acme Slack", "@scout_bot"
    settings: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    created_at: int
    updated_at: int


ConnectorState = Literal["off", "needs_token", "connecting", "connected", "error"]


class ConnectorStatus(_M):
    """Live state, not stored (the hub keeps it in memory and publishes connector.status)."""

    connector_id: str
    bot_id: str
    kind: ConnectorKind
    state: ConnectorState
    detail: str | None = None  # error text (redacted) or "polling every 60s"
    since: int
    last_event_at: int | None = None
    has_tokens: bool = False


class Person(_M):
    """Someone outside pepo, as the service vouches for them. `kind` matches BotMember.kind."""

    kind: ConnectorKind
    id: str  # Slack U123 / Telegram numeric id / Discord snowflake / GitHub login / Linear user id
    name: str | None = None

    @property
    def asker(self) -> str:
        return f"{self.kind}:{self.id}"


class Place(_M):
    """Where a message lives and where an answer goes.
    slack:    workspace=team id, channel=channel id, thread=thread_ts (root ts for a new thread)
    telegram: channel=chat id, thread="topic:<message_thread_id>" | "chain:<root message id>" |
              None (a bare number still means a topic); reply_to keeps the msg
    discord:  workspace=guild id (None in DMs), channel=channel id, thread=thread channel id
    github:   workspace="owner/name", channel="issue:<n>" | "pr:<n>"
    linear:   workspace=org id, channel=issue id or key ("ENG-123", from results_to), label key
    """

    connector_id: str
    kind: ConnectorKind
    workspace: str | None = None
    channel: str
    thread: str | None = None
    is_dm: bool = False
    label: str | None = None  # "#eng", "DM", "acme/web#881", "ENG-123"
    url: str | None = None

    @property
    def key(self) -> str:
        """One bot chat per key: a DM has none of its own (Home Chat)."""
        return f"{self.connector_id}|{self.workspace or ''}|{self.channel}|{self.thread or ''}"


class IncomingMessage(_M):
    connector_id: str
    bot_id: str
    place: Place
    person: Person
    text: str
    message_id: str  # service id (Slack ts, Telegram message_id ...), for dedupe and reply_to
    at: int
    mentioned: bool = True  # False: a reply in a thread the bot already owns, without a mention
    files: list[str] = Field(default_factory=list)  # URLs; not downloaded in P3


class ConnectorEvent(_M):
    """Something that may start an automation (automations.EVENT_KINDS)."""

    source: ConnectorKind
    event: str
    connector_id: str
    bot_id: str
    place: Place | None = None
    person: Person | None = None
    text: str | None = None
    label: str | None = None
    url: str | None = None
    at: int
    data: dict[str, Any] = Field(default_factory=dict)


class ExternalThread(_M):
    """Table external_threads: the bot chat a thread is linked to."""

    key: str  # Place.key
    connector_id: str
    bot_id: str
    bot_chat_id: str
    place: Place
    created_at: int
    last_inbound_at: int


OutboxOrigin = Literal["turn_end", "bot_reply", "result", "notice"]


class MessageSource(_M):
    """v2.6: where a chat message came from, for the screen (user_message data.source).
    kind is a ConnectorKind for messages from outside; pepo's own turns use "automation",
    "look_around", "tidy_up", "suggestion", "mail" or "group" (label = automation name ...).
    v2.7: "setup" is a turn pepo starts itself (a new bot's greeting, an answered connector offer);
    a screen shows the bot's answer, not the message."""

    kind: str
    connector_id: str | None = None
    place_label: str | None = None  # Place.label, or "DM"
    url: str | None = None
    asker_name: str | None = None  # Person.name (or id); None for pepo's own turns
    asker: str | None = None  # Person.asker "slack:U123"
    is_owner: bool = False
    mentioned: bool = True  # False: a reply in a thread the bot owns, without a mention
    label: str | None = None  # pepo's own turns: automation / suggestion title


class PostedData(_M):
    """v2.6: data of a "posted" chat event."""

    connector_id: str
    kind: str  # ConnectorKind
    place_label: str | None = None
    url: str | None = None
    ok: bool
    error: str | None = None  # redacted, at most 300 chars; set when ok is False
    origin: OutboxOrigin
    outbox_id: str
    attempts: int = 1


class OutboxEntry(_M):
    """One post waiting to go out: a JSON file PEPO_HOME/connectors/outbox/<id>.json (0600, dir
    0700), written atomically before the first try and removed after the service accepted it.
    A daemon start sends every file left there (older than OUTBOX_MAX_AGE_MS: dropped, logged)."""

    id: str  # "out_<12 hex>"
    connector_id: str
    place: Place
    text: str
    origin: OutboxOrigin
    reply_to: str | None = None
    bot_chat_id: str | None = None
    person: Person | None = None  # notice: shown only to them where the service can
    attempts: int = 0
    next_try_at: int = 0
    last_error: str | None = None
    created_at: int


AccessStatus = Literal["pending", "approved", "denied"]


class AccessRequest(_M):
    """Someone not in bot.members asked (table access_requests). One pending row per
    (bot, person); a repeat bumps `count` and keeps the newest text."""

    id: str  # "acc_<12 hex>"
    bot_id: str
    connector_id: str
    person: Person
    place: Place
    text: str
    status: AccessStatus = "pending"
    count: int = 1
    created_at: int
    updated_at: int
    decided_at: int | None = None


SuggestionStatus = Literal["new", "started", "dismissed"]
SUGGESTION_LIMITS = {"title": 80, "why": 400, "ask": 2000, "per_run": 5, "shown": 3}


class Suggestion(_M):
    """Look around's output (table bot_suggestions; tmp/orca/src/shared/bots/bot-look-around.ts:
    107-115). Start sends `ask` to the bot's Home Chat as the owner."""

    id: str  # "sug_<12 hex>"
    bot_id: str
    title: str
    why: str | None = None
    ask: str
    link: str | None = None
    status: SuggestionStatus = "new"
    created_at: int
    decided_at: int | None = None


# ------------------------------------------------------------------ redaction

_TOKEN_PATTERNS = [
    re.compile(r"xox[abprs]-[A-Za-z0-9-]{8,}"),  # Slack bot/user tokens
    re.compile(r"xapp-[A-Za-z0-9-]{8,}"),  # Slack app-level tokens
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot tokens
    # ... also inside a Bot API URL path, where \b fails after "bot"
    # tmp/orca/src/main/telegram/telegram-api-types.ts:140-144
    re.compile(r"(bot)\d{5,15}:[A-Za-z0-9_-]{20,}"),
    re.compile(
        r"\b[MNO][A-Za-z0-9_-]{22,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,40}\b"
    ),  # Discord
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),  # GitHub
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\blin_(?:api|oauth)_[A-Za-z0-9]{20,}\b"),  # Linear
    re.compile(r"(?i)(authorization:\s*(?:bearer|bot)\s+)[^\s\"']+"),
]


def redact(text: str) -> str:
    """Mask anything shaped like a connector token. Use on every log line and error text."""
    for pat in _TOKEN_PATTERNS:
        if pat.groups:
            text = pat.sub(lambda m: m.group(1) + "***", text)
        else:
            text = pat.sub("***", text)
    return text


# ------------------------------------------------------------------ interfaces


class ConnectorPostError(Exception):
    """Connector.post failed. retryable False (unknown channel, not in channel, token revoked)
    drops the outbox entry; True keeps it for the next try."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(redact(message))
        self.retryable = retryable


@runtime_checkable
class TokenStore(Protocol):
    """Secrets by (connector id, key name). Backends (lane K, pepo/connectors/tokens.py):
    - "keychain" (macOS): `security add-generic-password -U -s <service> -a <connector>/<key>
      -w <value>` fed to `security -i` on stdin (never in argv, where `ps` would show it), service
      "pepo:" + str(PEPO_HOME), so test homes never meet the real one; read back with
      `find-generic-password -w`;
    - "file": PEPO_HOME/secrets/tokens.json, mode 0600, dir 0700, written atomically.
    Default: keychain on macOS when /usr/bin/security exists, else file. ENV_TOKEN_STORE
    overrides; tests always use "file" (tests/conftest.py)."""

    backend: str

    def get(self, connector_id: str, key: str) -> str | None: ...

    def set(self, connector_id: str, key: str, value: str) -> None: ...

    def delete(self, connector_id: str, key: str | None = None) -> None:
        """key None: every key of that connector."""
        ...

    def has(self, connector_id: str, key: str) -> bool: ...


class ConnectorContext(Protocol):
    """What the hub gives a connector (lane K implements, lanes K L M use)."""

    config: ConnectorConfig
    tokens: TokenStore
    bot_name: str | None  # v2.4: the bot's current name (labels, mentions, "asked by" lines)

    def api_base(self) -> str: ...  # API_BASE_ENV override or API_BASE_DEFAULT

    async def deliver(self, msg: IncomingMessage) -> str:
        """Hand an inbound message to the seam. Returns "started" | "queued" | "refused" |
        "ignored". Connectors call it for DMs, mentions and replies in threads the bot owns
        (`owns_thread`); everything else is at most an event."""
        ...

    def emit(self, ev: ConnectorEvent) -> None: ...

    def owns_thread(self, place: Place) -> bool:
        """True when this place already has a bot chat (external_threads row)."""
        ...

    def set_status(self, state: ConnectorState, detail: str | None = None) -> None: ...

    def update_settings(self, **learned: Any) -> None:
        """Store values learned on connect (bot_user_id, login ...) into config.settings."""
        ...

    def seen(self, key: str) -> bool:
        """Dedupe across restarts: True if `key` was marked before. Kept in connector_cursors."""
        ...

    def mark_seen(self, key: str) -> None: ...

    def cursor(self, name: str) -> str | None: ...  # poll cursors (update_id, since ...)

    def set_cursor(self, name: str, value: str) -> None: ...


class Connector(Protocol):
    """One running connection. Each kind is a package pepo.connectors.<kind> exposing
    `make(ctx: ConnectorContext) -> Connector` (the hub imports it on demand; a missing package
    means the kind is not available yet)."""

    async def start(self) -> None:
        """Begin receiving (WebSocket / long-poll / polling task) and return; reconnects itself
        with backoff, reporting through ctx.set_status. Missing tokens: set_status(needs_token)."""
        ...

    async def stop(self) -> None: ...

    async def post(self, place: Place, text: str, *, reply_to: str | None = None) -> str:
        """Post `text` as the bot (Slack app, Telegram bot, Discord bot) or as the owner (GitHub,
        Linear). Returns the service's message id. Raises ConnectorPostError."""
        ...

    async def notice(self, place: Place, person: Person, text: str) -> None:
        """Tell one person something (Slack chat.postEphemeral; others: a reply)."""
        ...

    async def check(self) -> ConnectorStatus:
        """One live call that proves the tokens work (auth.test, getMe, users/@me, gh api user,
        viewer). Used by `pepo connectors test` and after set-token."""
        ...


class ConnectorHub(Protocol):
    """service('connectors'), lane K."""

    async def deliver(self, msg: IncomingMessage) -> str: ...

    def emit(self, ev: ConnectorEvent) -> None: ...

    async def post(
        self,
        connector_id: str,
        place: Place,
        text: str,
        *,
        origin: OutboxOrigin,
        reply_to: str | None = None,
        bot_chat_id: str | None = None,
        person: Person | None = None,
    ) -> OutboxEntry:
        """Durable: written to the outbox first, then tried at once in the background."""
        ...

    async def reply_from_chat(self, bot_chat_id: str, text: str, files: list[str]) -> Place | None:
        """`pepo bot reply` routing: post to the place the chat's current turn came from (a
        thread chat's place, or the DM that opened the Home Chat's running turn). None when the
        turn did not come from outside; then the reply stays a chat note only."""
        ...

    def origin_of(self, chat_session_id: str) -> Place | None: ...

    def statuses(self) -> list[ConnectorStatus]: ...

    def get(self, connector_id: str) -> ConnectorConfig: ...

    def list(self, bot_id: str | None = None) -> list[ConnectorConfig]: ...


class AccessService(Protocol):
    """service('access'), lane N. Who may ask, and requests from people not listed."""

    def check(self, bot_id: str, person: Person) -> bool: ...

    async def request(
        self, *, bot_id: str, connector_id: str, person: Person, place: Place, text: str
    ) -> AccessRequest: ...


class AutomationService(Protocol):
    """service('automations'), lane J."""

    def on_event(self, ev: ConnectorEvent) -> None:
        """Start every enabled automation whose `on` rule matches (and end a matching wait)."""
        ...

    def add_tick_listener(self, fn: Callable[[int], Awaitable[None] | None]) -> None:
        """fn(now_ms) on every scheduler tick (Look around and Tidy up use it, lane N)."""
        ...

    async def tick(self, now: int | None = None) -> None:
        """One scheduler pass (tests call it directly with a chosen `now`)."""
        ...

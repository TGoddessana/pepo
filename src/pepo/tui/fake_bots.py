"""v2.6-shaped fake data for the Bots screens (shared skeleton): the canvas's three bots (scout
working, mina needing you, herald resting), their activity, one GitHub thread chat with
display_text / source / folded steps / posted, and the template catalog.

Lanes P (Bots home), Q (chat) and R (New bot) build against this before lane O's daemon side
lands. Records are dumped contract models, so a shape change breaks here first.

    client = FakeClient(demo_data())
    install(client, now_ms=DEMO_NOW)      # adds bot.* / chat.history / connectors.* handlers
    install(client, now_ms=DEMO_NOW, bots_on=False)   # the no-bots state (New bot intro)
"""

from __future__ import annotations

from typing import Any

from pepo.contracts.connectors import (
    ConnectorConfig,
    ConnectorStatus,
    MessageSource,
    PostedData,
)
from pepo.contracts.models import (
    Bot,
    BotActivityEntry,
    BotChat,
    BotListen,
    BotNextRun,
    BotOverview,
    BotStep,
    ChatEvent,
    ChatSession,
    NeedsYouEntry,
)
from pepo.contracts.rpc import dump

M = 60_000
H = 60 * M

SCOUT, MINA, HERALD = "bot-scout", "bot-mina", "bot-herald"
THREAD_CHAT = "bc-scout-pc2"  # bot_chats.id of scout's GitHub thread chat
THREAD_SESSION = "chat-scout-pc2"  # its chat session id
MINA_CHAT = "bc-mina-tg"
MINA_SESSION = "chat-mina-tg"


def bots(now: int) -> list[Bot]:
    return [
        Bot(
            id=SCOUT,
            name="scout",
            folder="scout",
            home_chat_id="bc-scout-home",
            created_at=now - 50 * H,
            updated_at=now - 2 * M,
            template_id="pr-review",
        ),
        Bot(
            id=MINA,
            name="mina",
            folder="mina",
            home_chat_id="bc-mina-home",
            created_at=now - 40 * H,
            updated_at=now - 4 * M,
        ),
        Bot(
            id=HERALD,
            name="herald",
            folder="herald",
            home_chat_id="bc-herald-home",
            created_at=now - 30 * H,
            updated_at=now - 6 * H,
        ),
    ]


def chats(now: int) -> list[BotChat]:
    return [
        BotChat(
            id="bc-scout-home",
            bot_id=SCOUT,
            chat_session_id="chat-scout-home",
            kind="home",
            created_at=now - 50 * H,
        ),
        BotChat(
            id=THREAD_CHAT,
            bot_id=SCOUT,
            chat_session_id=THREAD_SESSION,
            kind="thread",
            title="example-dev/poor-code#2 · GitHub",
            place_label="poor-code#2 · GitHub",
            created_at=now - 10 * M,
        ),
        BotChat(
            id="bc-mina-home",
            bot_id=MINA,
            chat_session_id="chat-mina-home",
            kind="home",
            created_at=now - 40 * H,
        ),
        BotChat(
            id=MINA_CHAT,
            bot_id=MINA,
            chat_session_id=MINA_SESSION,
            kind="thread",
            title="pepo group · Telegram",
            place_label="pepo group · Telegram",
            created_at=now - 5 * M,
        ),
        BotChat(
            id="bc-herald-home",
            bot_id=HERALD,
            chat_session_id="chat-herald-home",
            kind="home",
            created_at=now - 30 * H,
        ),
    ]


def needs(now: int) -> list[NeedsYouEntry]:
    return [
        NeedsYouEntry(
            key="permission:req-mina-1",
            kind="permission",
            ref="req-mina-1",
            title="mina wants to run a command",
            detail="gh issue list --label bug",
            source="pepo group · Telegram via mina",
            bot_id=MINA,
            chat_id=MINA_SESSION,
            at=now - 2 * M,
        )
    ]


def overview(now: int) -> list[BotOverview]:
    listens_scout = [
        BotListen(connector_id="conn-gh", kind="github", label="poor-code"),
        BotListen(connector_id="conn-sl", kind="slack", label="#general"),
    ]
    return [
        BotOverview(
            bot_id=SCOUT,
            name="scout",
            purpose="Reviews pull requests",
            state="working",
            since=now - 2 * M,
            doing="Reading the README of poor-code#2 to answer you there",
            doing_chat_id=THREAD_CHAT,
            steps=[
                BotStep(label="Read the issue"),
                BotStep(label="Checked the README"),
                BotStep(label="Writing the answer", state="doing"),
            ],
            listens_on=listens_scout,
            next_run=BotNextRun(kind="look_around", at=now + 2 * H),
        ),
        BotOverview(
            bot_id=MINA,
            name="mina",
            purpose="Answers support questions",
            state="needs_you",
            since=now - 2 * M,
            doing="Wants to run one command to answer a question in the Telegram group",
            doing_chat_id=MINA_CHAT,
            needs=needs(now)[0],
            needs_count=1,
            listens_on=[BotListen(connector_id="conn-tg", kind="telegram", label="pepo group")],
        ),
        BotOverview(
            bot_id=HERALD,
            name="herald",
            purpose="Writes release notes",
            state="resting",
            listens_on=[BotListen(connector_id="conn-tg2", kind="telegram", label="pepo group")],
            next_run=BotNextRun(
                kind="automation",
                at=now + 26 * H,
                name="Weekly summary",
                automation_id="auto-weekly",
            ),
            last=BotActivityEntry(
                id="bact_t1",
                bot_id=HERALD,
                kind="tidied",
                at=now - 13 * H,
                title="Archived 2 finished notes",
                count=2,
            ),
        ),
    ]


def activity(now: int) -> list[BotActivityEntry]:
    return [
        BotActivityEntry(
            id="bact_5",
            bot_id=SCOUT,
            kind="asked",
            at=now - 2 * M,
            connector_kind="slack",
            place_label="#general",
            is_owner=True,
            quote="check the poor-code README",
            bot_chat_id="bc-scout-home",
        ),
        BotActivityEntry(
            id="bact_4",
            bot_id=MINA,
            kind="asked",
            at=now - 4 * M,
            connector_kind="telegram",
            place_label="pepo group",
            who="Dana",
            quote="is the bug list up to date?",
            bot_chat_id=MINA_CHAT,
        ),
        BotActivityEntry(
            id="bact_3",
            bot_id=SCOUT,
            kind="posted",
            at=now - 21 * M,
            connector_kind="github",
            place_label="poor-code#3",
            url="https://github.com/example-dev/poor-code/issues/3",
        ),
        BotActivityEntry(
            id="bact_2",
            bot_id=HERALD,
            kind="suggested",
            at=now - 2 * H,
            count=1,
            title="Pick the repos to review",
        ),
        BotActivityEntry(
            id="bact_1",
            bot_id=HERALD,
            kind="automation_done",
            at=now - 7 * H,
            title="Morning summary",
            ok=True,
            ref="run-1",
        ),
    ]


def connectors(now: int) -> tuple[list[ConnectorConfig], list[ConnectorStatus]]:
    cfgs = [
        ConnectorConfig(
            id="conn-gh",
            bot_id=SCOUT,
            kind="github",
            label="poor-code",
            settings={"repos": ["example-dev/poor-code"], "owner_id": "example-dev"},
            created_at=now - 50 * H,
            updated_at=now - 50 * H,
        ),
        ConnectorConfig(
            id="conn-sl",
            bot_id=SCOUT,
            kind="slack",
            label="Tuckit",
            settings={"channels": ["#general"]},
            created_at=now - 50 * H,
            updated_at=now - 50 * H,
        ),
        ConnectorConfig(
            id="conn-tg",
            bot_id=MINA,
            kind="telegram",
            label="@mina_bot",
            created_at=now - 40 * H,
            updated_at=now - 40 * H,
        ),
    ]
    sts = [
        ConnectorStatus(
            connector_id=c.id,
            bot_id=c.bot_id,
            kind=c.kind,
            state="connected",
            since=now - H,
            has_tokens=True,
        )
        for c in cfgs
    ]
    return cfgs, sts


def thread_events(now: int) -> list[ChatEvent]:
    """scout's GitHub thread: the owner's question (with the agent text keeping its pepo lines),
    three steps (allowed once, done, denied with a reason), the answer, posted, then a pending
    read-only permission card."""
    src = MessageSource(
        kind="github",
        connector_id="conn-gh",
        place_label="poor-code#2",
        url="https://github.com/example-dev/poor-code/issues/2",
        asker_name="example-dev",
        asker="github:example-dev",
        is_owner=True,
    )
    words = "What is the first line of this repo's README? One sentence, please."
    agent_text = (
        "[pepo: your owner wrote via GitHub in example-dev/poor-code#2:]\n" + words + "\n"
        "[pepo: link: https://github.com/example-dev/poor-code/issues/2]\n"
        "[pepo: when this turn ends, your last message is posted back there as your answer.]"
    )
    t0 = now - 10 * M
    raw: list[tuple[str, dict[str, Any], int]] = [
        (
            "user_message",
            {
                "text": agent_text,
                "author": "you via GitHub",
                "display_text": words,
                "source": dump(src),
            },
            t0,
        ),
        ("turn_started", {}, t0),
        (
            "tool_use",
            {
                "tool_use_id": "tu1",
                "name": "Bash",
                "summary": "gh api ...",
                "input": {
                    "command": "gh api repos/example-dev/poor-code/readme -H "
                    '"Accept: application/vnd.github.raw" | head -n 5',
                    "description": "Fetched the README from GitHub",
                },
            },
            t0 + 1000,
        ),
        (
            "permission_request",
            {
                "request_id": "tu1",
                "tool_name": "Bash",
                "summary": "gh api",
                "input": {"command": "gh api repos/example-dev/poor-code/readme"},
            },
            t0 + 1100,
        ),
        ("permission_resolved", {"request_id": "tu1", "decision": "allow_once"}, t0 + 60_000),
        ("tool_result", {"tool_use_id": "tu1", "is_error": False, "text": ""}, t0 + 61_000),
        (
            "tool_use",
            {
                "tool_use_id": "tu2",
                "name": "Bash",
                "summary": "gh api ...",
                "input": {
                    "command": "gh api repos/example-dev/poor-code/readme --jq .size",
                    "description": "Checked the file size",
                },
            },
            t0 + 62_000,
        ),
        ("tool_result", {"tool_use_id": "tu2", "is_error": False, "text": "0"}, t0 + 63_000),
        (
            "tool_use",
            {
                "tool_use_id": "tu3",
                "name": "Bash",
                "summary": "gh api ...",
                "input": {
                    "command": "gh api repos/example-dev/poor-code/contents",
                    "description": "One more check",
                },
            },
            t0 + 64_000,
        ),
        (
            "permission_request",
            {
                "request_id": "tu3",
                "tool_name": "Bash",
                "summary": "gh api",
                "input": {"command": "gh api repos/example-dev/poor-code/contents"},
            },
            t0 + 64_100,
        ),
        (
            "permission_resolved",
            {"request_id": "tu3", "decision": "deny", "message": "It's empty, answer now"},
            t0 + 400_000,
        ),
        (
            "tool_result",
            {"tool_use_id": "tu3", "is_error": True, "text": "denied: It's empty, answer now"},
            t0 + 400_100,
        ),
        (
            "assistant_text",
            {"text": "README.md is empty (0 bytes), so it has no first line."},
            t0 + 480_000,
        ),
        (
            "turn_finished",
            {"outcome": "success", "duration_ms": 480_000, "cost_usd": 0.01},
            t0 + 480_100,
        ),
        (
            "posted",
            dump(
                PostedData(
                    connector_id="conn-gh",
                    kind="github",
                    place_label="poor-code#2",
                    url="https://github.com/example-dev/poor-code/issues/2",
                    ok=True,
                    origin="turn_end",
                    outbox_id="out_1",
                )
            ),
            t0 + 482_000,
        ),
        ("user_message", {"text": "Which open PRs are there?"}, now - 60_000),
        ("turn_started", {}, now - 60_000),
        (
            "tool_use",
            {
                "tool_use_id": "tu4",
                "name": "Bash",
                "summary": "gh pr list",
                "input": {
                    "command": "gh pr list --repo example-dev/poor-code",
                    "description": "List the open pull requests",
                },
            },
            now - 50_000,
        ),
        (
            "permission_request",
            {
                "request_id": "tu4",
                "tool_name": "Bash",
                "summary": "gh pr list",
                "input": {"command": "gh pr list --repo example-dev/poor-code"},
            },
            now - 49_000,
        ),
    ]
    return [
        ChatEvent(chat_id=THREAD_SESSION, seq=i + 1, kind=k, data=d, at=at)  # type: ignore[arg-type]
        for i, (k, d, at) in enumerate(raw)
    ]


def templates() -> list[dict[str, Any]]:
    """bot.template.list with the v2.6 Comes with fields, from the real catalog, in the daemon's
    own shape (bots/templates/rpc.as_record: schedules are "when: what", events their names)."""
    from pepo.bots.templates import list_templates
    from pepo.bots.templates.rpc import as_record

    return [dump(as_record(tp)) for tp in list_templates()]


SETUP = {"kind": "setup"}


def install(client: Any, *, now_ms: int, bots_on: bool = True) -> None:
    """Add the Bots screens' methods to a FakeClient. bots_on=False: no bots at all."""
    now = now_ms
    the_bots = bots(now) if bots_on else []
    the_chats = chats(now) if bots_on else []
    cfgs, sts = connectors(now) if bots_on else ([], [])
    if bots_on:
        client.needs_you.extend(needs(now))
    session = ChatSession(
        id=THREAD_SESSION,
        cwd="/tmp/scout",
        title="poor-code#2 · GitHub",
        owner="bot",
        status="waiting",
        created_at=now - 10 * M,
        updated_at=now,
    )
    events = thread_events(now)

    def bot_get(p: dict[str, Any]) -> dict[str, Any]:
        ref = p.get("bot")
        b = next(x for x in the_bots if ref in (x.id, x.name))
        return {
            "bot": dump(b),
            "chats": [dump(c) for c in the_chats if c.bot_id == b.id],
            "needs_you": 1 if b.id == MINA else 0,
            "working": 1 if b.id == SCOUT else 0,
            # the sidebar's state word agrees with bot.overview (scout is working on the thread)
            "chat_status": {THREAD_SESSION: "working"} if b.id == SCOUT else {},
        }

    def folder_of(chat_id: str) -> str:
        """A bot chat runs in its bot's home folder (chat_view finds the bot by the cwd)."""
        bc = next((c for c in the_chats if c.chat_session_id == chat_id), None)
        bot_id = bc.bot_id if bc else chat_id.removeprefix("cs-")
        b = next((x for x in the_bots if x.id == bot_id), None)
        return f"/tmp/{b.folder}" if b else session.cwd

    def history(p: dict[str, Any]) -> dict[str, Any]:
        after = int(p.get("after_seq", 0))
        cid = p.get("chat_id") or ""
        evs = events if cid == THREAD_SESSION else greetings.get(cid, [])
        update: dict[str, Any] = {"id": cid, "cwd": folder_of(cid)}
        if cid != THREAD_SESSION:
            update.update(title="Home Chat", status="idle")
        return {
            "chat": dump(ChatSession.model_validate({**session.model_dump(), **update})),
            "events": [dump(e) for e in evs if e.seq > after],
        }

    def act(p: dict[str, Any]) -> dict[str, Any]:
        ents = activity(now) if bots_on else []
        ref = p.get("bot")
        if ref:
            ids = {b.id for b in the_bots if ref in (b.id, b.name)}
            ents = [e for e in ents if e.bot_id in ids]
        if p.get("before") is not None:
            ents = [e for e in ents if e.at < int(p["before"])]
        return {"entries": [dump(e) for e in ents[: int(p.get("limit", 20))]]}

    made: list[str] = []
    greetings: dict[str, list[ChatEvent]] = {}  # Home Chats of bots made in the demo

    def create(p: dict[str, Any]) -> dict[str, Any]:
        name = p.get("name") or "bot"
        bot = Bot(
            id=f"bot-new{len(made) + 1}", name=name, folder=name, created_at=now, updated_at=now
        )
        made.append(bot.id)
        the_bots.append(bot)
        return dump(bot)

    def chat_open(p: dict[str, Any]) -> dict[str, Any]:
        home = p.get("kind", "home") == "home"
        bc = home and next(
            (c for c in the_chats if c.bot_id == p["bot"] and c.kind == "home"), None
        )
        if not bc:
            ref = p["bot"] if home else f"{p['bot']}-{len(the_chats)}"
            bc = BotChat(
                id=f"bc-{ref}",
                bot_id=p["bot"],
                chat_session_id=f"cs-{ref}",
                kind="home" if home else "chat",
                title="Home Chat" if home else None,
                created_at=now,
            )
            the_chats.append(bc)
        cs = ChatSession.model_validate(
            {
                **session.model_dump(),
                "id": bc.chat_session_id,
                "title": bc.title,
                "status": "idle",
                "cwd": folder_of(bc.chat_session_id),
            }
        )
        return {"bot_chat": dump(bc), "chat": dump(cs)}

    def kickoff(p: dict[str, Any]) -> dict[str, Any]:
        """A new bot's greeting, and (demo) an offer to connect GitHub right after it."""
        res = chat_open(p)
        cid = res["bot_chat"]["chat_session_id"]
        offer = {"offer_id": f"offer-{cid}", "kind": "github"}
        raw: list[tuple[str, dict[str, Any]]] = [
            ("user_message", {"text": "[pepo: ...]", "display_text": "", "source": SETUP}),
            ("turn_started", {}),
            ("assistant_text", {"text": "Hi! Which repository should I look at first?"}),
            ("turn_finished", {"outcome": "success", "duration_ms": 2000}),
            ("system", {"text": "offers to connect GitHub", "connector_offer": offer}),
        ]
        greetings[cid] = [
            ChatEvent(chat_id=cid, seq=i + 1, kind=k, data=d, at=now)  # type: ignore[arg-type]
            for i, (k, d) in enumerate(raw)
        ]
        return res

    def conn_add(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "conn_demo",
            "bot_id": p.get("bot", ""),
            "kind": p.get("kind", "github"),
            "settings": p.get("settings", {}),
            "enabled": True,
            "created_at": now,
            "updated_at": now,
        }

    def conn_status(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "connector_id": p.get("connector_id", "conn_demo"),
            "bot_id": made[-1] if made else "",
            "kind": "github",
            "state": "connected",
            "detail": None,
            "since": now,
            "has_tokens": True,
        }

    def ov(p: dict[str, Any]) -> dict[str, Any]:
        rows = overview(now) if bots_on else []
        ref = p.get("bot")
        if ref:
            rows = [r for r in rows if ref in (r.bot_id, r.name)]
        return {"bots": [dump(r) for r in rows], "at": now}

    client.handlers.update(
        {
            "bot.list": lambda p: {"bots": [dump(b) for b in the_bots]},
            "bot.get": bot_get,
            "bot.overview": ov,
            "bot.activity.list": act,
            "bot.template.list": lambda p: {"templates": templates()},
            "chat.history": history,
            "connectors.list": lambda p: {
                "connectors": [dump(c) for c in cfgs if not p.get("bot") or c.bot_id == p["bot"]],
                "statuses": [dump(s) for s in sts],
            },
            "chat.permission.respond": lambda p: {"ok": True},
            # New bot (screens/new_bot.py): a bot is made and greets; a connector is connected
            "bot.create": create,
            "bot.chat.open": chat_open,
            "bot.kickoff": kickoff,
            "connectors.resolve-offer": lambda p: {"ok": True},
            "connectors.add": conn_add,
            "connectors.update": lambda p: conn_add({"bot": made[-1] if made else "", **p}),
            "connectors.set-token": conn_status,
            "connectors.test": conn_status,
        }
    )

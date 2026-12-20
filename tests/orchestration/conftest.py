"""Fakes for orchestration unit tests: FakeDaemon + in-memory pty/agents/workspace/chat/bots."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import AgentSession, Bot, BotChat, Worktree
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon


class FakePty:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes]] = []
        self.closed: list[str] = []
        self.screens: dict[str, list[str]] = {}  # terminal id -> what snapshot() shows

    async def close(self, terminal_id: str) -> None:
        self.closed.append(terminal_id)

    def snapshot(self, terminal_id: str) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(lines=list(self.screens.get(terminal_id, [])), title=None)

    async def send(self, terminal_id: str, data: bytes) -> None:
        self.sent.append((terminal_id, data))

    def typed(self, terminal_id: str) -> str:
        return b"".join(d for t, d in self.sent if t == terminal_id).decode()


class FakeWorkspace:
    def __init__(self, d: FakeDaemon, root) -> None:
        self.d = d
        self.root = root
        self.created: list[dict[str, Any]] = []
        with d.store.tx() as c:
            c.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES ('prj_1','acme',?,?)",
                (str(root / "acme"), now_ms()),
            )

    def add(self, wid: str, name: str, project_id: str = "prj_1") -> Worktree:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        with self.d.store.tx() as c:
            c.execute(
                "INSERT INTO worktrees(id, project_id, name, path, branch, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (wid, project_id, name, str(path), name, now_ms()),
            )
        return self.get_worktree(wid)

    def get_worktree(self, worktree_id: str) -> Worktree | None:
        row = self.d.store.conn.execute(
            "SELECT * FROM worktrees WHERE id=?", (worktree_id,)
        ).fetchone()
        return Worktree.model_validate(dict(row)) if row else None

    async def create_worktree(self, *, project_id: str, name: str, **kw: Any) -> Worktree:
        self.created.append({"project_id": project_id, "name": name, **kw})
        return self.add(new_id("worktree"), name, project_id)


class FakeAgents:
    def __init__(self, d: FakeDaemon) -> None:
        self.d = d
        self.launched: list[dict[str, Any]] = []
        self.stopped: list[str] = []
        self.fail_next = False

    def add(
        self,
        *,
        worktree_id: str,
        mode: str = "terminal",
        parent: str | None = None,
        prompt: str | None = None,
        chat_id: str | None = None,
    ) -> AgentSession:
        sid = new_id("agent_session")
        tid = new_id("terminal") if mode == "terminal" else None
        with self.d.store.tx() as c:
            if tid:
                c.execute(
                    "INSERT INTO terminals(id, worktree_id, kind, title, cwd, argv, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (tid, worktree_id, "agent", "fake", "/", "[]", now_ms()),
                )
            c.execute(
                "INSERT INTO agent_sessions(id, agent, mode, worktree_id, terminal_id,"
                " parent_session_id, prompt, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (sid, "fake", mode, worktree_id, tid, parent, prompt, now_ms()),
            )
            if chat_id:
                c.execute(
                    "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES (?,?,?,?)",
                    (chat_id, "/", now_ms(), now_ms()),
                )
                c.execute("UPDATE agent_sessions SET chat_session_id=? WHERE id=?", (chat_id, sid))
        return self.get(sid)

    def get(self, sid: str) -> AgentSession:
        row = self.d.store.conn.execute("SELECT * FROM agent_sessions WHERE id=?", (sid,))
        return AgentSession.model_validate(dict(row.fetchone()))

    async def launch(self, **kw: Any) -> AgentSession:
        if self.fail_next:
            self.fail_next = False
            raise RpcError(ErrorCode.UNAVAILABLE, "fake agent missing")
        self.launched.append(kw)
        chat_id = new_id("chat_session") if kw["mode"] == "chat" else None
        return self.add(
            worktree_id=kw["worktree_id"],
            mode=kw["mode"],
            parent=kw.get("parent_session_id"),
            prompt=kw.get("prompt"),
            chat_id=chat_id,
        )

    async def stop(self, sid: str) -> None:
        self.stopped.append(sid)

    def end_chat(self, sid: str) -> None:
        """v2.8: a closed chat worker's row ends, as AgentManager.end_chat does."""
        self._ended(sid, now_ms())

    def revive_chat(self, sid: str) -> None:
        self._ended(sid, None)

    def _ended(self, sid: str, at: int | None) -> None:
        with self.d.store.tx() as c:
            c.execute("UPDATE agent_sessions SET ended_at=? WHERE id=?", (at, sid))
        self.d.publish(
            "agent.status", {"agent": self.get(sid).model_dump(mode="json"), "transition": None}
        )

    def prompt_answered(self, sid: str) -> bool:
        self.answered = [*getattr(self, "answered", []), sid]
        return True

    def set_state(
        self, sid: str, state: str, *, transition: str | None = None, ended: bool = False
    ) -> None:
        """Move an agent like hooks would and publish agent.status."""
        lst = {"working": "working", "done": "done", "waiting": "waiting"}.get(state, "idle")
        with self.d.store.tx() as c:
            c.execute(
                "UPDATE agent_sessions SET state=?, list_status=?, state_at=?, ended_at=?"
                " WHERE id=?",
                (state, lst, now_ms(), now_ms() if ended else None, sid),
            )
        self.d.publish(
            "agent.status",
            {"agent": self.get(sid).model_dump(mode="json"), "transition": transition},
        )


class FakeChat:
    """Records calls. interrupt_turn answers `turn_running`; set it to say a turn runs."""

    def __init__(self) -> None:
        self.turn_running = True
        self.turn_interrupts: list[str] = []
        self.interrupts: list[str] = []
        self.released: list[str] = []
        self.responses: list[tuple[str, str, Any, str | None]] = []
        self.sent: list[tuple[str, str, str | None]] = []
        self.displays: list[dict[str, Any] | None] = []
        self.turn_end: list[Any] = []

    async def send(
        self, chat_id: str, text: str, author: str | None = None, *, display: Any = None
    ) -> None:
        self.sent.append((chat_id, text, author))
        self.displays.append(display)

    def on_turn_end(self, cb: Any) -> None:
        self.turn_end.append(cb)

    async def interrupt(self, chat_id: str) -> None:
        self.interrupts.append(chat_id)

    async def interrupt_turn(self, chat_id: str) -> bool:
        self.turn_interrupts.append(chat_id)
        return self.turn_running

    async def release(self, chat_id: str) -> None:
        self.released.append(chat_id)

    async def respond_permission(
        self, chat_id: str, request_id: str, decision: Any, *, by: str | None = None
    ) -> None:
        self.responses.append((chat_id, request_id, decision, by))


class FakeBots:
    def __init__(self) -> None:
        now = now_ms()
        self.bot = Bot(id="bot_1", name="scout", folder="scout", created_at=now, updated_at=now)
        self.chat = BotChat(
            id="bc_1", bot_id="bot_1", chat_session_id="chat_b", kind="home", created_at=now
        )
        self.woken: list[dict[str, Any]] = []

    def get_bot(self, ref: str) -> Bot:
        if ref in (self.bot.id, self.bot.name):
            return self.bot
        raise RpcError(ErrorCode.NOT_FOUND, f"bot not found: {ref}")

    def bot_of_caller(self, caller: str) -> tuple[Bot, BotChat] | None:
        return (self.bot, self.chat) if caller == f"bot-chat:{self.chat.id}" else None

    async def wake(
        self,
        bot_id: str,
        text: str,
        *,
        bot_chat_id: str | None = None,
        author: str = "pepo",
        display: dict[str, Any] | None = None,
    ) -> None:
        if bot_chat_id is not None and bot_chat_id not in (self.chat.id, "bc_item"):
            raise RpcError(ErrorCode.NOT_FOUND, f"no chat {bot_chat_id}")
        self.woken.append(
            {"bot_id": bot_id, "text": text, "bot_chat_id": bot_chat_id, "display": display}
        )

    def request_refusal(self, target_ref, *, sender, type, to_other_chat=False, from_worker=False):
        from pepo.bots import policy

        found = self.bot_of_caller(sender)
        return policy.request_refusal(
            self.get_bot(policy.strip_bot_address(target_ref)),
            sender_bot_id=found[0].id if found else None,
            type=type,
            to_other_chat=to_other_chat,
            from_worker=from_worker,
        )


@dataclass
class FakeAttention:
    records: list[dict[str, Any]] = field(default_factory=list)

    def add_source(self, name, fn):
        pass

    def changed(self):
        pass

    def record(self, *, kind, subject, title, body=None, notify=True):
        self.records.append({"kind": kind, "subject": subject, "title": title, "body": body})


@dataclass
class Env:
    d: FakeDaemon
    orch: Any
    pty: FakePty
    agents: FakeAgents
    ws: FakeWorkspace
    chat: FakeChat
    bots: FakeBots
    att: FakeAttention
    coord: AgentSession  # a terminal coordinator in worktree wt_a

    @property
    def coord_handle(self) -> str:
        return f"terminal:{self.coord.terminal_id}"

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        caller: str = "owner",
        client: str = "test",
    ) -> Any:
        res = await self.d.invoke(method, params or {}, caller=caller, client=client)
        await self.orch.idle()
        return res

    def messages(self, to: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM messages" + (" WHERE to_handle=?" if to else "") + " ORDER BY seq"
        rows = self.d.store.conn.execute(q, (to,) if to else ()).fetchall()
        out = []
        for r in rows:
            m = dict(r)
            m["payload"] = json.loads(m["payload"]) if m["payload"] else None
            out.append(m)
        return out


@pytest.fixture
async def env(tmp_path):
    d = FakeDaemon.open(tmp_path)
    pty, chat, bots, att = FakePty(), FakeChat(), FakeBots(), FakeAttention()
    ws = FakeWorkspace(d, tmp_path / "wt")
    agents = FakeAgents(d)
    ws.add("wt_a", "alpha")
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO bots(id, name, folder, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("bot_1", "scout", "scout", now_ms(), now_ms()),
        )
    for name, svc in (
        ("pty", pty),
        ("workspace", ws),
        ("agents", agents),
        ("chat", chat),
        ("bots", bots),
        ("attention", att),
    ):
        d.register_service(name, svc)
    await d.setup_modules("orchestration")
    orch = d.service("orchestration")
    coord = agents.add(worktree_id="wt_a")
    agents.set_state(coord.id, "done")  # SessionStart: idle at its prompt
    await orch.idle()
    yield Env(d, orch, pty, agents, ws, chat, bots, att, coord)
    await orch.shutdown()


@pytest.fixture
async def life(env, monkeypatch):
    """Lane B (v2.8): env whose agents end, resume and can be held at an await (v28_b.Life)."""
    from .v28_b import Life

    return Life(env, monkeypatch)

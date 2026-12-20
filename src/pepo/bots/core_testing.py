"""A small ChatService double (runtime.ChatService) for bot tests until lane E's pepo.chat.fake.

It writes chat_sessions rows (with caller_token, as lane E does, so lane A's caller check works),
records start / send / append_event, keeps a turn "running" after send until the test calls
`finish_turn`, and then fires the on_turn_end callbacks. No agent, no tokens, no network.

    chat = FakeChatService(daemon)
    daemon.register_service("chat", chat)
    await daemon.setup_modules("bots")
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import ChatEvent, ChatSession
from pepo.contracts.paths import ENV_CALLER_TOKEN


@dataclass
class FakeChatService:
    daemon: Any
    starts: list[dict[str, Any]] = field(default_factory=list)
    sends: list[tuple[str, str, str | None]] = field(default_factory=list)
    displays: list[dict[str, Any] | None] = field(default_factory=list)
    events: list[ChatEvent] = field(default_factory=list)
    interrupts: list[str] = field(default_factory=list)
    callbacks: list[Any] = field(default_factory=list)
    overlapping_sends: list[str] = field(default_factory=list)  # send while a turn ran
    _seq: dict[str, int] = field(default_factory=dict)

    def _set_status(self, chat_id: str, status: str) -> None:
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE chat_sessions SET status=?, updated_at=? WHERE id=?",
                (status, now_ms(), chat_id),
            )

    def status(self, chat_id: str) -> str:
        r = self.daemon.store.conn.execute(
            "SELECT status FROM chat_sessions WHERE id=?", (chat_id,)
        ).fetchone()
        return r[0]

    async def start(
        self,
        *,
        cwd: str,
        agent: str = "claude",
        title: str | None = None,
        model: str | None = None,
        permission_mode: str = "default",
        system_prompt: str | None = None,
        prompt: str | None = None,
        owner: str = "user",
        env: dict[str, str] | None = None,
        resume: str | None = None,
        tool_policy: str = "default",
    ) -> ChatSession:
        now = now_ms()
        chat = ChatSession(
            id=new_id("chat_session"),
            agent=agent,
            cwd=cwd,
            title=title,
            model=model,
            permission_mode=permission_mode,  # type: ignore[arg-type]
            owner=owner,  # type: ignore[arg-type]
            tool_policy=tool_policy,  # type: ignore[arg-type]
            created_at=now,
            updated_at=now,
        )
        token = (env or {}).get(ENV_CALLER_TOKEN)
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO chat_sessions(id, agent, cwd, title, model, permission_mode,"
                " system_prompt, status, owner, caller_token, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,'idle',?,?,?,?)",
                (
                    chat.id,
                    agent,
                    cwd,
                    title,
                    model,
                    permission_mode,
                    system_prompt,
                    owner,
                    token,
                    now,
                    now,
                ),
            )
        self.starts.append(
            {
                "chat_id": chat.id,
                "cwd": cwd,
                "agent": agent,
                "title": title,
                "model": model,
                "permission_mode": permission_mode,
                "system_prompt": system_prompt,
                "prompt": prompt,
                "owner": owner,
                "env": dict(env or {}),
            }
        )
        if prompt:
            await self.send(chat.id, prompt)
        return chat

    async def send(
        self,
        chat_id: str,
        text: str,
        author: str | None = None,
        *,
        display: dict[str, Any] | None = None,
    ) -> None:
        if self.status(chat_id) == "working":
            self.overlapping_sends.append(chat_id)
        self.sends.append((chat_id, text, author))
        self.displays.append(display)
        data: dict[str, Any] = {"text": text, "author": author}
        if display:
            data.update(display)
        self.append_event(chat_id, "user_message", data)
        self._set_status(chat_id, "working")

    async def interrupt(self, chat_id: str) -> None:
        self.interrupts.append(chat_id)

    def append_event(self, chat_id: str, kind: str, data: dict[str, Any]) -> ChatEvent:
        seq = self._seq.get(chat_id, 0) + 1
        self._seq[chat_id] = seq
        ev = ChatEvent(chat_id=chat_id, seq=seq, kind=kind, data=data, at=now_ms())  # type: ignore[arg-type]
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO chat_events(chat_id, seq, kind, data, at) VALUES (?,?,?,?,?)",
                (chat_id, seq, kind, json.dumps(data), ev.at),
            )
        self.events.append(ev)
        self.daemon.publish("chat.event", {"event": ev.model_dump(mode="json")})
        return ev

    def on_turn_end(self, callback: Any) -> None:
        if callback not in self.callbacks:
            self.callbacks.append(callback)

    async def finish_turn(self, chat_id: str, outcome: str = "success") -> None:
        """End the running turn, as the agent would, and run the on_turn_end callbacks."""
        self._set_status(chat_id, "idle")
        self.append_event(chat_id, "turn_finished", {"outcome": outcome, "duration_ms": 1})
        for cb in list(self.callbacks):
            r = cb(chat_id, outcome)
            if asyncio.iscoroutine(r):
                await r

    def events_of(self, chat_id: str, kind: str | None = None) -> list[ChatEvent]:
        return [e for e in self.events if e.chat_id == chat_id and (kind is None or e.kind == kind)]

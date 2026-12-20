"""What the lane B (v2.8) tests share: an env whose agents really end, keep conversations and take
briefs, with every delay shortened."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from pepo.contracts.ids import now_ms

from .v28_a import done, start, task_of

__all__ = ["Life", "done", "start", "task_of"]


class Life:
    """Wraps conftest.Env. Awaits inside close, launch and typing can be held with gate()."""

    def __init__(self, env: Any, monkeypatch: Any) -> None:
        self.env = env
        self.orch = env.orch
        self.gates: dict[str, asyncio.Event] = {}
        self.reached: dict[str, asyncio.Event] = {}
        self.can_resume = True
        agents, pty, chat = env.agents, env.pty, env.chat
        launch, send, chat_send = agents.launch, pty.send, chat.send

        async def stop(sid: str) -> None:
            agents.stopped.append(sid)
            await self.pass_gate("stop")
            if agents.get(sid).ended_at is None:
                self.end(sid)

        async def new_launch(**kw: Any) -> Any:
            await self.pass_gate("launch")
            a = await launch(**kw)
            with env.d.store.tx() as c:
                c.execute(
                    "UPDATE agent_sessions SET agent=?, provider_session_id=?, state='working',"
                    " list_status='working', state_at=? WHERE id=?",
                    (kw["agent"], kw.get("resume") or f"conv-{a.id}", now_ms(), a.id),
                )
                c.execute(
                    "UPDATE chat_sessions SET provider_session_id=?, status='working' WHERE id=?",
                    (f"conv-{a.id}", a.chat_session_id),
                )
            return agents.get(a.id)

        async def pty_send(tid: str, data: bytes) -> None:
            await self.pass_gate("type")
            await send(tid, data)

        async def sent_to_chat(chat_id: str, text: str, author: Any = None, **kw: Any) -> None:
            await self.pass_gate("chat")
            await chat_send(chat_id, text, author, **kw)

        monkeypatch.setattr(agents, "stop", stop)
        monkeypatch.setattr(agents, "launch", new_launch)
        monkeypatch.setattr(pty, "send", pty_send)
        monkeypatch.setattr(chat, "send", sent_to_chat)
        for b in (self.orch.backends.terminal, self.orch.backends.unobserved):
            b.paste_enter_delay_s = 0.0
        self.orch.rest_recheck_s = 0.02

    # ---- holding an await

    def gate(self, name: str) -> asyncio.Event:
        """Everything that gets to `name` waits until the event is set."""
        self.gates[name] = asyncio.Event()
        self.reached[name] = asyncio.Event()
        return self.gates[name]

    async def pass_gate(self, name: str) -> None:
        await asyncio.sleep(0)  # a real one always yields
        if name in self.gates:
            self.reached[name].set()
            await self.gates[name].wait()

    # ---- agents

    def end(self, sid: str, *, cut: bool = False, exit_code: int | None = None) -> None:
        """The process ends. cut: in a turn."""
        at = now_ms()
        with self.env.d.store.tx() as c:
            c.execute(
                "UPDATE agent_sessions SET ended_at=?, state='done', state_at=CASE WHEN ? THEN ?"
                " ELSE COALESCE(state_at, 0) - 1 END WHERE id=?",
                (at, cut, at, sid),
            )
            c.execute(
                "UPDATE terminals SET status='exited', exit_code=? WHERE id="
                "(SELECT terminal_id FROM agent_sessions WHERE id=?)",
                (exit_code, sid),
            )
        self.env.d.publish(
            "agent.status",
            {"agent": self.env.agents.get(sid).model_dump(mode="json"), "transition": None},
        )

    async def works(self, res: Any) -> None:
        self._state(res, "working", None)
        await self.orch.idle()

    async def rests(self, res: Any, transition: str | None = "turn-finished") -> None:
        self._state(res, "done", transition)
        await self.orch.idle()

    def _state(self, res: Any, state: str, transition: str | None) -> None:
        d = self.row(res)
        with self.env.d.store.tx() as c:
            c.execute("UPDATE chat_sessions SET status=? WHERE id=?", (state, d["chat_session_id"]))
        self.env.agents.set_state(d["agent_session_id"], state, transition=transition)

    async def report(self, res: Any, outcome: str = "succeeded") -> None:
        """worker_done, then its turn ends."""
        await self.works(res)
        await done(self.env, self.orch.get_dispatch(self.did(res)), outcome=outcome)
        await self.rests(res)

    # ---- reading

    @staticmethod
    def did(res: Any) -> str:
        return res if isinstance(res, str) else getattr(res, "dispatch", res).id

    def d(self, res: Any) -> Any:
        return self.orch.get_dispatch(self.did(res))

    def row(self, res: Any) -> Any:
        return self.orch._dispatch_row(self.did(res))

    def options(self, res: Any) -> dict[str, Any]:
        return json.loads(self.row(res)["start_options"])

    def all(self) -> list[Any]:
        return self.orch.list_dispatches()

    def escalations(self) -> list[str]:
        return [m["subject"] for m in self.env.messages() if m["type"] == "escalation"]

    def typed(self, res: Any) -> str:
        return self.env.pty.typed(self.d(res).terminal_id)

    async def act(self, command: str, res: Any, caller: str = "owner", client: str = "cli") -> Any:
        return await self.env.call(
            f"orchestration.worker-{command}",
            {"dispatch_id": self.did(res)},
            caller=caller,
            client=client,
        )

    def setting(self, **changes: Any) -> None:
        from pepo.settings import update_settings

        update_settings(self.env.d.paths, changes)

    async def send(self, res: Any, subject: str, caller: str | None = None) -> Any:
        """`send --to dispatch:<id>`: the WorkerStarted of a follow-up, or the mail it became."""
        out = await self.env.d.invoke(
            "orchestration.send",
            {"to": f"dispatch:{self.did(res)}", "subject": subject, "body": f"do {subject}"},
            caller=caller or self.env.coord_handle,
        )
        return out.follow_up or out.message

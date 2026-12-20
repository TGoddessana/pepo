"""An in-memory stand-in for pepo.client.AsyncClient: same connect / call / subscribe / close
surface, records shaped exactly like the contract models (dumped to dicts). Used by tests,
snapshots and `pepo tui demo`; P2 lanes can add handlers for their own methods.

    client = FakeClient(demo_data(now_ms=...))
    app = PepoApp(client=client)
    await client.emit("agent.status", {...})   # push an event like the daemon would
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable
from typing import Any

from pepo.contracts.models import (
    AgentSession,
    LayoutState,
    LayoutValue,
    NeedsYouEntry,
    Project,
    Terminal,
    Worktree,
)
from pepo.contracts.rpc import (
    ErrorCode,
    OnboardingChecklist,
    OnboardingState,
    RpcError,
    Settings,
    dump,
)
from pepo.contracts.status import AgentListStatus, AgentState

Handler = Callable[[dict[str, Any]], Any]


class FakeClient:
    def __init__(self, data: dict[str, list[Any]] | None = None, *, now_ms: int = 0):
        data = data or {}
        self.now_ms = now_ms
        self.projects: list[Project] = list(data.get("projects", []))
        self.worktrees: list[Worktree] = list(data.get("worktrees", []))
        self.agents: list[AgentSession] = list(data.get("agents", []))
        self.terminals: list[Terminal] = list(data.get("terminals", []))
        self.needs_you: list[NeedsYouEntry] = list(data.get("needs_you", []))
        self.layouts: dict[str, LayoutState] = {}
        # v2.9: the whole settings page. Onboarding is closed and the checklist row hidden, so a
        # test that is not about them sees neither; a test about them sets settings.onboarding.
        self.settings = Settings(
            onboarding=OnboardingState(
                closed_at=1, outcome="completed", checklist=OnboardingChecklist(sidebar_hidden=True)
            )
        )
        self.refuse_settings: str | None = None  # a test makes settings.update fail
        self.agent_models: dict[str, dict[str, Any]] = {}
        # v2.9 agent.detect: what the page shows as found (a test replaces it)
        self.detected: list[dict[str, Any]] = [
            {"id": "claude", "name": "Claude Code", "command": "claude", "chat": True,
             "path": "/usr/local/bin/claude", "version": "2.1.346", "disabled": False},
            {"id": "codex", "name": "Codex", "command": "codex", "chat": False,
             "path": "/usr/local/bin/codex", "version": "0.1.0", "disabled": False},
        ]  # fmt: skip
        self.skills: list[dict[str, Any]] = [
            {"name": n, "description": "", "version": "fake", "installed": {"claude": False},
             "state": {"claude": "missing", "codex": "missing"}}
            for n in ("pepo-cli", "pepo-orchestration")
        ]  # fmt: skip
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.topics: list[str] = []
        self.on_event: Callable[..., Any] | None = None
        self.connected = False
        self.fail_connect = False
        self._seq = itertools.count(1)
        self._ids = itertools.count(1)
        self.handlers: dict[str, Handler] = {
            "system.hello": lambda p: {
                "daemon_version": "fake",
                "contract_version": "1.2.0",
                "pid": 0,
                "caller": "owner",
            },
            "system.subscribe": self._subscribe,
            "project.list": lambda p: {"projects": [dump(x) for x in self.projects]},
            "worktree.list": lambda p: {"worktrees": [dump(x) for x in self.worktrees]},
            "agent.list": lambda p: {"agents": [dump(x) for x in self.agents]},
            "terminal.list": lambda p: {"terminals": [dump(x) for x in self.terminals]},
            "needs_you.list": lambda p: {"entries": [dump(x) for x in self.needs_you]},
            "layout.get": self._layout_get,
            "layout.set": self._layout_set,
            "worktree.create": self._worktree_create,
            "agent.launch": self._agent_launch,
            "terminal.create": self._terminal_create,
            "settings.get": lambda p: dump(self.settings),
            "settings.update": self._settings_update,
            "agent.detect": lambda p: {"agents": self.detected},
            # v2.12: status hooks kept in an agent's own config
            # v2.14 agent.models: what an ACP agent offers (a test replaces it)
            "agent.models": lambda p: self.agent_models.get(
                p["agent"], {"agent": p["agent"], "models": [], "current": None, "detail": None}
            ),
            "agent.hooks.install": lambda p: self._agent_hooks(p, True),
            "agent.hooks.remove": lambda p: self._agent_hooks(p, False),
            # v2.9 demo: pepo's two skills, missing until Install (tests may replace these)
            "skills.list": lambda p: {"skills": [dict(s) for s in self.skills]},
            "skills.install": self._skills_install,
            "notify.test": lambda p: {"ok": True},
        }

    # ------------------------------------------------------------------ AsyncClient surface

    async def connect(
        self,
        on_event: Callable[..., Any] | None = None,
        on_close: Callable[[], Any] | None = None,
    ) -> FakeClient:
        if self.fail_connect:
            from pepo.client import DaemonNotRunning

            raise DaemonNotRunning("fake")
        self.on_event = on_event
        self.connected = True
        return self

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        self.calls.append((method, params))
        h = self.handlers.get(method)
        if h is None:
            raise RpcError(ErrorCode.METHOD_NOT_FOUND, f"fake: no method {method}")
        r = h(params)
        if asyncio.iscoroutine(r):
            r = await r
        return r

    async def subscribe(self, topics: list[str]) -> None:
        await self.call("system.subscribe", {"topics": topics})

    async def close(self) -> None:
        self.connected = False

    # ------------------------------------------------------------------ test helpers

    async def emit(self, topic: str, data: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        r = self.on_event(topic, next(self._seq), data)
        if asyncio.iscoroutine(r):
            await r

    def methods_called(self) -> list[str]:
        return [m for m, _ in self.calls]

    # ------------------------------------------------------------------ handlers

    def _subscribe(self, p: dict[str, Any]) -> dict[str, Any]:
        self.topics += p.get("topics", [])
        return {"ok": True}

    def _skills_install(self, p: dict[str, Any]) -> dict[str, Any]:
        names = p.get("names") or [s["name"] for s in self.skills]
        agents = p.get("agents") or ["claude"]
        for s in self.skills:
            if s["name"] in names:
                for a in agents:
                    s["state"][a] = "installed"
                    s["installed"][a] = True
        return {"installed": []}

    def _agent_hooks(self, p: dict[str, Any], install: bool) -> dict[str, Any]:
        agent = p["agent"]
        kept = [a for a in self.settings.managed_agent_hooks if a != agent]
        self.settings = self.settings.model_copy(
            update={"managed_agent_hooks": [*kept, agent] if install else kept}
        )
        state = "installed" if install else "not_installed"
        for a in self.detected:
            if a["id"] == agent:
                a["hooks_state"] = state
        return {"agent": agent, "mode": "managed", "state": state, "kept": install}

    async def _settings_update(self, p: dict[str, Any]) -> dict[str, Any]:
        p = dict(p)
        reset = p.pop("reset", None) or []
        if self.refuse_settings:
            raise RpcError(ErrorCode.REFUSED, self.refuse_settings)
        merged = {**dump(self.settings), **p}
        for key in reset:
            merged[key] = Settings.model_fields[key].get_default(call_default_factory=True)
        self.settings = Settings.model_validate(merged)
        changed = sorted({*p, *reset})
        await self.emit("settings.changed", {"settings": dump(self.settings), "changed": changed})
        return dump(self.settings)

    def _layout_get(self, p: dict[str, Any]) -> dict[str, Any]:
        key = p.get("key", "main")
        ls = self.layouts.get(key) or LayoutState(key=key, value=LayoutValue(), updated_at=0)
        return dump(ls)

    def _layout_set(self, p: dict[str, Any]) -> dict[str, Any]:
        key = p.get("key", "main")
        cur = self.layouts.get(key)
        rev = cur.rev if cur else 0
        if p.get("if_rev") is not None and p["if_rev"] != rev:
            raise RpcError(ErrorCode.CONFLICT, "layout changed", {"rev": rev})
        ls = LayoutState(
            key=key,
            value=LayoutValue.model_validate(p["value"]),
            rev=rev + 1,
            updated_at=self.now_ms,
        )
        self.layouts[key] = ls
        return dump(ls)

    def _worktree_create(self, p: dict[str, Any]) -> dict[str, Any]:
        proj = next((x for x in self.projects if x.id == p["project_id"]), None)
        if proj is None:
            raise RpcError(ErrorCode.NOT_FOUND, "no such project")
        w = Worktree(
            id=f"wt-{next(self._ids)}",
            project_id=proj.id,
            name=p["name"],
            path=f"/tmp/fake/{p['name']}",
            branch=p.get("branch") or p["name"],
            base=p.get("base"),
            comment=p.get("comment"),
            created_at=self.now_ms,
        )
        self.worktrees.append(w)
        return dump(w)

    def _terminal_create(self, p: dict[str, Any]) -> dict[str, Any]:
        t = Terminal(
            id=f"term-{next(self._ids)}",
            worktree_id=p.get("worktree_id"),
            title=p.get("title") or "zsh",
            cwd="/tmp",
            argv=p.get("argv") or ["zsh"],
            created_at=self.now_ms,
        )
        self.terminals.append(t)
        return dump(t)

    def _agent_launch(self, p: dict[str, Any]) -> dict[str, Any]:
        term = Terminal(
            id=f"term-{next(self._ids)}",
            worktree_id=p["worktree_id"],
            kind="agent",
            title=p.get("agent", "claude"),
            cwd="/tmp",
            argv=[p.get("agent", "claude")],
            created_at=self.now_ms,
        )
        self.terminals.append(term)
        a = AgentSession(
            id=f"ag-{next(self._ids)}",
            agent=p.get("agent", "claude"),
            mode=p.get("mode", "terminal"),
            worktree_id=p["worktree_id"],
            terminal_id=term.id,
            prompt=p.get("prompt"),
            created_at=self.now_ms,
        )
        self.agents.append(a)
        return dump(a)


# ---------------------------------------------------------------------------------------------
# Fixed demo data: 2 projects, 4 worktrees, agents in working / waiting / done states.
# ---------------------------------------------------------------------------------------------

DEMO_NOW = 1_765_370_460_000  # fixed clock for snapshots (12:41 local is not assumed anywhere)


def demo_data(now_ms: int = DEMO_NOW) -> dict[str, list[Any]]:
    m = 60_000
    projects = [
        Project(
            id="p-web",
            name="acme/web",
            path="/src/acme/web",
            default_base="origin/main",
            created_at=now_ms - 900 * m,
        ),
        Project(
            id="p-api",
            name="acme/api",
            path="/src/acme/api",
            default_base="origin/main",
            created_at=now_ms - 800 * m,
        ),
    ]
    worktrees = [
        Worktree(
            id="wt-round",
            project_id="p-web",
            name="fix/rounding",
            path="/w/fix-rounding",
            branch="fix/rounding",
            created_at=now_ms - 30 * m,
        ),
        Worktree(
            id="wt-flaky",
            project_id="p-web",
            name="flaky-cart",
            path="/w/flaky-cart",
            branch="flaky-cart",
            created_at=now_ms - 40 * m,
        ),
        Worktree(
            id="wt-zod",
            project_id="p-web",
            name="zod-v4",
            path="/w/zod-v4",
            branch="chore/zod-v4",
            comment="bump zod",
            created_at=now_ms - 90 * m,
        ),
        Worktree(
            id="wt-infra",
            project_id="p-api",
            name="infra",
            path="/w/infra",
            branch="infra",
            created_at=now_ms - 300 * m,
        ),
    ]
    terminals = [
        Terminal(
            id="t-round",
            worktree_id="wt-round",
            kind="agent",
            title="claude",
            cwd="/w/fix-rounding",
            argv=["claude"],
            created_at=now_ms - 29 * m,
        ),
        Terminal(
            id="t-round-sh",
            worktree_id="wt-round",
            title="zsh",
            cwd="/w/fix-rounding",
            argv=["zsh"],
            created_at=now_ms - 20 * m,
        ),
        Terminal(
            id="t-flaky",
            worktree_id="wt-flaky",
            kind="agent",
            title="codex",
            cwd="/w/flaky-cart",
            argv=["codex"],
            created_at=now_ms - 39 * m,
        ),
        Terminal(
            id="t-zod",
            worktree_id="wt-zod",
            kind="agent",
            title="claude",
            cwd="/w/zod-v4",
            argv=["claude"],
            created_at=now_ms - 89 * m,
        ),
    ]
    agents = [
        AgentSession(
            id="a-round",
            agent="claude",
            mode="terminal",
            worktree_id="wt-round",
            terminal_id="t-round",
            state=AgentState.WORKING,
            list_status=AgentListStatus.WORKING,
            state_at=now_ms - 1 * m,
            last_tool="Edit",
            last_text="editing total.ts",
            created_at=now_ms - 29 * m,
        ),
        AgentSession(
            id="a-flaky",
            agent="codex",
            mode="terminal",
            worktree_id="wt-flaky",
            terminal_id="t-flaky",
            state=AgentState.WAITING,
            list_status=AgentListStatus.PERMISSION,
            state_at=now_ms - 3 * m,
            created_at=now_ms - 39 * m,
        ),
        AgentSession(
            id="a-zod",
            agent="claude",
            mode="terminal",
            worktree_id="wt-zod",
            terminal_id="t-zod",
            state=AgentState.DONE,
            list_status=AgentListStatus.DONE,
            state_at=now_ms - 12 * m,
            created_at=now_ms - 89 * m,
        ),
    ]
    needs_you = [
        NeedsYouEntry(
            key="agent:a-flaky",
            kind="agent",
            ref="a-flaky",
            title="Permission · Bash",
            source="flaky-cart (codex)",
            agent_session_id="a-flaky",
            at=now_ms - 3 * m,
        ),
        NeedsYouEntry(
            key="agent:a-round-q",
            kind="question",
            ref="q1",
            title="Which rounding mode?",
            source="fix/rounding (claude)",
            at=now_ms - 1 * m,
        ),
    ]
    return {
        "projects": projects,
        "worktrees": worktrees,
        "terminals": terminals,
        "agents": agents,
        "needs_you": needs_you,
    }


# ---------------------------------------------------------------------------------------------
# A fake attach connection: shows fixed bytes, records input (inline terminal tabs in tests).
# ---------------------------------------------------------------------------------------------

CSI = "\x1b["


def demo_screen(title: str) -> bytes:
    """A small Claude-Code-like screen for snapshots and the demo."""
    g, d, b, r = f"{CSI}32m", f"{CSI}2m", f"{CSI}1m", f"{CSI}0m"
    lines = [
        f"{b}* Claude Code{r}  {d}{title}{r}",
        "",
        "> fix the checkout rounding bug, test first",
        "",
        f"{g}●{r} Update(src/cart/total.ts)",
        f"  {d}└ 3 additions, 1 removal{r}",
        f"{g}●{r} Bash(pnpm vitest run cart)",
        f"  {d}└ 42 passed (1.2s){r}",
        f"{g}●{r} Now I'll open the pull request.",
        "",
        f"{d}* Working… 12s  esc to interrupt{r}",
        "",
        "> ",
    ]
    return ("\r\n".join(lines)).encode()


class FakeAttach:
    def __init__(self, terminal_id: str, data: bytes):
        self.terminal_id = terminal_id
        self._frames: asyncio.Queue[tuple[bytes, bytes] | None] = asyncio.Queue()
        self._frames.put_nowait((b"d", data))
        self.sent: list[bytes] = []
        self.sizes: list[tuple[int, int]] = []
        self.detached = False

    async def read_frame(self) -> tuple[bytes, bytes] | None:
        return await self._frames.get()

    def push(self, data: bytes) -> None:
        self._frames.put_nowait((b"d", data))

    def exit(self, code: int = 0) -> None:
        self._frames.put_nowait((b"x", json.dumps({"exit_code": code}).encode()))

    async def send_input(self, data: bytes) -> None:
        self.sent.append(data)

    async def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))

    async def detach(self) -> None:
        self.detached = True
        self._frames.put_nowait(None)


class FakeAttachFactory:
    """`attach=` for PepoApp: every terminal shows demo_screen(its id) unless given bytes."""

    def __init__(self, screens: dict[str, bytes] | None = None):
        self.screens = screens or {}
        self.opened: dict[str, FakeAttach] = {}

    async def __call__(self, terminal_id: str, cols: int, rows: int) -> FakeAttach:
        data = self.screens.get(terminal_id) or demo_screen(terminal_id)
        a = FakeAttach(terminal_id, data)
        a.sizes.append((cols, rows))
        self.opened[terminal_id] = a
        return a

"""Client-side mirror of what the daemon knows, fed by list calls and pushed events.

The TUI never computes workspace truth itself: it keeps the last records the daemon sent and
derives presentation (order, worst status per worktree, tabs per worktree). `apply_event` returns
which areas changed so widgets refresh only what they show.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.models import (
    AgentSession,
    LayoutGroup,
    LayoutState,
    LayoutTab,
    LayoutValue,
    NeedsYouEntry,
    Project,
    Terminal,
    Worktree,
)
from pepo.contracts.status import (
    AGENT_LIST_STATUS_RANK,
    AGENT_LOOKS,
    AgentListStatus,
    Look,
    agent_list_status,
)
from pepo.tui.plain import plain_text

# Areas a change can touch. Widgets subscribe to the ones they draw.
SIDEBAR = "sidebar"
TABS = "tabs"
STATUS = "status"
LAYOUT = "layout"

TOPICS = [
    "agent.status",
    "worktree.changed",
    "project.changed",
    "terminal.changed",
    "needs_you.changed",
    "layout.changed",
]


def agent_status(agent: AgentSession) -> AgentListStatus:
    """The daemon fills list_status; fall back to the hook state for older records."""
    if agent.list_status != AgentListStatus.IDLE or agent.state is None:
        return agent.list_status
    return agent_list_status(agent.state, alive=agent.ended_at is None)


def agent_look(agent: AgentSession) -> Look:
    return AGENT_LOOKS[agent_status(agent)]


@dataclass
class TuiState:
    projects: dict[str, Project] = field(default_factory=dict)
    worktrees: dict[str, Worktree] = field(default_factory=dict)
    agents: dict[str, AgentSession] = field(default_factory=dict)
    terminals: dict[str, Terminal] = field(default_factory=dict)
    needs_you: list[NeedsYouEntry] = field(default_factory=list)
    layout: LayoutState | None = None
    layout_key: str = "main"
    daemon: str = "connecting"  # connecting | connected | offline
    seq: int = 0
    sections: list[Any] = field(default_factory=list)  # ext.SidebarSection instances (P2 lanes)

    # ------------------------------------------------------------------ loading

    def load(
        self,
        *,
        projects: Iterable[dict[str, Any]] = (),
        worktrees: Iterable[dict[str, Any]] = (),
        agents: Iterable[dict[str, Any]] = (),
        terminals: Iterable[dict[str, Any]] = (),
        needs_you: Iterable[dict[str, Any]] = (),
        layout: dict[str, Any] | None = None,
    ) -> None:
        self.projects = {p.id: p for p in map(Project.model_validate, projects)}
        self.worktrees = {
            w.id: w for w in map(Worktree.model_validate, worktrees) if w.archived_at is None
        }
        self.agents = {
            a.id: a for a in (AgentSession.model_validate(plain_text(a)) for a in agents)
        }
        self.terminals = {t.id: t for t in map(Terminal.model_validate, terminals)}
        self.needs_you = [NeedsYouEntry.model_validate(plain_text(e)) for e in needs_you]
        if layout is not None:
            self.layout = LayoutState.model_validate(layout)

    def apply_event(self, topic: str, seq: int, data: dict[str, Any]) -> set[str]:
        """Fold one pushed event in. Returns the areas that need a redraw."""
        if seq and seq <= self.seq:
            return set()
        self.seq = max(self.seq, seq)
        match topic:
            case "agent.status":
                a = AgentSession.model_validate(plain_text(data["agent"]))
                self.agents[a.id] = a
                return {SIDEBAR, STATUS, TABS}
            case "worktree.changed":
                w = Worktree.model_validate(data["worktree"])
                if data.get("removed") or w.archived_at is not None:
                    self.worktrees.pop(w.id, None)
                else:
                    self.worktrees[w.id] = w
                return {SIDEBAR, TABS}
            case "project.changed":
                p = Project.model_validate(data["project"])
                if data.get("removed"):
                    self.projects.pop(p.id, None)
                else:
                    self.projects[p.id] = p
                return {SIDEBAR}
            case "terminal.changed":
                t = Terminal.model_validate(data["terminal"])
                self.terminals[t.id] = t
                return {TABS, SIDEBAR}
            case "needs_you.changed":
                self.needs_you = [
                    NeedsYouEntry.model_validate(plain_text(e)) for e in data.get("entries", [])
                ]
                return {STATUS, SIDEBAR}
            case "layout.changed":
                ls = LayoutState.model_validate(data["layout"])
                if ls.key != self.layout_key:
                    return set()
                if self.layout is not None and ls.rev <= self.layout.rev:
                    return set()
                self.layout = ls
                return {LAYOUT, TABS, SIDEBAR}
        return set()

    # ------------------------------------------------------------------ derived views

    @property
    def needs_you_count(self) -> int:
        return len(self.needs_you)

    @property
    def working_count(self) -> int:
        return sum(
            1
            for a in self.agents.values()
            if a.ended_at is None and agent_status(a) == AgentListStatus.WORKING
        )

    def sorted_projects(self) -> list[Project]:
        return sorted(self.projects.values(), key=lambda p: (p.created_at, p.name.lower()))

    def worktrees_of(self, project_id: str) -> list[Worktree]:
        ws = [w for w in self.worktrees.values() if w.project_id == project_id]
        # the main checkout first, then newest first (orca lists recent work on top)
        return sorted(ws, key=lambda w: (not w.is_main, -w.created_at, w.name))

    def agents_of(self, worktree_id: str) -> list[tuple[int, AgentSession]]:
        """(depth, agent) rows under a worktree card, in tree order: the worktree's top-level
        agents, each followed by its workers (P2). A worker sits under its coordinator even when
        it runs in another worktree (worker-start --worktree new-child), as orca shows
        workers under the coordinator; its own worktree card stays, without the row."""
        live = {a.id: a for a in self.agents.values() if not a.ended_at}
        children: dict[str | None, list[AgentSession]] = {}
        for a in live.values():
            parent = a.parent_session_id if a.parent_session_id in live else None
            children.setdefault(parent, []).append(a)
        for v in children.values():
            v.sort(key=lambda a: a.created_at)
        out: list[tuple[int, AgentSession]] = []
        seen: set[str] = set()

        def walk(parent: str, depth: int) -> None:
            for a in children.get(parent, []):
                if a.id not in seen:  # a parent cycle in bad data must not loop
                    seen.add(a.id)
                    out.append((depth, a))
                    walk(a.id, depth + 1)

        for a in children.get(None, []):
            if a.worktree_id == worktree_id:
                seen.add(a.id)
                out.append((0, a))
                walk(a.id, 1)
        return out

    def agents_in(self, worktree_id: str) -> list[AgentSession]:
        """The live agents that run in a worktree, wherever the sidebar shows their rows."""
        return [a for a in self.agents.values() if a.worktree_id == worktree_id and not a.ended_at]

    def worktree_status(self, worktree_id: str) -> AgentListStatus:
        """The most urgent status of the agents running in a worktree (orca's attention rank)."""
        best = AgentListStatus.IDLE
        for a in self.agents_in(worktree_id):
            s = agent_status(a)
            if AGENT_LIST_STATUS_RANK[s] < AGENT_LIST_STATUS_RANK[best]:
                best = s
        return best

    def terminals_of(self, worktree_id: str) -> list[Terminal]:
        ts = [
            t
            for t in self.terminals.values()
            if t.worktree_id == worktree_id and t.status == "running"
        ]
        return sorted(ts, key=lambda t: t.created_at)

    def agent_for_terminal(self, terminal_id: str) -> AgentSession | None:
        for a in self.agents.values():
            if a.terminal_id == terminal_id and a.ended_at is None:
                return a
        return None

    def tab_title(self, t: Terminal) -> str:
        a = self.agent_for_terminal(t.id)
        if a is not None:
            wt = self.worktrees.get(a.worktree_id or "")
            return f"{a.agent} · {wt.name}" if wt else a.agent
        return t.title

    def needs_you_for_worktree(self, worktree_id: str) -> int:
        agents = {a.id for a in self.agents_in(worktree_id)}
        return sum(1 for e in self.needs_you if e.agent_session_id in agents)

    # ------------------------------------------------------------------ layout helpers

    @property
    def layout_value(self) -> LayoutValue:
        if self.layout is None:
            self.layout = LayoutState(key=self.layout_key, value=LayoutValue(), updated_at=0)
        return self.layout.value

    def sync_tabs(self, value: LayoutValue | None = None) -> LayoutValue:
        """Make the layout's tab groups match the running terminals: one group per worktree,
        one terminal tab per running terminal. Keeps the stored order and active tab."""
        v = value or self.layout_value
        groups = {g.id: g for g in v.groups}
        for wt in self.worktrees.values():
            g = groups.get(wt.id)
            if g is None:
                g = LayoutGroup(id=wt.id)
                groups[wt.id] = g
                v.groups.append(g)
            alive = {t.id: t for t in self.terminals_of(wt.id)}
            keep = [tab for tab in g.tabs if tab.kind != "terminal" or tab.target in alive]
            have = {tab.target for tab in keep if tab.kind == "terminal"}
            for tid in alive:
                if tid not in have:
                    keep.append(LayoutTab(id=f"t-{tid}", kind="terminal", target=tid))
            for tab in keep:
                if tab.kind == "terminal" and tab.target in alive:
                    tab.title = self.tab_title(alive[tab.target])
            g.tabs = keep
            if g.active not in {tab.id for tab in keep}:
                g.active = keep[0].id if keep else None
        # keep worktree groups and view groups (bot chats, rooms, items: ext.OpenView)
        v.groups = [
            g
            for g in v.groups
            if g.id in self.worktrees or (g.tabs and any(tb.kind != "terminal" for tb in g.tabs))
        ]
        if v.active_group not in {g.id for g in v.groups}:
            ok = v.selected_worktree in {g.id for g in v.groups}
            v.active_group = v.selected_worktree if ok else None
        return v

    def group(self, value: LayoutValue | None = None, group_id: str | None = None):
        v = value or self.layout_value
        gid = group_id or v.active_group
        return next((g for g in v.groups if g.id == gid), None)


# CSS class for widgets that show relative times and have a refresh_times() method: the app's
# 30 s tick calls it on every screen, so "2m" moves on without the widget re-rendering.
RELATIVE_TIMES = "relative-times"


def relative_time(at_ms: int | None, now_ms: int) -> str:
    """'now', '4m', '2h', '3d' (short, dim meta on the right)."""
    if not at_ms:
        return ""
    s = max(0, (now_ms - at_ms) // 1000)
    if s < 60:
        return "now"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


NowFn = Callable[[], int]


def add_view_tab(v: LayoutValue, ov: Any) -> LayoutValue:
    """Open (or focus) the tab for ext.OpenView `ov` in layout value `v`."""
    g = next((g for g in v.groups if g.id == ov.group_id), None)
    if g is None:
        g = LayoutGroup(id=ov.group_id)
        v.groups.append(g)
    tab = next((tb for tb in g.tabs if tb.kind == ov.kind and tb.target == ov.target), None)
    if tab is None:
        tab = LayoutTab(id=ov.tab_id, kind=ov.kind, target=ov.target, title=ov.title)
        g.tabs.append(tab)
    elif ov.title:
        tab.title = ov.title
    g.active = tab.id
    v.active_group = g.id
    return v


def focus_terminal_tab(v: LayoutValue, worktree_id: str, terminal_id: str) -> LayoutValue:
    v.active_group = v.selected_worktree = worktree_id
    g = next((g for g in v.groups if g.id == worktree_id), None)
    if g is None:
        g = LayoutGroup(id=worktree_id)
        v.groups.append(g)
    tab = next((tb for tb in g.tabs if tb.kind == "terminal" and tb.target == terminal_id), None)
    if tab is None:
        tab = LayoutTab(id=f"t-{terminal_id}", kind="terminal", target=terminal_id)
        g.tabs.append(tab)
    g.active = tab.id
    return v


def select_tab(value: LayoutValue, which: str) -> bool:
    """which: tab id, "next", "prev" or "1".."9" in the active group. Returns True if changed."""
    g = next((g for g in value.groups if g.id == value.active_group), None)
    if g is None or not g.tabs:
        return False
    ids = [tb.id for tb in g.tabs]
    cur = g.active if g.active in ids else ids[0]
    if which in ("next", "prev"):
        i = ids.index(cur)
        new = ids[(i + (1 if which == "next" else -1)) % len(ids)]
    elif which.isdigit():
        n = int(which)
        if not 1 <= n <= len(ids):
            return False
        new = ids[n - 1]
    elif which in ids:
        new = which
    else:
        return False
    changed = new != g.active
    g.active = new
    return changed

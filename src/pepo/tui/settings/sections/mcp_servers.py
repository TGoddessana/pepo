"""Settings > MCP servers (docs/11 section 5). orca: McpServersPane.tsx (the server rows, "Add
server", the agents a server is on for), McpServersAddDialog.tsx (name, command or URL, env) and
McpServersCatalog.tsx's list of servers found in the agents' own configs with Move and Copy
(tmp/orca/src/renderer/src/components/settings/mcp-servers/). orca's sign-in to a server and its
catalog of well-known servers are not here (docs/11 section 6).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.widget import MountError
from textual.widgets import Static

from pepo.tui.i18n import t
from pepo.tui.screens.mcp_r2 import CatalogScreen, SignInLinkScreen, WorkspacesScreen
from pepo.tui.screens.p5_dialogs import AskScreen, McpServerScreen, TextScreen, error_words
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine
from pepo.tui.settings.rows import Group, SectionBody
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")


def server_detail(s: dict[str, Any], agents: dict[str, str], projects: dict[str, str]) -> str:
    lines = [s["detail"]]
    if s["scope"] == "project":
        lines[0] += "   " + t(
            "mcp.scope.project", project=projects.get(s["project_id"], s["project_id"])
        )
    on = [agents.get(a, a) for a, st in s["status"].items() if st == "written"]
    if s["enabled"]:
        lines.append(t("mcp.on_for", agents=", ".join(on)) if on else t("mcp.on_none"))
        notes = [
            f"{agents.get(a, a)}: {t(f'mcp.status.{st}')}"
            for a, st in s["status"].items()
            if st not in ("written", "missing", "off")
        ]
        off = [agents.get(a, a) for a in s["agents_off"] if a in agents]
        if off:
            notes.append(f"{t('mcp.off')}: {', '.join(off)}")
        if notes:
            lines.append("; ".join(notes))
    keys = [*s["env_keys"], *s["header_keys"]]
    if keys:
        lines.append(t("mcp.keys", keys=", ".join(keys)))
    if s.get("bridge"):
        lines.append(t("mcp.bridge"))
    if s.get("sign_in"):
        lines.append(t(f"mcp.signin.state.{s['sign_in']}"))
    ws = s.get("workspaces") or {}
    if ws.get("later") is False:
        names = [projects.get(p, p) for p in ws.get("on") or []]
        lines.append(
            t("mcp.workspaces.only", projects=", ".join(names) or t("mcp.workspaces.none"))
        )
    elif ws.get("off"):
        names = [projects.get(p, p) for p in ws["off"]]
        lines.append(t("mcp.workspaces.but", projects=", ".join(names)))
    return "\n".join(lines)


class McpServersSection(SectionBody):
    DEFAULT_CSS = """
    McpServersSection .mc-list { height: auto; }
    McpServersSection .mc-note { height: auto; margin-top: 1; color: $status-failed; }
    """

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(ctx, t("mcp.title"), t("mcp.description"), **kw)
        self.state: dict[str, Any] | None = None
        self.projects: dict[str, str] = {}
        self._off_events: Any = None
        self._draw_lock = asyncio.Lock()

    def compose_rows(self) -> ComposeResult:
        yield Group(t("mcp.servers"))
        yield Vertical(id="mc-servers", classes="mc-list")
        yield ActionRow(
            t("mcp.add.title"),
            t("mcp.add.description"),
            [("add", t("mcp.add"))],
            ctx=self.ctx,
            on_press=self.press,
            id="mc-add",
        )
        yield ActionRow(
            t("mcp.catalog.row"),
            t("mcp.catalog.row.description"),
            [("catalog", t("mcp.catalog.browse"))],
            ctx=self.ctx,
            on_press=self.press,
            id="mc-catalog",
        )
        yield ActionRow(
            t("mcp.sync.title"),
            t("mcp.sync.description"),
            [("sync", t("mcp.sync"))],
            ctx=self.ctx,
            on_press=self.press,
            id="mc-sync",
        )
        yield Static("", id="mc-note", classes="mc-note", markup=False)
        yield Group(t("mcp.discovered"))
        yield InfoLine(t("mcp.discovered.description"), classes="s-desc")
        yield Vertical(id="mc-found", classes="mc-list")

    def on_mount(self) -> None:
        super().on_mount()
        self._off_events = self.ctx.host.add_listener(["mcp.changed"], self._on_event)
        self.run_worker(self.reload(), group="mc-load", exclusive=True)

    def on_unmount(self) -> None:
        super().on_unmount()
        if self._off_events:
            self._off_events()
            self._off_events = None

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if self.is_attached:
            self.run_worker(self.reload(), group="mc-load", exclusive=True)

    def note(self, text: str) -> None:
        # nothing to write on when the page closed while the daemon was answering
        for line in self.query("#mc-note").results(Static):
            line.update(Text(text))

    async def reload(self) -> None:
        try:
            projects = await self.ctx.call("project.list")
            self.projects = {
                p["id"]: p.get("display_name") or p["name"] for p in projects.get("projects", [])
            }
            state = await self.ctx.call("mcp.list")
        except Exception as e:
            log.info("mcp.list failed: %s", e)
            if self.is_attached:
                self.note(t("p5.failed", detail=error_words(e)))
            return
        if self.is_attached:
            await self.draw(state)

    async def draw(self, state: dict[str, Any]) -> None:
        # one at a time: a change and the event it causes both end in a redraw
        async with self._draw_lock:
            if not self.is_attached:
                return
            try:
                await self._draw(state)
            except (NoMatches, MountError) as e:  # an error in a worker would end the app
                log.info("the MCP page closed while it was drawn: %s", e)

    async def _draw(self, state: dict[str, Any]) -> None:
        self.state = state
        agents = {a["id"]: a["name"] for a in state["agents"]}
        rows: list[Any] = []
        for s in state["servers"]:
            toggle = ("off", t("mcp.turn_off")) if s["enabled"] else ("on", t("mcp.turn_on"))
            buttons = [toggle, ("edit", t("mcp.edit")), ("remove", t("p5.remove"))]
            if s["transport"] == "http" and not s["header_keys"]:
                # pepo's own sign-in (orca McpServerSignInDialog): for a server that asks for one
                if s.get("sign_in") == "signed-in":
                    buttons.append(("signout", t("mcp.signin.out")))
                else:
                    buttons.append(("signin", t("mcp.signin.in")))
            buttons.append(("workspaces", t("mcp.workspaces.button")))
            rows.append(
                ActionRow(
                    s["name"],
                    server_detail(s, agents, self.projects),
                    buttons,
                    ctx=self.ctx,
                    on_press=lambda action, sid=s["id"]: self.spawn(
                        self.act(action, sid), self.note
                    ),
                    id=f"mc-s-{s['id']}",
                )
            )
        if not rows:
            rows.append(InfoLine(Text(t("mcp.none"), style="dim"), id="mc-none"))
        box = self.query_one("#mc-servers", Vertical)
        await box.remove_children()
        await box.mount(*rows)
        for row, s in zip(rows, state["servers"], strict=False):
            if not s["enabled"]:
                row.state(Text(t("mcp.off") + "  ", style=TOKENS["status-needs"]))
        found: list[Any] = []
        for d in state["discovered"]:
            buttons = [("copy", t("mcp.copy"))]
            if d["scope"] == "user":
                buttons.append(("move", t("mcp.move")))
            detail = f"{d['detail']}\n{', '.join(agents.get(a, a) for a in d['agents'])}"
            if d.get("project_names"):
                detail += "\n" + t("mcp.local.only", folders=", ".join(d["project_names"]))
            found.append(
                ActionRow(
                    d["name"],
                    detail,
                    buttons if d["importable"] else [],
                    ctx=self.ctx,
                    on_press=lambda action, key=d["key"]: self.spawn(
                        self.import_(action, key), self.note
                    ),
                    id=f"mc-d-{d['key']}",
                )
            )
        if not found:
            found.append(InfoLine(Text(t("mcp.discovered.none"), style="dim"), id="mc-found-none"))
        box = self.query_one("#mc-found", Vertical)
        await box.remove_children()
        await box.mount(*found)
        for row, d in zip(found, state["discovered"], strict=False):
            if not d["importable"]:
                row.state(Text(t("mcp.stays"), style="dim"))

    async def spawn(self, work: Any, on_error: Any) -> None:
        """Run a listed row's action in the section's own worker and return at once. The list is
        drawn again while such an action is still under way (the daemon's event comes before its
        answer), and a row that is removed takes its own worker with it."""

        async def run() -> None:
            try:
                await work
            except Exception as e:
                if self.is_attached:
                    on_error(error_words(e))

        self.run_worker(run(), group="row-action")

    def redraw(self, state: dict[str, Any]) -> None:
        """Redraw from a row's own press handler: the rows are replaced, so the drawing runs in
        the section's worker, not in the worker of a row that is about to go."""
        self.run_worker(self.draw(state), group="mc-draw")

    def _server(self, sid: str) -> dict[str, Any] | None:
        return next((s for s in (self.state or {}).get("servers", []) if s["id"] == sid), None)

    def _form(self, server: dict[str, Any] | None) -> None:
        if self.state is None:
            return
        projects = sorted((name, pid) for pid, name in self.projects.items())
        self.app.push_screen(
            McpServerScreen(self.ctx.client, self.state["agents"], projects, server), self._saved
        )

    def _saved(self, state: dict[str, Any] | None) -> None:
        if state:
            self.redraw(state)

    async def press(self, name: str) -> None:
        self.note("")
        if name == "add":
            self._form(None)
        elif name == "sync":
            await self.draw(await self.ctx.call("mcp.sync"))
        elif name == "catalog":
            catalog = await self.ctx.call("mcp.catalog")
            self.app.push_screen(CatalogScreen(catalog), self._picked)

    def _picked(self, entry: dict[str, Any] | None) -> None:
        """A catalog entry was chosen: a site to pick first, a token to paste, or add it."""
        if entry is None or self.state is None:
            return
        if entry.get("variable"):
            v = entry["variable"]
            hint = v.get("hint") or ", ".join(c["value"] for c in v.get("choices") or [])
            self.app.push_screen(
                TextScreen(v["label"], hint, v["default"]),
                lambda value, e=entry: self._add_entry(e, value) if value is not None else None,
            )
        else:
            self._add_entry(entry, None)

    def _add_entry(self, entry: dict[str, Any], variable: str | None) -> None:
        if entry["header_keys"]:
            url = entry["url"]
            if entry.get("variable"):
                key = "{" + entry["variable"]["key"] + "}"
                url = url.replace(key, variable or entry["variable"]["default"])
            projects = sorted((name, pid) for pid, name in self.projects.items())
            prefill = {
                "name": entry["id"],
                "url": url,
                "catalog": entry["id"],
                "pairs": "".join(f"{k}=Bearer \n" for k in entry["header_keys"]),
            }
            self.app.push_screen(
                McpServerScreen(
                    self.ctx.client, (self.state or {})["agents"], projects, None, prefill
                ),
                self._saved,
            )
            return
        self.run_worker(self._add_from_catalog(entry, variable), group="mc-change")

    async def _add_from_catalog(self, entry: dict[str, Any], variable: str | None) -> None:
        params: dict[str, Any] = {"name": entry["id"], "catalog": entry["id"]}
        if variable:
            params["variable"] = variable
        try:
            state = await self.ctx.call("mcp.add", params)
        except Exception as e:
            self.note(error_words(e))
            return
        await self.draw(state)
        added = next((s for s in state["servers"] if s.get("catalog") == entry["id"]), None)
        if added is not None and added.get("sign_in") == "signed-out":
            await self.sign_in(added)

    async def sign_in(self, server: dict[str, Any]) -> None:
        """Start pepo's sign-in and show its address; mcp.changed redraws when it is done."""
        res = await self.ctx.call("mcp.sign-in", {"id": server["id"]})
        self.app.push_screen(
            SignInLinkScreen(res["name"], res["url"]), lambda go, u=res["url"]: self._open(go, u)
        )
        await self.reload()

    def _open(self, go: bool | None, url: str) -> None:
        if go:
            import webbrowser

            try:
                webbrowser.open(url)
            except Exception:  # no browser on this machine: the address was shown
                pass

    async def act(self, action: str, sid: str) -> None:
        self.note("")
        server = self._server(sid)
        if server is None:
            return
        if action in ("on", "off"):
            self.redraw(await self.ctx.call("mcp.update", {"id": sid, "enabled": action == "on"}))
        elif action == "edit":
            self._form(server)
        elif action == "remove":
            self.app.push_screen(
                AskScreen(
                    t("mcp.remove.title", name=server["name"]), t("mcp.remove.body"), t("p5.remove")
                ),
                lambda yes, s=sid: self._removed(s, yes),
            )
        elif action == "signin":
            await self.sign_in(server)
        elif action == "signout":
            self.redraw(await self.ctx.call("mcp.sign-out", {"id": sid}))
        elif action == "workspaces":
            projects = sorted((name, pid) for pid, name in self.projects.items())
            self.app.push_screen(
                WorkspacesScreen(server["name"], server.get("workspaces") or {}, projects),
                lambda ws, s=server: self._workspaces(s, ws),
            )

    def _workspaces(self, server: dict[str, Any], ws: dict[str, Any] | None) -> None:
        if ws is None:
            return
        params: dict[str, Any] = {"id": server["id"], "workspaces": ws}
        if not server.get("bridge"):
            params["bridge"] = True  # only the bridge can tell one workspace from another
        self.run_worker(self._update(params), group="mc-change")

    async def _update(self, params: dict[str, Any]) -> None:
        try:
            await self.draw(await self.ctx.call("mcp.update", params))
        except Exception as e:
            self.note(error_words(e))

    def _removed(self, sid: str, yes: bool | None) -> None:
        if yes:
            self.run_worker(self._remove(sid), group="mc-change")

    async def _remove(self, sid: str) -> None:
        try:
            await self.draw(await self.ctx.call("mcp.remove", {"id": sid}))
        except Exception as e:
            self.note(error_words(e))

    async def import_(self, action: str, key: str) -> None:
        self.note("")
        self.redraw(await self.ctx.call("mcp.import", {"key": key, "mode": action}))


def make(ctx: SettingsContext) -> McpServersSection:
    return McpServersSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "mcp-servers",
            "ai",
            t("mcp.title"),
            t("mcp.description"),
            order=20,
            factory=make,
            search=(
                SearchEntry(
                    t("mcp.title"),
                    t("mcp.description"),
                    ("mcp", "server", "tools", "claude", "codex", "cursor", "gemini", "opencode"),
                ),
                SearchEntry(
                    t("mcp.add.title"), t("mcp.add.description"), ("add", "command", "url")
                ),
                SearchEntry(
                    t("mcp.discovered"), t("mcp.discovered.description"), ("import", "move", "copy")
                ),
            ),
        )
    )

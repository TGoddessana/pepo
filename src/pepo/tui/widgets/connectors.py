"""Right panel tab "Connectors" (P3 lane K): every bot's connectors with their live state.

One block per bot (its name as a grey label), one row per connector: a state glyph in its status
color, the service and the connector's label, then a dim line with the state in words and its
detail (the error text, what token is missing). Data: connectors.list + bot.list; live:
connector.status, connector.changed, bot.changed. The tab ends with "+ Connect a service" (v2.7,
screens/connect.py); changing and removing stay in `pepo connectors`.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static

from pepo.contracts.connectors import KIND_LABEL
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.screens.connect import ConnectScreen
from pepo.tui.screens.forms import FormButton
from pepo.tui.theme import TOKENS

from .bot_home import call_or

log = logging.getLogger("pepo.tui.connectors")

TOPICS = ["connector.status", "connector.changed", "bot.changed"]
DIM = TOKENS["section-label"]
# state -> (glyph, status color token)
LOOKS = {
    "connected": ("●", "status-working"),
    "connecting": ("...", "status-waiting"),
    "needs_token": ("!", "status-needs"),
    "error": ("x", "status-failed"),
    "off": ("-", "status-idle"),
}


def state_words(state: str) -> str:
    return t(f"connectors.state.{state}")


class ConnectorsPanel(VerticalScroll):
    DEFAULT_CSS = """
    ConnectorsPanel { height: 1fr; background: $pane-panel; padding: 0 1; }
    ConnectorsPanel .panel-label { padding: 1 0 1 0; }
    ConnectorsPanel #connectors-body { height: auto; }
    ConnectorsPanel #connectors-add { margin: 1 0 0 0; }
    ConnectorsPanel #connectors-hint { height: auto; color: $text-muted; padding: 1 0 0 0; }
    """

    def __init__(self, ctx: ext.ViewContext, **kw: Any) -> None:
        super().__init__(id="connectors-panel", **kw)
        self.ctx = ctx
        self.connectors: dict[str, dict[str, Any]] = {}
        self.statuses: dict[str, dict[str, Any]] = {}
        self.bot_names: dict[str, str] = {}
        self.loaded = False
        self._off: Any = None

    def compose(self) -> ComposeResult:
        # the app replaces the tab's placeholder (label included) with this widget
        yield Static(t("panel.connectors").upper(), classes="panel-label")
        yield Static(Text(t("connectors.panel.loading"), DIM), id="connectors-body")
        yield FormButton(f"+ {t('connectors.panel.add')}", id="connectors-add", classes="-first")
        yield Static(Text(t("connectors.panel.hint"), DIM), id="connectors-hint")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event([*TOPICS, ext.CONNECTED, ext.RECONNECTED], self._on_event)
        if self.ctx.connected:
            self.call_after_refresh(self._first_load)

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def _first_load(self) -> None:
        try:
            await self.load()
        except Exception:
            log.exception("connectors panel failed to load")

    async def load(self) -> None:
        client = self.ctx.client
        res = await call_or(client, "connectors.list", {}, {"connectors": [], "statuses": []})
        bots = await call_or(client, "bot.list", {}, {"bots": []})
        self.connectors = {c["id"]: c for c in res.get("connectors", [])}
        self.statuses = {s["connector_id"]: s for s in res.get("statuses", [])}
        self.bot_names = {b["id"]: b["name"] for b in bots.get("bots", [])}
        self.loaded = True
        self.render_rows()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic in (ext.CONNECTED, ext.RECONNECTED):
            await self._first_load()
            return
        if topic == "connector.status":
            st = data.get("status") or {}
            if st.get("connector_id"):
                self.statuses[st["connector_id"]] = st
        elif topic == "connector.changed":
            c = data.get("connector") or {}
            if c.get("id"):
                if data.get("removed"):
                    self.connectors.pop(c["id"], None)
                    self.statuses.pop(c["id"], None)
                else:
                    self.connectors[c["id"]] = c
        elif topic == "bot.changed":
            bot = data.get("bot") or {}
            if bot.get("id"):
                if data.get("removed"):
                    self.bot_names.pop(bot["id"], None)
                    self.connectors = {
                        k: c for k, c in self.connectors.items() if c["bot_id"] != bot["id"]
                    }
                else:
                    self.bot_names[bot["id"]] = bot.get("name") or bot["id"]
        else:
            return
        self.render_rows()

    # ------------------------------------------------------------ drawing

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        bots = sorted(((n, i) for i, n in self.bot_names.items()), key=lambda b: b[0].lower())
        if bots:
            self.app.push_screen(ConnectScreen(self.ctx.client, bots))

    def body(self) -> Text:
        out = Text()
        if not self.connectors:
            out.append(t("connectors.panel.empty"), DIM)
            return out
        by_bot: dict[str, list[dict[str, Any]]] = {}
        for c in sorted(self.connectors.values(), key=lambda c: (c["created_at"], c["id"])):
            by_bot.setdefault(c["bot_id"], []).append(c)
        first = True
        for bot_id in sorted(by_bot, key=lambda b: self.bot_names.get(b, b).lower()):
            if not first:
                out.append("\n\n")  # a blank line between bots
            first = False
            out.append(self.bot_names.get(bot_id, bot_id).upper(), style=f"bold {DIM}")
            for c in by_bot[bot_id]:
                out.append("\n")
                out.append_text(self.row(c))
        return out

    def row(self, c: dict[str, Any]) -> Text:
        st = self.statuses.get(c["id"]) or {}
        state = st.get("state") or ("off" if not c.get("enabled", True) else "connecting")
        glyph, color = LOOKS.get(state, ("?", "status-idle"))
        kind = KIND_LABEL.get(c["kind"], c["kind"])
        line = Text()
        line.append(f"{glyphs.sym(glyph)} ", style=TOKENS[color])
        line.append(kind, style="bold")
        label = c.get("label")
        if label and label != kind:
            line.append(f"  {label}", style=DIM)
        detail = st.get("detail")
        words = state_words(state)
        sub = f"{words}: {detail}" if detail else words
        line.append("\n  ")
        line.append(sub, style=TOKENS[color] if state in ("error", "needs_token") else DIM)
        return line

    def render_rows(self) -> None:
        if not self.is_mounted:
            return
        self.query_one("#connectors-add").display = bool(self.bot_names)
        self.query_one("#connectors-body", Static).update(self.body())

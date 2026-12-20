"""Right panel: Home (bot Home, P2), tabs registered by plugins (v2.3: ext.register_panel_tab,
e.g. Connectors, People), then workspace previews (docs/06 section 2).
P2 lanes replace the Home pane through `Panel.set_home(widget)`; registered tabs are filled by the
app through `Panel.set_tab(tab_id, widget)`."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import ContentSwitcher, Static

from pepo.tui.i18n import t
from pepo.tui.plugins.workspace import selected, show
from pepo.tui.screens.forms import FormButton

from .tabs import TabInfo, TabStrip

PANEL_TABS = [
    ("home", "panel.home", None),
    ("source-control", "panel.source_control", None),
    ("checks", "panel.checks", None),
    ("ports", "panel.ports", None),
    ("explorer", "panel.explorer", None),
]


def panel_tabs() -> list[tuple[str, str, str | None]]:
    """Home, the registered tabs in order, then workspace previews."""
    from pepo.tui import ext

    reg = [(p.tab_id, p.title_key, None) for p in ext.load_plugins().panel_tabs]
    return [PANEL_TABS[0], *reg, *PANEL_TABS[1:]]


PREVIEWS = {
    "source-control": ("source", "status"),
    "checks": ("review", "checks"),
    "ports": ("local", "ports"),
    "explorer": ("local", "tree"),
}


def preview(name, data):
    if name == "source-control":
        yield f"{data['branch']}  +{data['ahead']} -{data['behind']}"
        if data["upstream"]:
            yield data["upstream"]
        for row in data["files"][:100]:
            group = t("source." + ("untracked" if row["status"] == "?" else row["scope"]))
            yield f"{group} {row['status']} {row['path']}"
    elif name == "checks":
        for row in data["pr"].get("rows", []):
            yield f"{row['result']}  {row['name']}"
    elif name == "ports":
        for row in data["rows"]:
            yield f":{row['port']}  {row['process']}  {row['pid']}"
    else:
        for row in data["rows"]:
            yield f"{row['status']} {row['path']}" + ("/" if row["kind"] == "dir" else "")


class Panel(Vertical):
    DEFAULT_CSS = """
    Panel { width: 38; height: 1fr; background: $pane-panel; }
    Panel > TabStrip { background: $pane-panel; }
    Panel > ContentSwitcher { height: 1fr; }
    Panel .panel-later { color: $text-muted; padding: 1 1; height: auto; }
    Panel .panel-label { color: $section-label; text-style: bold; padding: 1 1 0 1; height: auto; }
    """

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.active = "home"
        self.tabs: list[tuple[str, str, str | None]] = list(PANEL_TABS)

    def compose(self) -> ComposeResult:
        self.tabs = panel_tabs()
        yield TabStrip(
            [TabInfo(tid, t(key)) for tid, key, _ in self.tabs], self.active, id="panel-tabs"
        )
        with ContentSwitcher(initial="panel-home", id="panel-switcher"):
            for tid, key, _ in self.tabs:
                with Vertical(id=f"panel-{tid}"):
                    yield Static(t(key).upper(), classes="panel-label")
                    if tid in PREVIEWS:
                        yield FormButton(t("p4.open"), id=f"launch-{tid}")
                        with VerticalScroll():
                            yield Static(
                                "", id=f"preview-{tid}", markup=False, classes="panel-later"
                            )
                    else:
                        yield Static(t("panel.home_later"), classes="panel-later")

    def on_mount(self):
        self._preview_key = None
        self._poll_at = 0
        self.set_interval(0.75, self.update_preview)

    def on_form_button_pressed(self, event):
        if (event.button.id or "").startswith("launch-"):
            event.stop()
            show(self.app, event.button.id[7:])

    def update_preview(self):
        from time import monotonic

        if self.active not in PREVIEWS or not self.screen.is_current:
            self._preview_key = None
            return
        wt = selected(self.app)
        key = (self.active, wt.id if wt else None)
        target = self.query_one("#preview-" + self.active, Static)
        if not wt:
            self._preview_key = None
            target.update(t("p4.select"))
            return
        if key != self._preview_key:
            target.update(t("p4.loading"))
        elif monotonic() < self._poll_at:
            return
        self._preview_key = key
        self._poll_at = monotonic() + (30 if self.active == "checks" else 4)
        self.run_worker(self.load_preview(key, target), exclusive=True, group="preview")

    async def load_preview(self, key, target):
        name, wid = key
        domain, action = PREVIEWS[name]
        try:
            result = await self.app.client.call(
                "workspace." + domain, dict(action=action, worktree_id=wid, data={"limit": 100})
            )
            content = "\n".join(preview(name, result)) or t("p4.none")
        except Exception as e:
            content = str(e)
        if self._preview_key == key and getattr(selected(self.app), "id", None) == wid:
            target.update(content)

    def select(self, tab_id: str) -> None:
        if tab_id not in {tid for tid, _, _ in self.tabs}:
            return
        self.active = tab_id
        self.query_one("#panel-switcher", ContentSwitcher).current = f"panel-{tab_id}"
        strip = self.query_one("#panel-tabs", TabStrip)
        strip.set_tabs(strip.tabs, tab_id)
        self.update_preview()

    def cycle(self, step: int = 1) -> None:
        ids = [tid for tid, _, _ in self.tabs]
        self.select(ids[(ids.index(self.active) + step) % len(ids)])

    def on_tab_strip_selected(self, event: TabStrip.Selected) -> None:
        event.stop()
        self.select(event.tab_id)

    async def set_home(self, widget: Widget) -> None:
        await self.set_tab("home", widget)

    async def set_tab(self, tab_id: str, widget: Widget) -> None:
        pane = self.query_one(f"#panel-{tab_id}", Vertical)
        await pane.remove_children()
        await pane.mount(widget)

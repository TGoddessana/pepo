"""Lane K's TUI plugin: the right panel tab "Connectors"."""

from __future__ import annotations

from pepo.tui import ext


def register() -> None:
    from pepo.tui.widgets.connectors import ConnectorsPanel

    ext.register_panel_tab(
        "connectors", "panel.connectors", lambda ctx: ConnectorsPanel(ctx), order=10
    )

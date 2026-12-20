"""Orchestration TUI plugin: the workers of a chat under it (dock and permission prompts; see
pepo/tui/ext.py). The palette reaches Settings > Orchestration through the row every settings
section gets ("Settings: Orchestration", pepo.tui.plugins.settings), so there is no second row."""

from __future__ import annotations

from pepo.tui import ext


def _dock(ctx: ext.ViewContext, chat_id: str):
    from pepo.tui.widgets.worker_dock import WorkerDock

    return WorkerDock(ctx, chat_id, id="worker-dock")


def register() -> None:
    ext.register_chat_addon(_dock)

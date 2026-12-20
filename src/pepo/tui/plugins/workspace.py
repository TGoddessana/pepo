"""P4 actions share the same worktree selection as the terminal group."""

from pepo.tui.i18n import t
from pepo.tui.keymap import WORKSPACE_TOOLS
from pepo.tui.widgets.palette import PaletteItem, register_source


def selected(app):
    state = app.state
    layout = state.layout_value
    return state.worktrees.get(layout.active_group) or state.worktrees.get(layout.selected_worktree)


def show(app, name):
    if name in ("board", "cleanup"):
        from pepo.tui.screens.board import BoardScreen

        app.push_screen(BoardScreen(name == "cleanup"))
        return
    wt = selected(app)
    if not wt:
        app.notify(t("p4.select"))
        return
    if name == "source-control":
        from pepo.tui.screens.source import SourceScreen

        screen = SourceScreen(wt.id)
    elif name in ("review", "checks"):
        from pepo.tui.screens.review import ReviewScreen

        screen = ReviewScreen(wt.id, checks=name == "checks")
    else:
        from pepo.tui.screens.local import ExplorerScreen, PortsScreen

        screen = (PortsScreen if name == "ports" else ExplorerScreen)(wt.id)
    app.push_screen(screen)


def items(app):
    return [
        PaletteItem(
            "workspace:" + name,
            t("p4." + name),
            "action",
            lambda a, n=name: show(a, n),
            meta=app.keymap.label("workspace." + name),
        )
        for name in WORKSPACE_TOOLS
    ]


def register():
    register_source("workspace", items)

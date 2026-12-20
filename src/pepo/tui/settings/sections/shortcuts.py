"""Settings > Shortcuts (docs/08 section 6). orca: settings/shortcuts/ShortcutsPane.tsx,
ShortcutTerminalPolicyControl.tsx:25-65, ShortcutFilterRail.tsx, ShortcutCommandBlock.tsx,
KeybindingsFileActions.tsx, KeybindingFileDiagnostics.tsx.

Two settings: "Shortcuts in terminal" (settings.json terminal_shortcut_policy) and the list of
every action in tui/keymap.py with its keys. A key is recorded by pressing it; what changes goes to
PEPO_HOME/keybindings.json, written here in the TUI process with everything else in the file kept
(tui/keybindings.py), and the app applies it at once."""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Input, Static

from pepo.tui import keybindings as kb
from pepo.tui.i18n import t
from pepo.tui.keymap import ACTIONS, BY_ID, PREFIX, canonical, show_key, write_key
from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")

FILTERS = ("all", "modified", "unassigned", "conflicts")

# tests replace these two; nothing in a test may reach the person's tmux or editor
tmux_prefixes = kb.tmux_prefixes


def run_editor(app: Any, path: Any) -> None:
    """$VISUAL / $EDITOR on the file, with the screen handed over until it ends."""
    command = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    with app.suspend():
        subprocess.run([*shlex.split(command), str(path)], check=False)


class ShortcutRow(Static, can_focus=True):
    """One action: its name, its keys and what is special about them. Enter records a key."""

    DEFAULT_CSS = """
    ShortcutRow { height: 1; padding: 0 1; }
    ShortcutRow:focus { background: $pane-row-focus; text-style: bold; }
    ShortcutRow.-recording { background: $focus-bar; color: $pane-main; }
    """
    BINDINGS = [
        Binding("enter", "verb('record')", show=False),
        Binding("r", "verb('reset')", show=False),
        Binding("d,delete,backspace", "verb('disable')", show=False),
        Binding("a", "verb('add')", show=False),
        Binding("up", "step(-1)", show=False),
        Binding("down", "step(1)", show=False),
    ]

    class Verb(Message):
        def __init__(self, row: ShortcutRow, verb: str) -> None:
            self.row, self.verb = row, verb
            super().__init__()

    class Captured(Message):
        def __init__(self, row: ShortcutRow, key: str, mode: str) -> None:
            self.row, self.key, self.mode = row, key, mode
            super().__init__()

    class Cancelled(Message):
        def __init__(self, row: ShortcutRow) -> None:
            self.row = row
            super().__init__()

    def __init__(self, action_id: str, line: Text, **kw: Any) -> None:
        super().__init__(line, **kw)
        self.action_id = action_id
        self.recording: str | None = None  # "record" | "add"

    @property
    def capturing(self) -> bool:
        return self.recording is not None

    def start(self, mode: str) -> None:
        self.recording = mode
        self.add_class("-recording")
        self.focus()

    def stop(self) -> None:
        self.recording = None
        self.remove_class("-recording")

    def action_verb(self, verb: str) -> None:
        self.post_message(self.Verb(self, verb))

    def action_step(self, delta: int) -> None:
        rows = list(self.screen.query(ShortcutRow))
        if self in rows:
            i = rows.index(self) + delta
            if 0 <= i < len(rows):
                rows[i].focus()

    def capture_key(self, key: str) -> None:
        mode = self.recording or "record"
        if canonical(key) == "escape":
            self.stop()
            self.post_message(self.Cancelled(self))
            return
        self.post_message(self.Captured(self, canonical(key), mode))

    def on_key(self, event: events.Key) -> None:
        if self.recording is None:
            return
        event.stop()
        event.prevent_default()
        self.capture_key(event.key)

    def on_click(self, event: events.Click) -> None:
        self.focus()
        if event.chain == 2:
            self.post_message(self.Verb(self, "record"))


class ShortcutsSection(SectionBody):
    DEFAULT_CSS = """
    ShortcutsSection #sc-intro { color: $text-muted; height: auto; margin-top: 1; }
    ShortcutsSection #sc-file { color: $status-needs; height: auto; margin-top: 1; }
    ShortcutsSection #sc-tools { height: 3; margin-top: 1; }
    ShortcutsSection #sc-search { width: 30; border: none; height: 1; padding: 0 1;
        background: $field; color: $field-text; margin-bottom: 1; }
    ShortcutsSection #sc-search:focus { background: $field-focus; }
    ShortcutsSection #sc-list { height: auto; margin-top: 1; }
    ShortcutsSection #sc-note { height: auto; margin-top: 1; color: $text-muted; }
    ShortcutsSection #sc-note.-error { color: $status-failed; }
    ShortcutsSection #sc-note.-warn { color: $status-needs; }
    ShortcutsSection #sc-buttons { height: 1; margin-top: 1; }
    ShortcutsSection #sc-buttons FormButton { margin-left: 0; margin-right: 2; }
    """

    def __init__(self, ctx: SettingsContext) -> None:
        super().__init__(ctx, t("shortcuts.title"), t("shortcuts.description"))
        self.filter = "all"
        self.query_text = ""
        self.wanted: str | None = None  # the action whose row has the cursor
        self._off_keymap: Any = None
        self.note_kind = ""

    @property
    def app_keymap(self) -> kb.Keymap:
        return self.ctx.host.keymap

    def compose_rows(self) -> ComposeResult:
        yield _PolicyRow(
            "terminal_shortcut_policy",
            t("shortcuts.policy.title"),
            [
                (t("shortcuts.policy.pepo-first"), "pepo-first"),
                (t("shortcuts.policy.terminal-first"), "terminal-first"),
            ],
            t("shortcuts.policy.description"),
            ctx=self.ctx,
        )
        yield Group(t("shortcuts.group"))
        yield Static("", id="sc-intro", markup=False)
        yield Static("", id="sc-file", markup=False)
        with Vertical(id="sc-tools"):
            yield Input(placeholder=t("shortcuts.search"), id="sc-search")
            yield Choice([(t(f"shortcuts.filter.{f}"), f) for f in FILTERS], id="sc-filter")
        yield Vertical(id="sc-list")
        yield Static("", id="sc-note", markup=False)
        with Horizontal(id="sc-buttons"):
            yield FormButton(t("shortcuts.record"), id="sc-b-record")
            yield FormButton(t("shortcuts.reset"), id="sc-b-reset")
            yield FormButton(t("shortcuts.disable"), id="sc-b-disable")
            yield FormButton(t("shortcuts.add"), id="sc-b-add")
        with Horizontal(id="sc-files"):
            yield FormButton(t("shortcuts.edit"), id="sc-b-edit")
            yield FormButton(t("shortcuts.reload"), id="sc-b-reload")

    def on_mount(self) -> None:
        super().on_mount()
        self._off_keymap = self.ctx.host.on_keymap(lambda km: self.run_worker(self.draw()))
        self.run_worker(self.draw(), group="sc-draw", exclusive=True)

    def on_unmount(self) -> None:
        super().on_unmount()
        if self._off_keymap:
            self._off_keymap()

    # ------------------------------------------------------------------ the list

    def visible(self, km: kb.Keymap) -> list[str]:
        q = self.query_text.casefold().strip()
        bad = km.conflicts()
        out = []
        for a in ACTIONS:
            keys = km.of(a.id)
            words = " ".join(
                [a.title, a.id, *[show_key(k) for k in keys], *[write_key(k) for k in keys]]
            )
            if q and q not in words.casefold():
                continue
            if self.filter == "modified" and not km.modified(a.id):
                continue
            if self.filter == "unassigned" and keys:
                continue
            if self.filter == "conflicts" and not any(k in bad for k in keys):
                continue
            out.append(a.id)
        return out

    def row_text(self, aid: str, km: kb.Keymap, tmux: list[str]) -> Text:
        action = BY_ID[aid]
        keys = km.of(aid)
        bad = km.conflicts()
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{action.title:<42}", style="bold" if keys else "dim")
        shown = action.label or ", ".join(show_key(k) for k in keys)
        line.append(shown or t("shortcuts.unassigned"), style="" if keys else "dim")
        flags = []
        if action.fixed:
            flags.append(t("shortcuts.fixed"))
        if km.modified(aid):
            flags.append(t("shortcuts.modified"))
        if any(k in bad for k in keys):
            flags.append(t("shortcuts.conflict"))
        if flags:
            line.append(
                "   " + " ".join(f"[{f}]" for f in flags), style=f"dim {TOKENS['status-needs']}"
            )
        return line

    async def draw(self) -> None:
        if not self.is_attached:
            return
        km = self.app_keymap
        tmux = tmux_prefixes()
        box = self.query_one("#sc-list", Vertical)
        await box.remove_children()
        ids = self.visible(km)
        rows = [
            ShortcutRow(aid, self.row_text(aid, km, tmux), id=f"sc-{aid.replace('.', '-')}")
            for aid in ids
        ]
        if rows:
            await box.mount(*rows)
        else:
            await box.mount(Static(t("shortcuts.nothing"), classes="s-desc"))
        want = next((r for r in rows if r.action_id == self.wanted), None)
        if want is not None and self.screen.focused is None:
            want.focus()
        self.query_one("#sc-intro", Static).update(
            t("shortcuts.intro", path=str(self.ctx.host.keys_path))
        )
        self._file_status(km)

    def _file_status(self, km: kb.Keymap) -> None:
        loaded = km.loaded
        line = ""
        if loaded.broken:
            line = t("shortcuts.file_broken", path=str(loaded.path), reason=loaded.broken)
        elif loaded.problems:
            line = (
                t("shortcuts.file_problems", count=len(loaded.problems))
                + "\n"
                + "\n".join(f"  {p}" for p in loaded.problems)
            )
        self.query_one("#sc-file", Static).update(line)

    def note(self, text: str, kind: str = "") -> None:
        n = self.query_one("#sc-note", Static)
        n.update(text)
        n.set_class(kind == "error", "-error")
        n.set_class(kind == "warn", "-warn")

    # ------------------------------------------------------------------ what the person does

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "sc-search":
            event.stop()
            self.query_text = event.value
            self.run_worker(self.draw(), group="sc-draw", exclusive=True)

    def on_choice_changed(self, event: Choice.Changed) -> None:
        if event.choice.id == "sc-filter":
            event.stop()
            self.filter = event.choice.value
            self.run_worker(self.draw(), group="sc-draw", exclusive=True)

    def current(self) -> ShortcutRow | None:
        focused = self.screen.focused
        if isinstance(focused, ShortcutRow):
            self.wanted = focused.action_id
            return focused
        return next((r for r in self.query(ShortcutRow) if r.action_id == self.wanted), None)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        if isinstance(event.widget, ShortcutRow):
            self.wanted = event.widget.action_id

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        bid = event.button.id or ""
        if bid == "sc-b-edit":
            self.edit_file()
        elif bid == "sc-b-reload":
            self.reload()
        elif bid.startswith("sc-b-"):
            row = self.current()
            if row is None:
                self.note(t("shortcuts.pick_first"), "warn")
                return
            self.do(row, bid.removeprefix("sc-b-"))

    def on_shortcut_row_verb(self, event: ShortcutRow.Verb) -> None:
        event.stop()
        self.do(event.row, event.verb)

    def on_shortcut_row_cancelled(self, event: ShortcutRow.Cancelled) -> None:
        event.stop()
        self.note("")

    def do(self, row: ShortcutRow, verb: str) -> None:
        aid = row.action_id
        action = BY_ID[aid]
        if action.fixed:
            self.note(f"{action.title}: {t('shortcuts.fixed')}", "warn")
            return
        if verb in ("record", "add"):
            row.start(verb)
            self.note(
                t(
                    "shortcuts.recording_prefix"
                    if action.scope == "prefix"
                    else "shortcuts.recording"
                )
            )
        elif verb == "reset":
            self.save(aid, kb.DEFAULT)
        elif verb == "disable":
            self.save(aid, [])

    def on_shortcut_row_captured(self, event: ShortcutRow.Captured) -> None:
        event.stop()
        row = event.row
        aid = row.action_id
        action = BY_ID[aid]
        key = event.key
        text = write_key(f"{PREFIX} {key}" if action.scope == "prefix" else key)
        if action.scope == "prefix" and key == PREFIX:
            self.note(
                t("shortcuts.cant_send", reason="Ctrl+] is the prefix key.")
                + " "
                + t("shortcuts.retry"),
                "error",
            )
            return
        parsed, reason = kb.check_key(aid, text)
        if parsed is None:
            self.note(t("shortcuts.cant_send", reason=reason) + " " + t("shortcuts.retry"), "error")
            return  # the row keeps listening
        row.stop()
        current = self.app_keymap.of(aid)
        keys = [*current, parsed] if event.mode == "add" else [parsed]
        keys = list(dict.fromkeys(keys))
        warnings: list[str] = []
        km = self.app_keymap
        others = [BY_ID[o].title for o in km.owners().get(parsed, []) if o != aid]
        if others:
            warnings.append(
                t("shortcuts.also_used", shown=show_key(parsed), actions=", ".join(others))
            )
        if parsed in tmux_prefixes():
            warnings.append(t("shortcuts.tmux_prefix", shown=show_key(parsed)))
        self.save(aid, keys, warnings)

    def save(self, aid: str, keys: Any, warnings: list[str] | None = None) -> None:
        host = self.ctx.host
        try:
            kb.write_binding(host.keys_path, aid, keys)
        except Exception as e:
            self.note(t("shortcuts.write_failed", path=str(host.keys_path), detail=str(e)), "error")
            return
        km = host.reload_keymap()
        action = BY_ID[aid]
        if keys is kb.DEFAULT:
            msg = t(
                "shortcuts.saved_default",
                action=action.title,
                keys=km.label(aid) or t("shortcuts.no_key"),
            )
        elif not keys:
            msg = t("shortcuts.saved_none", action=action.title)
        else:
            msg = t(
                "shortcuts.saved", action=action.title, keys=", ".join(show_key(k) for k in keys)
            )
        if warnings:
            msg += "\n" + " ".join(warnings)
        self.note(msg, "warn" if warnings else "")
        self.wanted = aid

    def reload(self) -> None:
        km = self.ctx.host.reload_keymap()
        self.note(t("shortcuts.reloaded", path=str(km.loaded.path)))

    def edit_file(self) -> None:
        host = self.ctx.host
        try:
            if not host.keys_path.exists():  # a file to edit: the default shape
                kb._atomic_write(
                    host.keys_path,
                    {
                        "version": kb.FILE_VERSION,
                        "keybindings": {},
                        "platforms": {"darwin": {}, "linux": {}},
                    },
                )
            run_editor(host, host.keys_path)
        except Exception as e:
            self.note(t("shortcuts.no_editor", detail=str(e)), "error")
            return
        self.reload()

    def focus_entry(self, title: str) -> bool:
        if title == t("shortcuts.policy.title"):
            return super().focus_entry(title)
        self.query_one("#sc-search", Input).focus()
        return True


class _PolicyRow(ChoiceRow):
    def show(self, settings: Any) -> None:
        super().show(settings)
        hint = t(
            "shortcuts.policy.hint_pepo"
            if settings.terminal_shortcut_policy == "pepo-first"
            else "shortcuts.policy.hint_terminal"
        )
        self.query_one(".r-desc", Static).update(f"{self.description}\n{hint}")


def make(ctx: SettingsContext) -> ShortcutsSection:
    return ShortcutsSection(ctx)


def register() -> None:
    entries = [
        SearchEntry(
            t("shortcuts.policy.title"),
            t("shortcuts.policy.description"),
            ("terminal", "pepo first", "terminal first", "intercept"),
        ),
        SearchEntry(
            t("shortcuts.group").capitalize(),
            t("shortcuts.intro", path="keybindings.json"),
            (
                "keybindings",
                "keys",
                "hotkey",
                "record",
                "reset",
                "disable",
                "conflicts",
                "edit file",
                "reload",
            ),
        ),
    ]
    register_section(
        SectionSpec(
            "shortcuts",
            "interface",
            t("shortcuts.title"),
            t("shortcuts.description"),
            order=40,
            factory=make,
            search=tuple(entries)
            + tuple(SearchEntry(a.title, a.id) for a in ACTIONS if not a.fixed),
        )
    )

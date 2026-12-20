"""Bot templates: a window over New bot (orca: BotTemplatesDialog.tsx). Search and categories on
top, the list on the left, what the picked one comes with on the right. Closes with the template,
BLANK for a blank bot, or None (back)."""

from __future__ import annotations

from typing import Any, Literal

from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.contracts.connectors import KIND_LABEL
from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.bot_face import bot_hue

from .forms import FormButton

CATEGORIES = ["coding", "releases", "support", "planning", "ops", "personal"]
ALL = "all"
BLANK: Literal["blank"] = "blank"
SIDE_BY_SIDE = 96  # narrower windows put the details under the list

_WEEK_DAYS = ("mondays", "tuesdays", "wednesdays", "thursdays", "fridays", "saturdays", "sundays")


def schedule_word(tp: dict[str, Any]) -> str | None:
    """ "daily", "weekly", "monthly" or "scheduled" for a template that runs on its own, else
    None. The daemon sends each schedule as "<when>: <what>" (bots/templates/rpc.as_record), the
    when in the catalog's words ("Weekdays at 9 AM", "Mondays at 9 AM", "1st of each month")."""
    whens = [str(s).split(":", 1)[0].lower() for s in tp.get("schedules") or []]
    if not whens:
        return None
    for word, hit in (
        ("daily", lambda w: w.startswith(("daily", "weekdays", "every day")) or "every " in w),
        ("weekly", lambda w: w.startswith(_WEEK_DAYS)),
        ("monthly", lambda w: "month" in w),
    ):
        if any(hit(w) for w in whens):
            return t(f"new_bot.schedule.{word}")
    return t("new_bot.schedule.scheduled")


def category_label(c: str) -> str:
    key = f"new_bot.category.{c}"
    label = t(key)
    return c.capitalize() if label == key else label


class CategoryChips(Static):
    """All | Coding | ...: one line, the picked one filled; a click picks."""

    DEFAULT_CSS = "CategoryChips { height: auto; margin-top: 1; }"

    def __init__(self, categories: list[str], **kw: Any) -> None:
        super().__init__(**kw)
        self.categories = categories
        self.value = ALL

    def on_resize(self) -> None:
        self.call_after_refresh(self.draw)  # inside the resize itself a new height is ignored

    def pick(self, category: str) -> None:
        self.value = category
        self.draw()

    def draw(self) -> None:
        """Chips in as many lines as the width needs; a chip is never split."""
        out = Text()
        used = 0
        for c in self.categories:
            on = c == self.value
            chip = f" {category_label(c)} "
            if used and used + 1 + len(chip) > self.size.width:
                out.append("\n")
                used = 0
            elif used:
                out.append(" ")
                used += 1
            style = Style(
                color=TOKENS["pane-main" if on else "speaker-you"],
                bgcolor=TOKENS["focus-bar" if on else "button"],
                bold=on,
                meta={"category": c},
            )
            out.append(chip, style)
            used += len(chip)
        self.update(out)

    def on_click(self, event: events.Click) -> None:
        c = event.style.meta.get("category")
        if c is not None:
            self.screen.set_category(c)  # type: ignore[attr-defined]


class BotTemplatesScreen(ModalScreen[dict[str, Any] | str | None]):
    DEFAULT_CSS = """
    BotTemplatesScreen { align: center middle; }
    BotTemplatesScreen > Vertical { width: 116; max-width: 95%; height: 36; max-height: 95%;
        background: $pane-panel; padding: 1 2; }
    BotTemplatesScreen #bt-head { height: 1; margin-bottom: 1; }
    BotTemplatesScreen #bt-title { width: 1fr; text-style: bold; }
    BotTemplatesScreen Input { border: none; background: $pane-bar; height: 1; padding: 0 1; }
    BotTemplatesScreen Input:focus { border: none; background: $pane-row-focus; }
    BotTemplatesScreen #bt-body { height: 1fr; margin-top: 1; }
    BotTemplatesScreen #bt-list { width: 46; height: 1fr; border: none; padding: 0;
        background: $pane-panel; scrollbar-size: 0 0; }
    BotTemplatesScreen #bt-list > .option-list--option-highlighted {
        background: $pane-row-focus; color: $foreground; text-style: bold; }
    BotTemplatesScreen #bt-detail { width: 1fr; height: 1fr; margin-left: 2; padding: 1 2;
        background: $pane-bar; scrollbar-size: 0 0; }
    BotTemplatesScreen #bt-text { height: auto; margin-bottom: 1; }
    BotTemplatesScreen #bt-keys { height: 1; margin-top: 1; color: $text-muted; }
    BotTemplatesScreen.-narrow #bt-body { layout: vertical; }
    BotTemplatesScreen.-narrow #bt-list { width: 1fr; }
    BotTemplatesScreen.-narrow #bt-detail { margin: 1 0 0 0; height: 11; padding: 0 2; }
    BotTemplatesScreen.-narrow.-short #bt-detail { height: 6; }
    """
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("tab", "category(1)", show=False, priority=True),
        Binding("shift+tab", "category(-1)", show=False, priority=True),
        Binding("ctrl+b", "blank", show=False, priority=True),
    ]

    def __init__(self, templates: list[dict[str, Any]]) -> None:
        super().__init__()
        self.templates = templates
        seen = list(dict.fromkeys(tp["category"] for tp in templates))
        order = [c for c in CATEGORIES if c in seen] + [c for c in seen if c not in CATEGORIES]
        self.categories = [ALL, *order]

    def compose(self) -> ComposeResult:
        with Vertical():
            with Horizontal(id="bt-head"):
                yield Static(t("new_bot.templates.title"), id="bt-title")
                yield FormButton(f"+ {t('new_bot.blank.title')}", "^B", id="bt-blank")
                yield FormButton("x", id="bt-close")
            yield Input(placeholder=t("new_bot.templates.search"), id="bt-search")
            yield CategoryChips(self.categories, id="bt-cats")
            with Horizontal(id="bt-body"):
                yield OptionList(id="bt-list")
                with VerticalScroll(id="bt-detail"):
                    yield Static("", id="bt-text")
                    yield FormButton(
                        t("new_bot.templates.use"),
                        "Enter",
                        main=True,
                        id="bt-use",
                        classes="-first",
                    )
            yield Static(t("new_bot.templates.keys"), id="bt-keys")

    def on_mount(self) -> None:
        self.query_one("#bt-list").can_focus = False  # arrows move it from the search field
        self._fill()
        self.query_one("#bt-search", Input).focus()

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < SIDE_BY_SIDE, "-narrow")
        self.set_class(event.size.height < 34, "-short")

    # ------------------------------------------------------------------ list

    @property
    def category(self) -> str:
        return self.query_one(CategoryChips).value

    def shown(self) -> list[dict[str, Any]]:
        q = self.query_one("#bt-search", Input).value.strip().lower()
        return [
            tp
            for c in self.categories
            for tp in self.templates
            if tp["category"] == c
            and self.category in (ALL, c)
            and q in f"{tp['name']} {tp.get('description') or ''} {category_label(c)}".lower()
        ]

    def picked(self) -> dict[str, Any] | None:
        lst = self.query_one("#bt-list", OptionList)
        if lst.highlighted is None:
            return None
        tid = lst.get_option_at_index(lst.highlighted).id
        return next((tp for tp in self.templates if tp["id"] == tid), None)

    def _fill(self) -> None:
        keep = self.picked()
        lst = self.query_one("#bt-list", OptionList)
        lst.clear_options()
        options: list[Option] = []
        first = None
        group = None
        for tp in self.shown():
            if tp["category"] != group:
                if group is not None:
                    options.append(Option("", disabled=True))
                group = tp["category"]
                head = Text(" " + category_label(group).upper(), f"bold {TOKENS['section-label']}")
                options.append(Option(head, disabled=True))
            if first is None or (keep is not None and tp["id"] == keep["id"]):
                first = len(options)
            line = Text(" ")
            line.append("(^_^)", f"bold {bot_hue(tp['name'])}")
            line.append(f" {glyphs.plain(tp['name'])}")
            options.append(Option(line, id=tp["id"]))
        if not options:
            options.append(Option(Text(" " + t("new_bot.templates.empty"), "dim"), disabled=True))
        lst.add_options(options)
        lst.highlighted = first
        self._detail()

    def _detail(self) -> None:
        tp = self.picked()
        self.query_one("#bt-use").display = tp is not None
        body = Text()
        if tp is not None:
            body.append(glyphs.plain(tp["name"]) + "\n", "bold")
            body.append(glyphs.plain(tp.get("description") or "") + "\n\n")
            body.append(t("new_bot.comes_with").upper() + "\n", f"bold {TOKENS['section-label']}")
            rows = [(t(f"new_bot.{k}"), tp.get(k)) for k in ("watches", "does", "reports")]
            uses = [KIND_LABEL.get(c, c.capitalize()) for c in tp.get("connectors") or []]
            rows.append((t("new_bot.uses"), ", ".join(uses)))
            rows.append((t("new_bot.runs"), schedule_word(tp)))
            for label, value in rows:
                if value:
                    body.append(f"{label}: ", TOKENS["section-label"])
                    body.append(glyphs.plain(str(value)) + "\n")
            body.rstrip()
        self.query_one("#bt-text", Static).update(body)

    def set_category(self, c: str) -> None:
        self.query_one(CategoryChips).pick(c)
        self._fill()

    # ------------------------------------------------------------------ events and actions

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._fill()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._detail()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()  # a click picks; Use (or Enter) takes it
        self._detail()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._use()

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "bt-use":
            self._use()
        elif event.button.id == "bt-blank":
            self.action_blank()
        else:
            self.dismiss(None)

    def _use(self) -> None:
        tp = self.picked()
        if tp is not None:
            self.dismiss(tp)

    def action_move(self, delta: int) -> None:
        lst = self.query_one("#bt-list", OptionList)
        (lst.action_cursor_down if delta > 0 else lst.action_cursor_up)()

    def action_category(self, delta: int) -> None:
        i = self.categories.index(self.category)
        self.set_category(self.categories[(i + delta) % len(self.categories)])

    def action_blank(self) -> None:
        self.dismiss(BLANK)

    def action_back(self) -> None:
        """A typed search clears first; the next Esc goes back (orca)."""
        field = self.query_one("#bt-search", Input)
        if field.value:
            field.value = ""
        else:
            self.dismiss(None)

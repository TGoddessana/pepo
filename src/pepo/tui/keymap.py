"""Every key pepo binds, in one table (docs/08 section 6).

Each action has an id, an English title, its default keys and what it does. The app's Textual
bindings, the Help screen, the status-bar hints, the palette's key column, `pepo doctor`'s clash
check and the page Settings > Shortcuts all read this table, so they cannot disagree.

Keys are written the way people write them in keybindings.json ("ctrl+k", "?", "ctrl+] k") and
kept in Textual's names inside the program ("ctrl+k", "question_mark",
"ctrl+right_square_bracket k"). `parse_key()` turns the first into the second; `show_key()` is the
short label ("^K", "^] k"). A binding is a combination ("ctrl+k") or, after the prefix key, a chord
("ctrl+] k").
"""

from __future__ import annotations

from dataclasses import dataclass

from pepo.tui.i18n import t

PREFIX = "ctrl+right_square_bracket"  # Ctrl+]: the prefix key (widgets/terminal.py PREFIX_KEY)
MODS = ("ctrl", "alt", "shift", "meta", "super")

# friendly name <-> Textual key name, for the keys that are not letters or digits
_NAMES = {
    "?": "question_mark",
    "]": "right_square_bracket",
    "[": "left_square_bracket",
    ",": "comma",
    ".": "full_stop",
    ";": "semicolon",
    ":": "colon",
    "'": "apostrophe",
    '"': "quotation_mark",
    "-": "minus",
    "=": "equals_sign",
    "`": "grave_accent",
    "/": "slash",
    "\\": "backslash",
    "+": "plus",
    "^": "circumflex_accent",
    "_": "underscore",
    "!": "exclamation_mark",
    "@": "at",
    "#": "number_sign",
    "$": "dollar_sign",
    "%": "percent_sign",
    "&": "ampersand",
    "*": "asterisk",
    "(": "left_parenthesis",
    ")": "right_parenthesis",
    "<": "less_than_sign",
    ">": "greater_than_sign",
    "|": "vertical_line",
    "~": "tilde",
    "{": "left_curly_bracket",
    "}": "right_curly_bracket",
    "esc": "escape",
    "return": "enter",
    "del": "delete",
    "pgup": "pageup",
    "pgdn": "pagedown",
}
_SHOWN = {v: k for k, v in _NAMES.items() if k not in ("esc", "return", "del", "pgup", "pgdn")}
_MOD_ALIASES = {
    "control": "ctrl",
    "ctl": "ctrl",
    "option": "alt",
    "opt": "alt",
    "cmd": "super",
    "command": "super",
    "win": "super",
}


def parse_combo(text: str) -> str | None:
    """ "Ctrl+K" -> "ctrl+k", "ctrl+]" -> "ctrl+right_square_bracket"; None when it is no key."""
    raw = text.strip()
    if not raw:
        return None
    if raw == "+":
        return "plus"
    if raw.endswith("++"):  # "ctrl++"
        mods, key = (raw[:-2].split("+") if raw[:-2] else []), "plus"
    else:
        *mods, key = raw.split("+")
    mods = [_MOD_ALIASES.get(m.strip().lower(), m.strip().lower()) for m in mods]
    key = key.strip()
    if not key or any(m not in MODS for m in mods) or len(set(mods)) != len(mods):
        return None
    name = _NAMES.get(key) or _NAMES.get(key.lower()) or key
    if not all(c.isalnum() or c == "_" for c in name):
        return None
    if len(name) == 1 and name.isalpha():
        upper = name.isupper()
        name = name.lower()
        others = [m for m in mods if m != "shift"]
        if (upper or "shift" in mods) and not others:  # a shifted letter is the capital
            return name.upper()
        if upper and not others:
            return name.upper()
    elif len(name) > 1:
        name = name.lower()
    return "+".join([*[m for m in MODS if m in mods], name])


def parse_key(text: str) -> str | None:
    """A binding: one combination, or the prefix key and one more ("ctrl+] k")."""
    parts = text.split()
    if len(parts) == 1:
        return parse_combo(parts[0])
    if len(parts) == 2:
        first, second = parse_combo(parts[0]), parse_combo(parts[1])
        if first == PREFIX and second and second != PREFIX:
            return f"{first} {second}"
    return None


def canonical(event_key: str) -> str:
    """The name a Textual key event carries, put in this module's order."""
    *mods, key = event_key.split("+") if not event_key.endswith("++") else (event_key[:-2], "plus")
    mods = [m for m in mods if m]
    return "+".join([*[m for m in MODS if m in mods], key])


def _show_one(key: str) -> str:
    *mods, name = key.split("+") if not key.endswith("++") else (key[:-2], "plus")
    mods = [m for m in mods if m]
    shown = _SHOWN.get(name, name)
    if mods == ["ctrl"] and len(shown) == 1:
        return "^" + shown.upper()
    word = shown if len(shown) == 1 else shown[:1].upper() + shown[1:]
    return "+".join([*[m.capitalize() for m in mods], word])


def show_key(key: str) -> str:
    """ "ctrl+k" -> "^K", "ctrl+right_square_bracket k" -> "^] k"."""
    return " ".join(_show_one(p) for p in key.split())


def write_key(key: str) -> str:
    """What keybindings.json holds: "ctrl+k", "ctrl+] k", "?"."""
    out = []
    for part in key.split():
        *mods, name = part.split("+") if not part.endswith("++") else (part[:-2], "plus")
        mods = [m for m in mods if m]
        out.append("+".join([*mods, _SHOWN.get(name, name)]))
    return " ".join(out)


# ------------------------------------------------------------------------------ the table


@dataclass(frozen=True)
class Action:
    id: str
    title: str  # English: Shortcuts page and palette
    keys: tuple[str, ...] = ()  # defaults, in this module's names
    run: str = ""  # "app:<action name>" (Textual action), "prefix:<name>", "palette:<item key>"
    scope: str = "app"  # "app": a key anywhere in pepo; "prefix": after Ctrl+]
    help: str = ""  # i18n key of the Help screen's words
    hint: str = ""  # i18n key of the status bar's word
    fixed: bool = False  # shown, and checked for clashes, but cannot be changed
    label: str = ""  # shown instead of the key (Ctrl+] 1-9)

    @property
    def editable(self) -> bool:
        return not self.fixed


def _p(key: str) -> str:
    return f"{PREFIX} {key}"


WORKSPACE_TOOLS = ("source-control", "review", "checks", "ports", "explorer", "board", "cleanup")

ACTIONS: tuple[Action, ...] = (
    # keys anywhere (tui/app.py BINDINGS)
    Action("palette.open", "Search everything", ("ctrl+k",), "app:palette", help="help.key.palette", hint="keys.search"),
    Action("workspace.new", "New workspace", ("ctrl+n",), "app:new_workspace", help="help.key.new_workspace", hint="keys.new_workspace"),
    Action("sidebar.toggle", "Show / hide sidebar", ("ctrl+b",), "app:toggle_sidebar", help="help.key.sidebar", hint="keys.sidebar"),
    Action("panel.toggle", "Show / hide right panel", ("ctrl+l",), "app:toggle_panel", help="help.key.panel", hint="keys.panel"),
    Action("help.open", "Keyboard help", ("question_mark",), "app:help", help="keys.help", hint="keys.help"),
    Action("app.quit", "Quit pepo", ("ctrl+q",), "app:quit", help="help.key.quit", hint="keys.quit"),
    Action("settings.open", "Open settings", (), "palette:act:settings"),
    Action("project.add", "Add project", (), "app:add_project"),
    # palette actions with no key until the person gives one (docs/08 section 6)
    *(Action(f"workspace.{name}", t("p4."+name), (), f"palette:workspace:{name}") for name in WORKSPACE_TOOLS),
    Action("onboarding.open", "Onboarding", (), "palette:act:onboarding"),
    Action("getting_started.open", "Getting started", (), "palette:act:getting-started"),
    Action("bot.new", "New bot", (), "palette:act:new-bot"),
    Action("bots_home.open", "Bots home", (), "palette:act:bots-home"),
    Action("group.new", "New group room", (), "palette:group:new"),
    Action("automation.new", "New automation", (), "palette:automations:new"),
    Action("focus.next", "Move focus", ("tab",), fixed=True, help="help.key.focus"),
    Action("focus.previous", "Move focus back", ("shift+tab",), fixed=True),
    Action("item.open", "Open workspace or agent", ("enter",), fixed=True, help="help.key.open", hint="keys.open"),
    # after the prefix key (widgets/terminal.py, app.py _prefix_key)
    Action("prefix.key", "Prefix key", (PREFIX,), scope="prefix", fixed=True, help="keys.prefix", hint="keys.prefix"),
    Action("prefix.attach", "Full-screen attach", (_p("a"),), "prefix:attach", "prefix", "help.key.attach", "keys.attach"),
    Action("prefix.tab_next", "Next tab", (_p("n"),), "prefix:tab_next", "prefix", "help.key.tabs", "keys.tabs"),
    Action("prefix.tab_previous", "Previous tab", (_p("p"),), "prefix:tab_previous", "prefix"),
    Action("prefix.tab_select", "Go to tab 1-9", tuple(_p(str(n)) for n in range(1, 10)), scope="prefix", help="help.key.tab_n", fixed=True, label="^] 1-9"),
    Action("prefix.palette", "Search everything (Ctrl+])", (_p("k"),), "app:palette", "prefix", "help.key.palette", "keys.search"),
    Action("prefix.workspace_new", "New workspace (Ctrl+])", (_p("w"),), "app:new_workspace", "prefix", "help.key.new_workspace"),
    Action("prefix.focus_sidebar", "Focus the sidebar", (_p("s"),), "prefix:focus_sidebar", "prefix", "help.key.focus"),
    Action("prefix.sidebar", "Show / hide sidebar (Ctrl+])", (_p("b"),), "app:toggle_sidebar", "prefix", "help.key.sidebar_tmux"),
    Action("prefix.panel", "Show / hide right panel (Ctrl+])", (_p("l"),), "app:toggle_panel", "prefix", "help.key.panel"),
    Action("prefix.help", "Keyboard help (Ctrl+])", (_p("question_mark"),), "app:help", "prefix", "keys.help"),
    Action("prefix.keep_open", "Keep a finished worker open", (_p("o"),), "prefix:keep_open", "prefix", "orch.close.help"),
    Action("prefix.send", "Send Ctrl+] to the program", (_p("right_square_bracket"),), "prefix:send", "prefix", "help.key.send_prefix"),
    Action("prefix.quit", "Quit pepo (Ctrl+])", (_p("q"),), "app:quit", "prefix", "help.key.quit", "keys.quit"),
)  # fmt: skip

BY_ID = {a.id: a for a in ACTIONS}


def default_keys(action_id: str) -> list[str]:
    return list(BY_ID[action_id].keys)


# ------------------------------------------------------------------------------ what a terminal can send


def unsendable_reason(key: str) -> str | None:
    """Why a terminal cannot send this binding, or None when it can.

    pepo reads the bytes the terminal sends (xterm's control-key rules: ctlseqs, "Controls" and
    "PC-Style Function Keys"); only the kitty keyboard protocol or modifyOtherKeys can tell more
    keys apart, and neither can be counted on (tmux, macOS Terminal). docs/08 section 2 names
    Ctrl+, and most Ctrl+Shift+letter as the ones to refuse."""
    last = key.split()[-1]
    *mods, name = last.split("+") if not last.endswith("++") else (last[:-2], "plus")
    mods = [m for m in mods if m]
    if "super" in mods or "meta" in mods:
        return "a terminal does not send Cmd, Win or Meta keys"
    if "ctrl" in mods:
        if "shift" in mods:
            return "a terminal sends Ctrl+Shift+key as plain Ctrl+key"
        if name in ("enter", "tab", "escape", "backspace"):
            return f"a terminal sends Ctrl+{name.capitalize()} as plain {name.capitalize()}"
        if len(name) == 1 and name.isdigit():
            return "a terminal sends Ctrl+digit as a different control code, or nothing"
        if len(name) == 1 and name.isalpha():
            if name in "ijmh" or name == "[":
                twin = {"i": "Tab", "j": "Enter", "m": "Enter", "h": "Backspace"}[name]
                return f"a terminal sends Ctrl+{name.upper()} as {twin}"
            return None
        if name in (
            "right_square_bracket",
            "backslash",
            "circumflex_accent",
            "underscore",
            "slash",
            "space",
            "at",
        ):
            return None  # Ctrl+] \ ^ _ / @ and Space have control codes of their own
        if name == "left_square_bracket":
            return "a terminal sends Ctrl+[ as Escape"
        if name in (
            "up",
            "down",
            "left",
            "right",
            "home",
            "end",
            "pageup",
            "pagedown",
            "delete",
            "insert",
        ) or (name.startswith("f") and name[1:].isdigit()):
            return None  # CSI 1;5 sequences
        return "a terminal has no code for this Ctrl key and sends the plain key"
    if "shift" in mods and name in ("enter", "escape", "backspace", "space"):
        return f"a terminal sends Shift+{name.capitalize()} as plain {name.capitalize()}"
    return None

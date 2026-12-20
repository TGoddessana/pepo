"""PEPO_HOME/keybindings.json and the keys that result (docs/08 section 6).

The file is orca's: {"version": 1, "keybindings": {id: key | [keys] | null}, "platforms":
{"darwin": {}, "linux": {}}} (tmp/orca/src/main/keybindings/keybinding-file-parser.ts:26-44,
99-170): an action that is missing keeps its default keys, null (or false) turns it off, a list
gives several keys; "platforms.<this platform>" is laid over "keybindings". An unknown action id
is ignored with a note, a key that cannot be read or that a terminal cannot send is ignored with a
note (that action keeps its default), and a file that is not JSON gives the defaults and one
reason for the Shortcuts page.

Writing keeps what the person wrote: other keys, unknown fields and the other platforms stay.
The file is written by the TUI process (the page's Record / Reset / Disable buttons)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .keymap import (
    ACTIONS,
    BY_ID,
    PREFIX,
    default_keys,
    parse_key,
    show_key,
    unsendable_reason,
    write_key,
)

FILE_VERSION = 1
FILE_NAME = "keybindings.json"
DEFAULT = object()  # "no override": the default keys


def keybindings_path(home: Path) -> Path:
    return home / FILE_NAME


def platform_key() -> str:
    return "darwin" if sys.platform == "darwin" else "linux"


@dataclass
class Problem:
    severity: str  # "error" | "warning"
    action: str | None
    text: str  # the reason
    kind: str = "ignored"  # "ignored" | "unknown" | "section"

    def __str__(self) -> str:
        """orca's words (shared/keybindings/keybinding-diagnostic-copy.ts:18-26)."""
        if self.kind == "unknown":
            return f'Unknown keybinding action "{self.action}" was ignored.'
        if self.kind == "ignored":
            return f'Shortcut for "{self.action}" was ignored: {self.text}'
        return self.text


@dataclass
class Loaded:
    """What a read of the file gave."""

    path: Path
    exists: bool = False
    broken: str | None = None  # why the whole file was left unused
    overrides: dict[str, list[str]] = field(default_factory=dict)  # id -> keys ([] = off)
    problems: list[Problem] = field(default_factory=list)
    mtime: float = 0.0


def _value(action_id: str, raw: Any, section: str, problems: list[Problem]) -> list[str] | None:
    """The keys of one entry, or None when it is ignored."""
    if raw is None or raw is False:
        return []
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        problems.append(Problem("error", action_id, "Use a string, string array, null, or false."))
        return None
    keys: list[str] = []
    for text in items:
        key, reason = check_key(action_id, text)
        if key is None:
            problems.append(Problem("error", action_id, f"'{text}': {reason}"))
            return None
        if key not in keys:
            keys.append(key)
    return keys


def check_key(action_id: str, text: str) -> tuple[str | None, str | None]:
    """A typed or recorded key for an action: (key, None), or (None, why it is refused)."""
    action = BY_ID[action_id]
    key = parse_key(text)
    if key is None:
        return None, "not a key"
    if (reason := unsendable_reason(key)) is not None:
        return None, reason
    if key.startswith(PREFIX + " ") != (action.scope == "prefix"):
        return (
            None,
            "must be a key after Ctrl+]"
            if action.scope == "prefix"
            else "must not start with Ctrl+]",
        )
    if key == PREFIX:
        return None, "Ctrl+] is the prefix key"
    return key, None


def _section(
    raw: Any, name: str, problems: list[Problem], skip: tuple[str, ...] = ()
) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(Problem("error", None, f"{name} must be an object.", "section"))
        return {}
    out: dict[str, list[str]] = {}
    for action_id, value in raw.items():
        if action_id in skip:
            continue
        action = BY_ID.get(action_id)
        if action is None:
            problems.append(Problem("warning", action_id, "no such action", "unknown"))
            continue
        if action.fixed:
            problems.append(Problem("warning", action_id, "this key cannot be changed"))
            continue
        keys = _value(action_id, value, name, problems)
        if keys is not None:
            out[action_id] = keys
    return out


def load(path: Path, platform: str | None = None) -> Loaded:
    res = Loaded(path)
    try:
        res.mtime = path.stat().st_mtime
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return res
    except OSError as e:
        res.exists, res.broken = True, f"could not read it: {e.strerror or e}"
        return res
    res.exists = True
    try:
        doc = json.loads(text)
    except ValueError as e:
        res.broken = f"not valid JSON: {e}"
        return res
    if not isinstance(doc, dict):
        res.broken = "the file must hold one JSON object"
        return res
    res.overrides = _section(doc.get("keybindings"), "keybindings", res.problems)
    plats = doc.get("platforms")
    if plats is not None and not isinstance(plats, dict):
        res.problems.append(Problem("error", None, "platforms must be an object.", "section"))
    elif isinstance(plats, dict):
        res.overrides.update(
            _section(plats.get(platform or platform_key()), "platforms", res.problems)
        )
    return res


# ------------------------------------------------------------------------------ the keys in force


def tmux_prefixes() -> list[str]:
    """The tmux prefix keys ("ctrl+b"), only when pepo runs inside tmux ($TMUX): `tmux show -gv
    prefix` (and prefix2). Anything unreadable gives none."""
    if not os.environ.get("TMUX"):
        return []
    out: list[str] = []
    for option in ("prefix", "prefix2"):
        try:
            r = subprocess.run(
                ["tmux", "show", "-gv", option], capture_output=True, text=True, timeout=2
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        key = from_tmux(r.stdout.strip()) if r.returncode == 0 else None
        if key:
            out.append(key)
    return out


def from_tmux(name: str) -> str | None:
    """tmux's "C-b", "M-x", "C-Space" as a key of this module; None for "None" or the unreadable."""
    if not name or name == "None":
        return None
    mods: list[str] = []
    rest = name
    while len(rest) > 2 and rest[1] == "-" and rest[0] in "CMS":
        mods.append({"C": "ctrl", "M": "alt", "S": "shift"}[rest[0]])
        rest = rest[2:]
    return parse_key("+".join([*mods, rest.lower() if len(rest) > 1 else rest]))


def to_tmux(key: str) -> str | None:
    """ "ctrl+k" -> "C-k" for a direct combination; None for what tmux has no word for."""
    if " " in key:
        return None
    *mods, name = key.split("+")
    out = ""
    for m in mods:
        if m not in ("ctrl", "alt", "shift"):
            return None
        out += {"ctrl": "C-", "alt": "M-", "shift": "S-"}[m]
    pretty = {"right_square_bracket": "]", "enter": "Enter", "tab": "Tab", "space": "Space"}
    return out + pretty.get(name, name)


@dataclass
class Keymap:
    """The keys of every action now: defaults with the file laid over them."""

    loaded: Loaded
    keys: dict[str, list[str]]  # action id -> keys in force

    @classmethod
    def read(cls, path: Path, platform: str | None = None) -> Keymap:
        loaded = load(path, platform)
        keys = {a.id: list(a.keys) for a in ACTIONS}
        keys.update(loaded.overrides)
        return cls(loaded, keys)

    @classmethod
    def defaults(cls) -> Keymap:
        return cls(Loaded(Path("")), {a.id: list(a.keys) for a in ACTIONS})

    # ---- lookups
    def of(self, action_id: str) -> list[str]:
        return self.keys.get(action_id, default_keys(action_id))

    def label(self, action_id: str) -> str:
        """The first key as a short label ("^K"); "" when the action is off."""
        action = BY_ID[action_id]
        if action.label:
            return action.label
        keys = self.of(action_id)
        return show_key(keys[0]) if keys else ""

    def modified(self, action_id: str) -> bool:
        return self.of(action_id) != default_keys(action_id)

    def owners(self) -> dict[str, list[str]]:
        """key -> the actions that have it."""
        out: dict[str, list[str]] = {}
        for a in ACTIONS:
            for k in self.of(a.id):
                out.setdefault(k, []).append(a.id)
        return out

    def action_for(self, key: str, scope: str) -> str | None:
        """The action a pressed key runs in this scope (the first when two share the key)."""
        for a in ACTIONS:
            if a.scope == scope and a.run and key in self.of(a.id):
                return a.id
        return None

    def conflicts(self) -> dict[str, list[str]]:
        """Keys that two or more actions have: key -> action ids. pepo's own tables are the only
        place two actions can share a key (tab/shift+tab included)."""
        return {k: ids for k, ids in self.owners().items() if len(ids) > 1}

    def conflicting(self, action_id: str) -> list[str]:
        bad = self.conflicts()
        return [k for k in self.of(action_id) if k in bad]

    def tmux_clashes(self, prefixes: list[str]) -> dict[str, list[str]]:
        """Direct keys that are also a tmux prefix key: the tmux prefix eats them in a pane."""
        return {k: ids for k, ids in self.owners().items() if k in prefixes and " " not in k}


# ------------------------------------------------------------------------------ writing


class FileBroken(ValueError):
    """The file is not something this page can change without losing what the person wrote."""


def _document(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "version": FILE_VERSION,
            "keybindings": {},
            "platforms": {"darwin": {}, "linux": {}},
        }
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as e:
        raise FileBroken(f"{path} is not valid JSON ({e}); fix it with Edit file") from None
    if not isinstance(doc, dict):
        raise FileBroken(f"{path} must hold one JSON object; fix it with Edit file")
    return doc


def write_binding(
    path: Path, action_id: str, keys: list[str] | object, platform: str | None = None
) -> None:
    """Set one action: keys (a list; [] is off) or DEFAULT (the entry goes away). Everything else
    in the file stays, also what this module does not know. An entry for this platform in
    "platforms" is changed there when it has one, so the page never writes a key that a
    platform override then hides."""
    action = BY_ID[action_id]
    if action.fixed:
        raise ValueError(f"{action.title}: this key cannot be changed")
    if keys is not DEFAULT:
        for k in keys:  # type: ignore[union-attr]
            if (why := check_key(action_id, write_key(k))[1]) is not None:
                raise ValueError(f"{show_key(k)}: {why}")
    doc = _document(path)
    plat = platform or platform_key()
    sections: list[dict[str, Any]] = []
    base = doc.setdefault("keybindings", {})
    if not isinstance(base, dict):
        raise FileBroken(f"{path}: 'keybindings' must be an object; fix it with Edit file")
    sections.append(base)
    plats = doc.get("platforms")
    if isinstance(plats, dict) and isinstance(plats.get(plat), dict):
        sections.append(plats[plat])
    for sec in sections:
        if keys is DEFAULT:
            sec.pop(action_id, None)
        elif sec is base or action_id in sec:
            sec[action_id] = _json_keys(keys)  # type: ignore[arg-type]
    doc.setdefault("version", FILE_VERSION)
    _atomic_write(path, doc)


def _json_keys(keys: list[str]) -> Any:
    shown = [write_key(k) for k in keys]
    if not shown:
        return None
    return shown[0] if len(shown) == 1 else shown


def _atomic_write(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    target = os.path.realpath(path)
    tmp = f"{target}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, target)


class Watcher:
    """Tells when the file changed (modification time, size): polled by the app, once a second."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.stamp = self._stamp()

    def _stamp(self) -> tuple[float, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime, st.st_size)

    def changed(self) -> bool:
        now = self._stamp()
        if now != self.stamp:
            self.stamp = now
            return True
        return False


Reader = Callable[[], Keymap]

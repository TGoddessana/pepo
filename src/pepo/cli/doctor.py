"""`pepo doctor`: check what pepo needs on this computer (git, an agent CLI, the optional tools:
cli/_requirements.py) and the terminal and tmux settings. Read only.

Inside tmux it reads options with `show -sv`, `show -gv`, `display -p` and `list-keys -T root` on
the server named by $TMUX, prints each with its value, what pepo needs and why, then the `set`
lines to add to your own tmux.conf. It never changes tmux. Outside tmux it checks TERM and
COLORTERM. It also says whether the daemon answers.

Exit code: 0, also with warnings; 1 only when something is broken (no git, tmux unreadable from
inside a tmux pane, or a dumb terminal).

The needed values come from measurements on tmux 3.7c (lane K report, tests/tmuxkeys, and the
hands-on check in a real Ghostty window on 2026-12-11):
- extended-keys off: the pane never gets extended keys, Shift+Enter arrives as Enter.
- while an attached client lacks the extkeys feature (Ghostty's terminfo has none), tmux leaves the
  pane in VT10x even with extended-keys on and the pane's modifyOtherKeys request: Shift+Enter
  cannot reach pepo. The newline key pepo documents is Ctrl+J (a plain LF byte that tmux passes
  untouched), as Claude Code and Codex do.
- terminal-features without extkeys: tmux does not ask the outer terminal for extended keys
  (it sends `CSI > 4 ; 2 m` only with that feature), so the outer terminal sends Shift+Enter as CR.
- set-clipboard external (the default): OSC 52 from programs in the pane is dropped; `on` passes it.
- escape-time: a lone Esc reaches the pane after escape-time + about 50 ms.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import asdict, dataclass
from typing import Any

OK, INFO, WARN, ERROR = "ok", "info", "warn", "error"


def pepo_keys(km: Any = None) -> tuple[dict[str, str], dict[str, str]]:
    """The keys pepo uses that a root-table tmux binding (bind -n) would take before pepo sees them,
    and, for each, the Ctrl+] key that does the same: both from the table of tui/keymap.py with the
    keys in force (PEPO_HOME/keybindings.json), so a key the person moved is the one checked."""
    from pepo.tui.keybindings import Keymap, keybindings_path, to_tmux
    from pepo.tui.keymap import ACTIONS, show_key

    if km is None:
        from pepo.contracts.paths import PepoPaths

        km = Keymap.read(keybindings_path(PepoPaths.from_env().home))
    keys = {"C-]": "pepo prefix (Ctrl+])", "S-Enter": "newline in Claude Code"}
    alt: dict[str, str] = {}
    for a in ACTIONS:
        if a.scope != "app" or not a.run or a.fixed:
            continue
        prefixed = next((p for p in ACTIONS if p.scope == "prefix" and p.run == a.run), None)
        for key in km.of(a.id):
            tk = to_tmux(key)
            if tk is None or not tk.startswith(("C-", "M-")):
                continue
            keys[tk] = a.title.lower()
            if prefixed is not None and km.of(prefixed.id):
                alt[tk] = " -> Ctrl+] " + show_key(km.of(prefixed.id)[0].split(" ", 1)[1])
    return keys, alt


def _default_names() -> tuple[dict[str, str], dict[str, str]]:
    from pepo.tui.keybindings import Keymap

    return pepo_keys(Keymap.defaults())


# the defaults, for callers that only want the names (tests)
PEPO_KEYS, ALT_KEYS = _default_names()


@dataclass
class Check:
    name: str
    status: str
    value: str
    need: str
    why: str
    fix: str = ""  # a tmux.conf line, or a hint


class TmuxReader:
    """Runs read-only tmux commands against one server (the one $TMUX names)."""

    def __init__(self, socket: str) -> None:
        self.argv = ["tmux", "-S", socket]

    def run(self, *args: str) -> str | None:
        try:
            r = subprocess.run(
                [*self.argv, *args], capture_output=True, text=True, timeout=3, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout.rstrip("\n") if r.returncode == 0 else None

    def server(self, opt: str) -> str | None:
        return self.run("show", "-sv", opt)

    def glob(self, opt: str) -> str | None:
        return self.run("show", "-gv", opt)

    def fmt(self, f: str) -> str | None:
        return self.run("display", "-p", f)


def tmux_socket(environ: dict[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    raw = env.get("TMUX")
    return raw.split(",", 1)[0] if raw else None


def check_tmux(tm: TmuxReader, keymap: Any = None) -> tuple[list[Check], dict[str, str]]:
    info: dict[str, str] = {}
    pepo_key_names, alt_key_names = pepo_keys(keymap)
    version = tm.fmt("#{version}")
    if version is None:
        return [
            Check("tmux", ERROR, "unreadable", "readable", "could not run tmux on this server")
        ], info
    info["version"] = version
    term = tm.fmt("#{client_termname}") or ""
    feats_raw = tm.fmt("#{client_termfeatures}") or ""
    info["client_termname"] = term or "(no client)"
    info["client_termfeatures"] = feats_raw or "(no client)"
    feats = set(feats_raw.split(",")) if feats_raw else set()
    pattern = term or "xterm*"
    out: list[Check] = []

    ek = tm.server("extended-keys") or "?"
    out.append(
        Check(
            "extended-keys",
            OK if ek in ("on", "always") else INFO,
            ek,
            "on or always (optional)",
            "pepo asks the pane for extended keys (modifyOtherKeys 1); with off tmux drops the "
            "request and Shift+Enter arrives as Enter; newline in Claude or Codex: Ctrl+J",
            "" if ek in ("on", "always") else "set -s extended-keys on",
        )
    )
    ekf = tm.server("extended-keys-format")
    if ekf is not None:
        out.append(
            Check(
                "extended-keys-format",
                OK if ekf == "csi-u" else INFO,
                ekf,
                "csi-u (xterm also works in pepo)",
                "pepo reads both formats; other programs run straight in tmux (Claude Code) "
                "expect csi-u",
                "" if ekf == "csi-u" else "set -s extended-keys-format csi-u",
            )
        )
    if not feats:
        out.append(
            Check(
                "terminal-features",
                INFO,
                "(no client attached)",
                "extkeys, RGB, clipboard",
                "run pepo doctor from an attached client to see what tmux knows about your terminal",
            )
        )
    else:
        why = {
            "extkeys": "without it tmux neither asks the terminal for extended keys nor passes "
            "them to the pane (checked with Ghostty), so Shift+Enter is Enter; newline in "
            "Claude or Codex: Ctrl+J",
            "RGB": "without it tmux turns 24-bit colours into the 256-colour palette",
            "clipboard": "only for programs run straight in tmux: pepo copies with the system "
            "clipboard tool itself",
        }
        for f in ("extkeys", "RGB", "clipboard"):
            out.append(
                Check(
                    f"terminal-features {f}",
                    OK if f in feats else INFO,
                    "yes" if f in feats else "no",
                    "yes (optional)",
                    why[f],
                    "" if f in feats else f"set -as terminal-features ',{pattern}:{f}'",
                )
            )
    et_raw = tm.server("escape-time") or "?"
    try:
        et = int(et_raw)
    except ValueError:
        et = -1
    out.append(
        Check(
            "escape-time",
            OK if 0 <= et <= 20 else INFO,
            et_raw,
            "20 or less (optional; 10 is tmux's default since 3.5)",
            "tmux holds a lone Esc this many ms before passing it on, so Esc in pepo and in "
            "Claude Code lags by that much",
            "" if 0 <= et <= 20 else "set -s escape-time 10",
        )
    )
    fe = tm.glob("focus-events") or tm.server("focus-events") or "?"
    out.append(
        Check(
            "focus-events",
            OK if fe == "on" else INFO,
            fe,
            "on",
            "lets pepo and the agents inside it know when the terminal window gains or loses "
            "focus (optional)",
            "" if fe == "on" else "set -g focus-events on",
        )
    )
    sc = tm.server("set-clipboard") or "?"
    out.append(
        Check(
            "set-clipboard",
            OK if sc == "on" else INFO,
            sc,
            "on (optional)",
            "pepo and the agents in its tabs copy through the system clipboard tool (pbcopy, "
            "wl-copy, xclip) without it; it matters for programs run straight in tmux and over ssh",
            "" if sc == "on" else "set -s set-clipboard on",
        )
    )
    dt = tm.server("default-terminal") or "?"
    good_dt = "256color" in dt
    out.append(
        Check(
            "default-terminal",
            OK if good_dt else WARN,
            dt,
            "tmux-256color",
            "TERM inside the pane; without 256color, programs fall back to 8 colours",
            "" if good_dt else "set -s default-terminal tmux-256color",
        )
    )
    prefixes = [p for p in (tm.glob("prefix"), tm.glob("prefix2")) if p and p != "None"]
    info["prefix"] = " ".join(prefixes)
    if "C-]" in prefixes:
        out.append(
            Check(
                "prefix",
                WARN,
                " ".join(prefixes),
                "not C-]",
                "C-] is also pepo's prefix; tmux takes it first",
                "pick another tmux prefix, or press C-] twice to reach pepo",
            )
        )
    else:
        out.append(
            Check(
                "prefix",
                INFO if "C-b" in prefixes else OK,
                " ".join(prefixes) or "none",
                "anything but C-]",
                "with prefix C-b tmux takes Ctrl+B: toggle the sidebar with Ctrl+] b instead"
                if "C-b" in prefixes
                else "no clash with pepo keys",
            )
        )
    root = tm.run("list-keys", "-T", "root") or ""
    taken = []
    for line in root.splitlines():
        parts = line.split()
        # "bind-key [-r] -T root KEY command..."
        if "-T" in parts:
            i = parts.index("-T")
            if i + 2 < len(parts) and parts[i + 2] in pepo_key_names:
                taken.append(parts[i + 2])
    out.append(
        Check(
            "root key bindings",
            INFO if taken else OK,
            ", ".join(taken) or "none of pepo's keys",
            "none of pepo's keys",
            "your bind -n keys reach tmux first, which is fine; in pepo use the Ctrl+] key instead: "
            + ", ".join(f"{k} ({pepo_key_names[k]}{alt_key_names.get(k, '')})" for k in taken)
            if taken
            else "no clash",
        )
    )
    return out, info


def legacy_cleanup(tm: TmuxReader) -> list[str]:
    """tmux commands that undo what the removed tmux layout mode (contracts v1.x, `pepo tui
    layout-up`) left on this server: a window-resized hook running `pepo tui reflow` (now an
    error), pane border tab lines, a status-right badge, the prefix P key table and stash
    sessions. Read here, printed for the user to run; doctor itself changes nothing.
    What to undo follows the old TmuxLayout.down (git show contracts-v1.6:src/pepo/tui/tmux.py)."""
    cmds: list[str] = []

    def q(v: str) -> str:
        return "'" + v.replace("'", "'\\''") + "'"

    for line in (
        tm.run("list-windows", "-a", "-F", "#{window_id}\t#{@pepo_window}") or ""
    ).splitlines():
        wid, _, flag = line.partition("\t")
        hooks = tm.run("show-hooks", "-w", "-t", wid) or ""
        if flag != "1" and "pepo" not in hooks:
            continue
        if "pepo" in hooks:
            cmds.append(f"tmux set-hook -w -u -t {wid} window-resized")
        for opt in ("pane-border-status", "pane-border-format", "@pepo_window", "@pepo_tabline"):
            cmds.append(f"tmux set -w -u -t {wid} {opt}")
    for line in (
        tm.run("list-sessions", "-F", "#{session_id}\t#{session_name}") or ""
    ).splitlines():
        raw_sid, _, name = line.partition("\t")
        sid = q(raw_sid)  # session ids look like $3: quote them for the shell
        opts = {}
        for o in (tm.run("show-options", "-t", raw_sid) or "").splitlines():
            key, _, val = o.partition(" ")
            if key.startswith("@pepo_"):
                opts[key] = val.strip().strip("'\"")
        if "@pepo_stash_of" in opts:
            cmds.append(f"tmux kill-session -t {sid}  # {name}: pepo's hidden tab stash")
            continue
        if "@pepo_orig_status_right" in opts:
            orig = tm.run("show-options", "-qv", "-t", raw_sid, "@pepo_orig_status_right") or ""
            if opts.get("@pepo_orig_status_right_local") == "1":
                cmds.append(f"tmux set -t {sid} status-right {q(orig)}")
            else:
                cmds.append(f"tmux set -u -t {sid} status-right")
            length = opts.get("@pepo_orig_status_right_length", "")
            cmds.append(
                f"tmux set -t {sid} status-right-length {length}"
                if length
                else f"tmux set -u -t {sid} status-right-length"
            )
        for key in opts:
            if key != "@pepo_orig_prefix_P":
                cmds.append(f"tmux set -u -t {sid} {key}")
    # `list-keys -T <table>` prints nothing on tmux 3.7c even when the table has keys: read all
    keys = [ln.split() for ln in (tm.run("list-keys") or "").splitlines()]

    def table_key(parts: list[str]) -> tuple[str, str] | None:
        i = parts.index("-T") if "-T" in parts else -1
        return (parts[i + 1], parts[i + 2]) if 0 <= i and i + 2 < len(parts) else None

    if any((tk := table_key(p)) is not None and tk[0] == "pepo" for p in keys):
        cmds.append("tmux unbind -a -T pepo")
    prefix_p = next(
        (p for p in keys if table_key(p) == ("prefix", "P") and "@pepo_window" in " ".join(p)),
        None,
    )
    if prefix_p is not None:
        orig = None
        for line in (tm.run("list-sessions", "-F", "#{session_id}") or "").splitlines():
            orig = tm.run("show-options", "-qv", "-t", line, "@pepo_orig_prefix_P") or orig
        cmds.append(f"tmux bind -T prefix P {orig}" if orig else "tmux unbind -T prefix P")
    for line in (
        tm.run("list-panes", "-a", "-F", "#{pane_id}\t#{@pepo_role}\t#{pane_current_command}") or ""
    ).splitlines():
        pid, _, rest = line.partition("\t")
        role, _, cmd = rest.partition("\t")
        if role in ("center", "panel"):
            cmds.append(f"tmux kill-pane -t {pid}  # old pepo {role} pane ({cmd}); check it first")
        elif role:
            cmds.append(f"tmux set -p -u -t {pid} @pepo_role")
    return cmds


def check_outside(environ: dict[str, str] | None = None) -> list[Check]:
    env = os.environ if environ is None else environ
    term = env.get("TERM", "")
    ct = env.get("COLORTERM", "")
    out = [
        Check(
            "TERM",
            ERROR if term in ("", "dumb") else OK,
            term or "(unset)",
            "a real terminal type (xterm-256color, xterm-ghostty, ...)",
            "Textual needs cursor movement and colours",
        ),
        Check(
            "COLORTERM",
            OK if ct in ("truecolor", "24bit") else WARN,
            ct or "(unset)",
            "truecolor",
            "without it pepo draws with the 256-colour palette",
            ""
            if ct in ("truecolor", "24bit")
            else "export COLORTERM=truecolor (if your terminal supports 24-bit colour)",
        ),
    ]
    return out


def check_daemon() -> Check:
    from pepo.cli.status import needs_count

    n = needs_count()
    return Check(
        "daemon",
        OK if n is not None else WARN,
        "running" if n is not None else "not reachable",
        "running",
        "pepo starts it when you open the TUI; `pepo daemon start` starts it now",
    )


def collect(environ: dict[str, str] | None = None) -> dict:
    env = dict(os.environ if environ is None else environ)
    sock = tmux_socket(env)
    report: dict = {"inside_tmux": bool(sock), "checks": [], "tmux": {}}
    checks: list[Check] = []
    if sock:
        report["tmux"]["socket"] = sock
        tchecks, info = check_tmux(TmuxReader(sock))
        report["tmux"].update(info)
        checks += tchecks
        report["legacy_cleanup"] = legacy_cleanup(TmuxReader(sock))
        if report["legacy_cleanup"]:
            checks.append(
                Check(
                    "old tmux layout",
                    WARN,
                    "leftovers found",
                    "none",
                    "an earlier pepo split windows into panes and set hooks, options and keys; "
                    "the hook now fails with `pepo tui reflow ... returned 2`. Commands below",
                )
            )
        term = env.get("TERM", "")
        checks.append(
            Check(
                "TERM (in the pane)",
                OK if term.startswith(("tmux", "screen")) else WARN,
                term or "(unset)",
                "tmux-256color",
                "tmux sets it from default-terminal",
            )
        )
    else:
        checks += check_outside(env)
    checks.append(check_daemon())
    report["checks"] = [asdict(c) for c in checks]
    report["broken"] = any(c.status == ERROR for c in checks)
    return report


def collect_requirements() -> dict:
    """git, the agent CLIs and the optional tools (cli/_requirements.py), as report keys."""
    from pepo.cli import _requirements as req

    checks = req.collect()
    return {
        "system": req.system_line(),
        "requirements": [asdict(c) for c in checks],
        "broken": any(c.status == ERROR for c in checks),
    }


def check_glyphs(environ=None, paths=None, open_terminal=None) -> dict:
    """Which glyph set pepo will draw (tui/termwidth.py). Read only: auto asks the terminal for a
    cursor position on the alternate screen and puts everything back."""
    from pepo.tui import termwidth

    setting = termwidth.read_setting(paths, environ)
    d = termwidth.probe(
        setting,
        open_terminal or termwidth.open_tty,
        termwidth.setting_source(paths, environ),
    )
    return {
        "mode": d.mode,
        "reason": d.reason,
        "setting": setting,
        "line": termwidth.describe(d),
        "hint": termwidth.HINT,
    }


def undo_old_layout(sock: str, cmds: list[str], yes: bool, ask=input) -> int:
    """Run the undo commands that only unset what the old pepo set (hooks, options, its key
    table, the saved prefix P). Commands that close panes or sessions are printed, never run:
    those may hold something of the user's. Asks first unless `yes`. Returns how many ran."""
    import shlex

    safe = [c for c in cmds if not c.startswith(("tmux kill-pane", "tmux kill-session"))]
    closing = [c for c in cmds if c not in safe]
    if not safe:
        print("nothing to undo")
    else:
        print("pepo will run these on your tmux server (they only remove what pepo set):")
        for c in safe:
            print(f"  {c}")
        if not yes and ask("run them? [y/N] ").strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 0
    ran = 0
    for c in safe:
        argv = shlex.split(c.split("  #", 1)[0])
        r = subprocess.run(
            ["tmux", "-S", sock, *argv[1:]], capture_output=True, text=True, check=False
        )
        if r.returncode == 0:
            ran += 1
        else:
            print(f"  failed: {c}: {r.stderr.strip()}")
    if safe:
        print(f"done: {ran} of {len(safe)}")
    if closing:
        print("\nThese close old pepo panes or sessions; check each, then run it yourself:")
        for c in closing:
            print(f"  {c}")
    return ran


def _doctor(args: argparse.Namespace) -> int:
    if args.undo_old_layout:
        sock = tmux_socket()
        if not sock:
            print("pepo doctor --undo-old-layout: run it inside the tmux you used pepo in")
            return 1
        undo_old_layout(sock, legacy_cleanup(TmuxReader(sock)), args.yes)
        return 0
    report = collect()
    needs = collect_requirements()
    report["system"] = needs["system"]
    report["requirements"] = needs["requirements"]
    report["broken"] = report["broken"] or needs["broken"]
    report["glyphs"] = check_glyphs()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 1 if report["broken"] else 0
    print(report["system"])
    print("\nRequirements")
    w = max(len(c["name"]) for c in report["requirements"])
    for c in report["requirements"]:
        print(f"  {c['status']:<5} {c['name']:<{w}}  {c['value']}")
        if c["status"] != OK:
            print(f"        {'':<{w}}  need: {c['need']}")
            print(f"        {'':<{w}}  why: {c['why']}")
            for line in c["fix"].splitlines():
                print(f"        {'':<{w}}  fix: {line}")
    print("\nTerminal")
    t = report["tmux"]
    if report["inside_tmux"]:
        print(
            f"tmux {t.get('version', '?')}  socket {t.get('socket')}  "
            f"client {t.get('client_termname', '?')}"
        )
        print(f"  features: {t.get('client_termfeatures', '?')}")
    else:
        print("not inside tmux")
    print(report["glyphs"]["line"])
    w = max(len(c["name"]) for c in report["checks"])
    for c in report["checks"]:
        print(f"  {c['status']:<5} {c['name']:<{w}}  now: {c['value']}  need: {c['need']}")
        if c["status"] != OK:
            print(f"        {'':<{w}}  why: {c['why']}")
    fixes = [c["fix"] for c in report["checks"] if c["fix"] and c["fix"].startswith(("set", "un"))]
    hints = [
        c["fix"] for c in report["checks"] if c["fix"] and not c["fix"].startswith(("set", "un"))
    ]
    if fixes:
        print("\nOptional: pepo works without these. If you want what they add, put them in your")
        print("tmux.conf and run `tmux source-file ~/.tmux.conf` (pepo never changes tmux itself):")
        for f in fixes:
            print(f"  {f}")
    for h in hints:
        print(f"\nhint: {h}")
    g = report["glyphs"]
    if report["inside_tmux"] or g["mode"] == "ascii" or g["reason"] == "no answer":
        print(f"\nhint: {g['hint']}")
    if report.get("legacy_cleanup"):
        print(
            "\nLeftovers of the old pepo tmux layout (not settings: they live in the running tmux"
        )
        print("server only). `pepo doctor --undo-old-layout` removes them after asking, or run:")
        for c in report["legacy_cleanup"]:
            print(f"  {c}")
    return 1 if report["broken"] else 0


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser(
        "doctor",
        help="check what pepo needs: git, an agent CLI, terminal and tmux settings (read only)",
    )
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--undo-old-layout",
        action="store_true",
        help="remove what the old tmux layout mode left in this tmux server (asks first)",
    )
    p.add_argument("--yes", action="store_true", help="with --undo-old-layout: do not ask")
    p.set_defaults(func=_doctor)

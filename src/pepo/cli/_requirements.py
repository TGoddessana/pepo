"""What pepo needs on this computer, for `pepo doctor`: git, an agent CLI, and the optional tools
(GitHub CLI, tmux, a clipboard tool and a notifier on Linux). Read only.

orca checks the same things before it opens (tmp/orca/src/main/preflight/agent-detection.ts:54-56
PreflightStatus: git installed, gh installed and authenticated, the agents found) and shows them in
onboarding. pepo shows them in onboarding too (tui/onboarding); this is the same list for a shell,
with the command that fixes each line.

Every lookup uses the PATH of the shell that runs `pepo doctor`. The daemon keeps the PATH it was
started with, so when it runs, its own view of the agents is compared (`daemon_agents`).
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from typing import Any

from pepo.cli.doctor import ERROR, INFO, OK, WARN, Check

# `git rev-parse --path-format=absolute` (pepo.git.repo) came with git 2.31, the newest thing
# pepo's git calls need
GIT_MIN = (2, 31)
PYTHON_MIN = (3, 12)

# How to install each agent CLI. Agents the catalog gains later show their command name instead.
AGENT_INSTALL = {
    "claude": "curl -fsSL https://claude.ai/install.sh | bash  (or: npm install -g @anthropic-ai/claude-code)",
    "codex": "npm install -g @openai/codex  (or: brew install --cask codex)",
}

Which = Callable[[str], str | None]
Run = Callable[[list[str]], str | None]


def _run(argv: list[str]) -> str | None:
    """First line of the command's output, None when it cannot run or fails."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (r.stdout or r.stderr).strip().splitlines()
    return lines[0].strip()[:80] if r.returncode == 0 and lines else None


def _version_tuple(text: str | None) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(g) for g in m.groups() if g is not None) if m else None


def install_hint(tool: str, plat: str | None = None) -> str:
    """The command that installs `tool` (git, gh, tmux, clipboard, notify) on this platform."""
    plat = plat or sys.platform
    mac = plat == "darwin"
    brew = shutil.which("brew") is not None
    table = {
        "git": (
            "brew install git" if brew else "xcode-select --install",
            "sudo apt install git  (Fedora: sudo dnf install git, Arch: sudo pacman -S git)",
        ),
        "gh": (
            "brew install gh  (or https://cli.github.com), then: gh auth login",
            "https://github.com/cli/cli/blob/trunk/docs/install_linux.md, then: gh auth login",
        ),
        "tmux": ("brew install tmux", "sudo apt install tmux  (Fedora: sudo dnf install tmux)"),
        "clipboard": (
            "",
            "sudo apt install wl-clipboard  (X11: sudo apt install xclip)",
        ),
        "notify": ("", "sudo apt install libnotify-bin  (Fedora: sudo dnf install libnotify)"),
    }
    return table[tool][0 if mac else 1]


def check_python() -> Check:
    v = sys.version_info
    ok = (v.major, v.minor) >= PYTHON_MIN
    return Check(
        "python",
        OK if ok else ERROR,
        f"{platform.python_version()} ({sys.executable})",
        f"{PYTHON_MIN[0]}.{PYTHON_MIN[1]} or newer",
        "pepo runs on the Python it was installed with",
        "" if ok else "reinstall pepo with a newer Python: uv tool install --python 3.13 pepo",
    )


def check_git(which: Which = shutil.which, run: Run = _run, plat: str | None = None) -> Check:
    need = f"{GIT_MIN[0]}.{GIT_MIN[1]} or newer (required)"
    why = "every project is a git repository and every workspace a git worktree"
    path = which("git")
    if path and (plat or sys.platform) == "darwin" and path.startswith("/usr/bin/"):
        # macOS ships /usr/bin/git as a stub: without the developer tools, running it opens the
        # install dialog. `xcode-select -p` answers the same question and opens nothing.
        if run(["/usr/bin/xcode-select", "-p"]) is None:
            path = None
    line = run([path, "--version"]) if path else None
    if not path or line is None:
        return Check("git", ERROR, "not found", need, why, install_hint("git", plat))
    ver = _version_tuple(line)
    if ver is not None and ver[:2] < GIT_MIN:
        return Check("git", WARN, f"{line} ({path})", need, why, install_hint("git", plat))
    return Check("git", OK, f"{line} ({path})", need, why)


def agent_commands(
    settings_overrides: Mapping[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """(id, name, command) of every catalog agent but the test doubles, in the catalog's order."""
    from pepo.agents.catalog import listed

    over = settings_overrides or {}
    return [(s.id, s.name, over.get(s.id) or s.command) for s in listed()]


# how many agent names the "need" text spells out before it points at `pepo agent catalog`
NAMED_AGENTS = 4


def _overrides() -> Mapping[str, str]:
    try:
        from pepo.contracts.paths import PepoPaths
        from pepo.settings import read_settings

        return read_settings(PepoPaths.from_env()).agent_cmd_overrides
    except Exception:
        return {}


def check_agents(
    which: Which = shutil.which,
    run: Run = _run,
    daemon_agents: list[dict[str, Any]] | None = None,
    agents: list[tuple[str, str, str]] | None = None,
) -> list[Check]:
    """One line for the agent CLIs found here, and one more when the running daemon sees fewer."""
    agents = agent_commands(_overrides()) if agents is None else agents
    found: dict[str, str] = {}
    from pepo.agents.detect import NO_VERSION_PROBE

    for aid, _name, command in agents:
        path = which(command.split()[0]) if command.strip() else None
        if path:
            # some agents go to the network before they print a version (agents/detect.py)
            version = "" if aid in NO_VERSION_PROBE else run([path, "--version"]) or ""
            found[aid] = f"{command} {version}".strip()
    names = {aid: name for aid, name, _ in agents}
    shown = list(names.values())
    need = "at least one (" + ", ".join(shown[:NAMED_AGENTS])
    if len(shown) > NAMED_AGENTS:
        need += f", or another of the {len(shown)} in `pepo agent catalog`"
    need += ")"
    why = "pepo starts these in terminals and chats; without one only blank terminals open"
    out: list[Check] = []
    if found:
        out.append(Check("agent CLI", OK, "; ".join(found.values()), need, why))
    else:
        hints = [f"{names[a]}: {AGENT_INSTALL[a]}" for a in names if a in AGENT_INSTALL]
        out.append(Check("agent CLI", WARN, "none on your PATH", need, why, "\n".join(hints)))
    if daemon_agents is not None:
        seen = {a.get("id") for a in daemon_agents if a.get("path")}
        hidden = [names[a] for a in found if a not in seen]
        if hidden:
            out.append(
                Check(
                    "agent CLI (daemon)",
                    WARN,
                    "the daemon does not find " + ", ".join(hidden),
                    "the same agents as this shell",
                    "the daemon keeps the PATH of the shell that started it, and the login shell "
                    "does not have that folder either",
                    "pepo daemon stop && pepo daemon start  (from this shell; terminals keep running)",
                )
            )
    return out


def check_gh(which: Which = shutil.which, run: Run = _run, plat: str | None = None) -> Check:
    need = "installed and signed in (optional)"
    why = "pull requests, issues, checks and the GitHub connector go through the GitHub CLI"
    binary = os.environ.get("PEPO_GH_BIN") or "gh"
    path = which(binary)
    line = run([path, "--version"]) if path else None
    if not path or line is None:
        return Check("gh", INFO, "not found", need, why, install_hint("gh", plat))
    return Check("gh", OK, f"{line} ({path})", need, why)


def check_tmux(which: Which = shutil.which, run: Run = _run, plat: str | None = None) -> Check:
    need = "optional"
    why = (
        "pepo runs the same inside a tmux pane and outside; tmux only keeps the app on screen "
        "when the terminal window closes"
    )
    path = which("tmux")
    line = run([path, "-V"]) if path else None
    if not path or line is None:
        return Check("tmux", INFO, "not found", need, why, install_hint("tmux", plat))
    return Check("tmux", OK, f"{line} ({path})", need, why)


def check_linux_desktop(
    which: Which = shutil.which, environ: Mapping[str, str] | None = None
) -> list[Check]:
    """Linux only: the clipboard tool (tui/clipboard.py) and the notifier (notify/__init__.py)."""
    env = os.environ if environ is None else environ
    out: list[Check] = []
    over_ssh = bool(env.get("SSH_CONNECTION") or env.get("SSH_TTY"))
    display = bool(env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"))
    tool = next((t for t in ("wl-copy", "xclip", "xsel") if which(t)), None)
    why = "copying from pepo fills the system clipboard with this tool; without it pepo sends OSC 52, which the terminal must allow"
    if over_ssh or not display:
        out.append(
            Check(
                "clipboard",
                OK,
                "OSC 52 (no desktop session here)",
                "wl-copy, xclip or xsel on a desktop",
                why,
            )
        )
    else:
        out.append(
            Check(
                "clipboard",
                OK if tool else INFO,
                tool or "not found",
                "wl-copy, xclip or xsel (optional)",
                why,
                "" if tool else install_hint("clipboard", "linux"),
            )
        )
    has_notify = which("notify-send") is not None
    out.append(
        Check(
            "notifications",
            OK if has_notify else INFO,
            "notify-send" if has_notify else "not found",
            "notify-send (optional)",
            "desktop notifications when an agent finishes or needs you",
            "" if has_notify else install_hint("notify", "linux"),
        )
    )
    return out


def daemon_agents() -> list[dict[str, Any]] | None:
    """What the running daemon finds (agent.detect); None when no daemon answers."""
    from pepo.client import DaemonNotRunning, SyncClient
    from pepo.contracts.rpc import RpcError

    try:
        with SyncClient(client="cli", timeout=15.0) as c:
            return list(c.call("agent.detect", {}).get("agents", []))
    except (DaemonNotRunning, RpcError, OSError):
        return None


def check_daemon_version(hello: Mapping[str, Any] | None, own: str | None = None) -> Check | None:
    """After an upgrade the daemon that still runs is the previous pepo (tui/version_skew.py).
    None when no daemon answers or the versions agree."""
    from pepo.tui.version_skew import skew

    found = skew(dict(hello) if hello else None, own)
    if found is None:
        return None
    return Check(
        "daemon version",
        WARN,
        f"the daemon runs pepo {found[0]}, this is pepo {found[1]}",
        "the same version",
        "an upgrade replaces the files, not the daemon that is running",
        "pepo daemon stop && pepo daemon start  (terminals keep running)",
    )


def daemon_hello() -> dict[str, Any] | None:
    from pepo.daemon.launcher import probe

    return probe()


def collect(plat: str | None = None, *, ask_daemon: bool = True) -> list[Check]:
    plat = plat or sys.platform
    checks = [check_python(), check_git(plat=plat)]
    checks += check_agents(daemon_agents=daemon_agents() if ask_daemon else None)
    checks += [check_gh(plat=plat), check_tmux(plat=plat)]
    if plat.startswith("linux"):
        checks += check_linux_desktop()
    old = check_daemon_version(daemon_hello()) if ask_daemon else None
    if old is not None:
        checks.append(old)
    return checks


def system_line() -> str:
    """One line for bug reports: pepo, Python, OS and CPU."""
    import pepo

    return (
        f"pepo {pepo.__version__}  Python {platform.python_version()}  "
        f"{platform.system()} {platform.release()} {platform.machine()}"
    )

"""The 4 docs/05 screens on a real daemon, the one pepo app running in a pane of a throwaway tmux
server: shared by tests/e2e/capture_screens.py (by hand, saves shots) and
tests/e2e/test_screens.py (pytest).

    seed(world)          projects, worktrees, fake agents, a bot with items and an open ask,
                         a group room with a hand-off, through the pepo CLI
    TmuxRig(world)       `tmux -L pepo-test-e2e-<n> -f /dev/null`, 200x50, one pane running
                         `pepo`; TMUX/TMUX_PANE never inherited; killed by close()

Keys go in with `tmux send-keys`, so they take the same path as a user's keys in a tmux pane. The
app is driven with its own keys: `Ctrl+] k` (palette, works whatever has focus), `Ctrl+] s`
(sidebar focus); a mouse click is sent as raw SGR mouse bytes (`send-keys -H`).
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .harness import PepoE2E, wait_for

SHOTS = Path(__file__).parent / "shots"
FENCE = "```"


# ------------------------------------------------------------------ seed


def seed(w: PepoE2E) -> dict[str, Any]:
    """A busy but deterministic world. The daemon must run with FAKE_AGENT_SCENARIO=basic."""
    repo = w.make_repo("acme-web")
    prj = w.cli_json("project", "add", str(repo), "--name", "acme-web")
    wts = {
        n: w.cli_json(
            "worktree", "create", "--project", prj["id"], "--name", n, "--comment", c, "--json"
        )
        for n, c in (("fix-rounding", "checkout totals off by a cent"), ("flaky-cart", ""))
    }
    a1 = w.cli_json(
        "agent", "launch", "--worktree", wts["fix-rounding"]["id"], "--agent", "fake", "--json",
        "fix the checkout rounding bug, test first",
    )  # fmt: skip
    a2 = w.cli_json(
        "agent", "launch", "--worktree", wts["flaky-cart"]["id"], "--agent", "fake", "--json",
        "find why the cart test is flaky",
    )  # fmt: skip
    wait_for(
        lambda: len([e for e in w.call("needs_you.list")["entries"] if e["kind"] == "agent"]) == 2,
        what="both agents at their permission prompt",
    )
    w.cli("terminal", "send", a1["terminal_id"], "y", "--enter")  # a1 finishes, a2 keeps asking
    wait_for(
        lambda: (
            next(x for x in w.call("agent.list", {})["agents"] if x["id"] == a1["id"])["state"]
            == "done"
        ),
        what="agent 1 done",
    )

    for name, purpose in (
        ("scout", "Fix checkout bugs in acme/web."),
        ("nova", "Review pull requests."),
    ):
        w.cli(
            "bot", "create", name, "--agent", "fake", "--permission-mode", "bypassPermissions",
            "--purpose", purpose,
        )  # fmt: skip
    opened = w.cli_json("bot", "chat", "open", "--bot", "scout")
    bc, chat = opened["bot_chat"]["id"], opened["chat"]["id"]
    w.cli(
        "bot", "chat", "send", bc, "--text",
        "\n".join(
            [
                "!think The owner wants the rounding fixed; ask which branch first.",
                "!bash pepo bot item add --title 'Fix checkout total rounding'"
                " --done-means 'cart tests pass on 0.005 totals'",
                "!bash pepo bot item add --title 'Hotfix branch' --status planned",
                "!bash pepo bot item set 2 --status needs-you"
                " --comment 'release/2.3 shipped Tuesday. main already has the new pricing code.'"
                " --ask 'Which branch should the hotfix target?'"
                " --option 'release/2.3 | only the affected production line'"
                " --option 'main | needs the pricing code reverted first'"
                " --option 'both | two PRs, cherry-pick' --recommended 1",
                "!bash pepo bot reply --text 'I will reproduce it, then hand the fix to a worker.'",
                "!say Tracking #1. I asked you about the hotfix branch in #2.",
            ]
        ),
    )  # fmt: skip
    wait_for(
        lambda: any(
            e["kind"] == "turn_finished"
            for e in w.call("chat.history", {"chat_id": chat})["events"]
        ),
        what="scout's first turn",
    )
    g = w.cli_json("bot", "group", "create", "--name", "release-room", "--bot", "scout,nova",
                   "--json")  # fmt: skip
    post = "\n".join(
        [
            "@scout is the rounding fix ready for review?",
            FENCE,
            "!say PR 881 is up. @nova can you review it?",
            FENCE,
        ]
    )
    w.cli("bot", "group", "post", "--group", "release-room", "--text", post)

    def handed_off() -> bool:
        msgs = w.call("bot.group.members", {"group_id": g["id"]})["messages"]
        return sum(m["author"] == "bot" for m in msgs) >= 2

    wait_for(handed_off, what="scout's reply and nova's hand-off turn")
    item2 = w.call("bot.item.show", {"number": 2, "bot": "scout"})["item"]
    return {
        "project": prj,
        "worktrees": wts,
        "agents": [a1, a2],
        "bot_chat": bc,
        "chat": chat,
        "group": g,
        "ask_item": item2,
    }


# ------------------------------------------------------------------ tmux


def tmux_bin() -> str | None:
    return shutil.which("tmux")


@dataclass
class TmuxRig:
    world: PepoE2E
    name: str = field(default_factory=lambda: f"pepo-test-e2e-{uuid.uuid4().hex[:8]}")
    cols: int = 200
    rows: int = 50
    started: bool = False

    @property
    def env(self) -> dict[str, str]:
        env = {k: v for k, v in self.world.env.items() if k not in ("TMUX", "TMUX_PANE")}
        tb = tmux_bin()
        assert tb, "tmux not installed"
        env["PATH"] = os.path.dirname(tb) + os.pathsep + env["PATH"]
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        return env

    def tmux(self, *args: Any, check: bool = True) -> str:
        r = subprocess.run(
            ["tmux", "-L", self.name, *map(str, args)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if check and r.returncode != 0:
            raise RuntimeError(f"tmux {args}: {r.stderr.strip()}")
        return r.stdout

    def start(self) -> None:
        self.tmux(
            "-f", "/dev/null", "new-session", "-d", "-s", "work",
            "-x", self.cols, "-y", self.rows, "sh",
        )  # fmt: skip
        self.started = True
        self.tmux("set-option", "-w", "-t", "work:", "window-size", "manual")
        self.tmux("set-option", "-s", "default-terminal", "tmux-256color")
        self.tmux("set-option", "-s", "terminal-features", "*:RGB")
        self.tmux("set-option", "-s", "escape-time", "10")
        # fixed status text: no clock or host name in the shots
        self.tmux("set-option", "-t", "work", "status-left", "[work] ")
        self.tmux("set-option", "-t", "work", "status-right", "[status-right] ")
        self.tmux("set-option", "-t", "work", "set-titles", "off")
        self.pane = self.tmux("display-message", "-p", "-t", "work:", "#{pane_id}").strip()

    def close(self) -> None:
        if not self.started:
            return
        sock = self.tmux("display-message", "-p", "-t", "work:", "#{socket_path}", check=False)
        self.tmux("kill-server", check=False)
        sock = sock.strip()
        if sock and os.path.basename(sock).startswith("pepo-test-e2e-"):
            try:
                os.unlink(sock)
            except OSError:
                pass
        self.started = False

    # ------------------------------------------------------------------ the pane

    def capture(self, escapes: bool = False) -> str:
        args = ["capture-pane", "-p", "-t", self.pane]
        if escapes:
            args.insert(1, "-e")
        return self.tmux(*args)

    def text(self) -> str:
        return self.capture()

    def keys(self, *keys: str) -> None:
        self.tmux("send-keys", "-t", self.pane, *keys)

    def type(self, text: str) -> None:
        self.tmux("send-keys", "-t", self.pane, "-l", text)

    def prefix(self, key: str) -> None:
        """pepo's Ctrl+] prefix, then `key`."""
        self.keys("C-]")
        time.sleep(0.1)
        self.keys(key)

    def click(self, x: int, y: int) -> None:
        """Left click at 0-based column x, row y, as SGR mouse bytes (what tmux forwards)."""
        for final in "Mm":
            seq = f"\x1b[<0;{x + 1};{y + 1}{final}".encode()
            self.tmux("send-keys", "-t", self.pane, "-H", *(f"{b:02x}" for b in seq))
            time.sleep(0.05)

    def find(self, needle: str) -> tuple[int, int]:
        """(column, row) of the first `needle` on the screen."""
        for y, line in enumerate(self.text().splitlines()):
            x = line.find(needle)
            if x >= 0:
                return x, y
        raise AssertionError(f"{needle!r} not on screen\n{self.text()}")

    def run_pepo(self) -> None:
        self.type(f"exec {shlex.quote(str(self.world.env['PATH'].split(os.pathsep)[0]))}/pepo")
        self.keys("Enter")
        self.wait_text("PROJECTS", timeout=20)

    def wait_text(self, needle: str, timeout: float = 10) -> str:
        try:
            return wait_for(
                lambda: t if needle in (t := self.text()) else None,
                timeout=timeout,
                what=f"{needle!r} on screen",
            )
        except AssertionError as e:
            raise AssertionError(f"{e}\n--- screen ---\n{self.text()}") from None

    def palette(self, query: str) -> None:
        """Ctrl+] k (the palette from anywhere, even with a terminal focused), type, Enter."""
        self.prefix("k")
        # the palette's own title: "Search" alone is always on screen (the sidebar's first
        # row), so on a busy machine the query was typed before the palette was open
        self.wait_text("SEARCH EVERYTHING")
        self.type(query)
        time.sleep(0.4)
        self.keys("Enter")

    def save(self, screen: str, out_dir: Path | None) -> str:
        """Write <screen>.{ansi,txt} when out_dir is given; return the plain text."""
        plain = self.capture()
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{screen}.txt").write_text(plain)
            (out_dir / f"{screen}.ansi").write_text(self.capture(escapes=True))
        return plain

    def sidebar_top(self) -> None:
        """Focus the sidebar (Ctrl+] s) and move its cursor to the first bot. Above it are
        Search, Bots home and the BOTS header."""
        self.prefix("s")
        for _ in range(20):
            self.keys("Up")
        for _ in range(3):
            self.keys("Down")
        time.sleep(0.3)


# ------------------------------------------------------------------ the 4 screens


def drive(rig: TmuxRig, out_dir: Path | None) -> dict[str, str]:
    """Open the 4 docs/05 screens one after another; return screen -> plain text."""
    shots: dict[str, str] = {}
    rig.run_pepo()
    rig.wait_text("NEEDS YOU")

    # (a) main work screen: the workspace whose agent waits for permission
    rig.palette("flaky-cart")
    rig.wait_text("Allow Bash(echo fake test run)? [y/n]")
    time.sleep(0.5)
    shots["main"] = rig.save("main", out_dir)

    # (b) bot screen: select scout in the sidebar (expands it, opens its Home Chat)
    rig.sidebar_top()
    rig.keys("Enter")
    rig.wait_text("Tracking #1. I asked you about the hotfix branch in #2.")
    rig.wait_text("Home Chat")
    time.sleep(0.5)
    shots["bot"] = rig.save("bot", out_dir)

    # (c) item pane with an open ask: Activity inbox -> the scout entry -> Enter
    rig.palette("activity")
    screen = rig.wait_text("ACTIVITY")
    lines = screen.splitlines()
    h = next(i for i, ln in enumerate(lines) if "ACTIVITY" in ln)
    left = lines[h].index("ACTIVITY") - 2
    rows = [ln[left:] for ln in lines[h + 1 :] if ln[left:].lstrip(" │┃▌").startswith("●")]
    at = next(i for i, ln in enumerate(rows) if "scout" in ln)
    for _ in range(at):
        rig.keys("Down")
    time.sleep(0.2)
    rig.keys("Enter")
    rig.wait_text("Which branch should the hotfix target?")
    time.sleep(0.5)
    shots["item"] = rig.save("item", out_dir)

    # (d) group room
    rig.palette("release-room")
    rig.wait_text("MEMBERS")
    rig.wait_text("handed off to nova")
    time.sleep(0.5)
    shots["group"] = rig.save("group", out_dir)
    return shots

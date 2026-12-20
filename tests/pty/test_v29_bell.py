"""v2.9 lane 3: "Terminal bell" (Settings > Notifications): a BEL from a terminal that is not the
open tab becomes a notification when the switch is on. orca: the "terminal-bell" source."""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest

import pepo.notify as notify
from pepo.contracts.models import LayoutGroup, LayoutTab, LayoutValue
from pepo.pty.vt import VtState
from pepo.settings import update_settings
from pepo.store.rpc import write_layout

from .conftest import PY, wait_for


def test_a_bell_reaches_the_screen_callback_but_an_osc_terminator_does_not():
    vt = VtState(80, 24, lambda b: None)
    rings = []
    vt.screen.on_bell = lambda: rings.append(1)
    vt.feed(b"hello\x07")
    assert len(rings) == 1
    vt.feed(b"\x1b]0;a title\x07")  # BEL ends the title; it is not a bell
    vt.feed(b"\x1b]2;another\x1b\\")
    assert len(rings) == 1


@pytest.fixture
async def with_notify(daemon, monkeypatch):
    await daemon.setup_modules("notify")
    monkeypatch.delenv("PEPO_NO_NOTIFY", raising=False)
    shown = []

    def command(title, body=None, platform=None, sound=...):
        shown.append((title, body, sound))
        return ["true"]

    async def run(argv, timeout=5.0):
        return 0

    monkeypatch.setattr(notify, "desktop_command", command)
    monkeypatch.setattr(notify, "run_quiet", run)
    return shown


RING = textwrap.dedent(
    """
    import sys, time
    time.sleep(0.3)
    sys.stdout.write("\\x1b]0;title\\x07 ring\\x07")
    sys.stdout.flush()
    time.sleep(0.6)
    """
)


async def ring(daemon):
    t = await daemon.invoke(
        "terminal.create",
        {"argv": [PY, "-c", RING], "cwd": str(daemon.paths.home), "cols": 80, "rows": 24},
    )
    await wait_for(lambda: daemon.service("pty").get(t.id).status == "exited", timeout=8)
    await daemon.service("notify").drain()
    return t


async def test_bell_notifies_when_the_switch_is_on(daemon, with_notify):
    update_settings(daemon.paths, {"notifications": {"terminal_bell": True, "sound": "Pop"}})
    t = await ring(daemon)
    assert len(with_notify) == 1  # one bell; the OSC terminator was not one
    assert with_notify[0][0] == "pepo" and with_notify[0][2] == "Pop"
    assert t.id  # the terminal had one


async def test_bell_is_quiet_when_the_switch_is_off(daemon, with_notify):
    await ring(daemon)  # terminal_bell is off by default (orca)
    assert with_notify == []


async def test_a_bell_in_the_open_tab_is_not_in_the_background(daemon, with_notify):
    update_settings(daemon.paths, {"notifications": {"terminal_bell": True}})
    # the terminal's id is not known before it is created: open the tab that will be it
    t = await daemon.invoke(
        "terminal.create",
        {"argv": [PY, "-c", RING], "cwd": str(daemon.paths.home), "cols": 80, "rows": 24},
    )
    write_layout(
        daemon.store,
        "main",
        LayoutValue(
            visible={"focused": True},  # Fix A3: the TUI is focused, connected, and shows the tab
            active_group="wt1",
            groups=[
                LayoutGroup(
                    id="wt1",
                    active="tab1",
                    tabs=[LayoutTab(id="tab1", kind="terminal", target=t.id)],
                )
            ],
        ),
        None,
    )
    daemon.connections = {"c1": SimpleNamespace(client="tui")}
    await wait_for(lambda: daemon.service("pty").get(t.id).status == "exited", timeout=8)
    await daemon.service("notify").drain()
    assert with_notify == []

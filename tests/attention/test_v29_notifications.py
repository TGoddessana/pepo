"""v2.9 lane 3, docs/08 section 11 scene 12: Settings > Notifications decide what the daemon shows.
Master switch, "Agent task complete", "Agent needs input", "Suppress while focused", the sound, and
PEPO_NO_NOTIFY over everything. Nothing here shows a real notification: run_quiet is replaced."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

import pepo.notify as notify
from pepo.contracts.models import LayoutGroup, LayoutTab, LayoutValue
from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.notify import policy
from pepo.settings import update_settings
from pepo.store.rpc import write_layout


@pytest.fixture
async def fake(tmp_path, monkeypatch):
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("notify", "attention")
    monkeypatch.delenv("PEPO_NO_NOTIFY", raising=False)
    shown: list[dict] = []

    def command(title, body=None, platform=None, sound=...):
        shown.append({"title": title, "body": body, "sound": sound})
        return ["true", title]

    async def run(argv, timeout=5.0):
        return 0

    monkeypatch.setattr(notify, "desktop_command", command)
    monkeypatch.setattr(notify, "run_quiet", run)
    d.shown = shown  # type: ignore[attr-defined]
    return d


def set_notifications(d, **kw):
    update_settings(d.paths, {"notifications": kw})


async def fire(d, kind, subject="agent:a1", title="t"):
    d.service("attention").record(kind=kind, subject=subject, title=title)
    await d.service("notify").drain()


async def test_defaults_notify_done_and_needs_you_and_failed(fake):
    for kind in ("done", "needs_you", "failed"):
        await fire(fake, kind)
    assert [s["sound"] for s in fake.shown] == ["system"] * 3  # the default sound


async def test_scene12_notifications_off_means_none(fake):
    set_notifications(fake, enabled=False)
    for kind in ("done", "needs_you", "failed"):
        await fire(fake, kind)
    assert fake.shown == []


async def test_scene12_agent_needs_input_off_leaves_the_done_one(fake):
    set_notifications(fake, agent_needs_input=False)
    await fire(fake, "needs_you", title="permission")
    await fire(fake, "done", title="finished")
    assert [s["title"] for s in fake.shown] == ["finished"]


async def test_agent_task_complete_off_leaves_needs_input(fake):
    set_notifications(fake, agent_task_complete=False)
    await fire(fake, "done", title="finished")
    await fire(fake, "needs_you", title="permission")
    assert [s["title"] for s in fake.shown] == ["permission"]


async def test_sound_is_passed_on_and_none_means_silent(fake):
    set_notifications(fake, sound="Glass")
    await fire(fake, "done")
    set_notifications(fake, sound=None)
    await fire(fake, "done")
    assert [s["sound"] for s in fake.shown] == ["Glass", None]


async def test_pepo_no_notify_still_wins(fake, monkeypatch):
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    await fire(fake, "needs_you")
    assert fake.shown == []


async def test_a_change_applies_to_the_next_event_without_a_restart(fake):
    await fire(fake, "done", title="one")
    set_notifications(fake, enabled=False)
    await fire(fake, "done", title="two")
    set_notifications(fake, enabled=True)
    await fire(fake, "done", title="three")
    assert [s["title"] for s in fake.shown] == ["one", "three"]


def show(d, *, focused, active="wt1", connected=True):
    """The TUI says: this worktree is open, with this tab; focus as given."""
    write_layout(
        d.store,
        "main",
        LayoutValue(
            visible={"sidebar": True, "panel": True, "focused": focused},
            active_group=active,
            groups=[
                LayoutGroup(
                    id="wt1",
                    active="tab1",
                    tabs=[LayoutTab(id="tab1", kind="terminal", target="t1")],
                )
            ],
        ),
        None,
    )
    d.connections = {"c1": SimpleNamespace(client="tui")} if connected else {}


async def test_suppress_while_focused_skips_the_worktree_on_screen(fake):
    fake.register_service(
        "agents", SimpleNamespace(get=lambda sid: SimpleNamespace(worktree_id="wt1"))
    )
    show(fake, focused=True)
    await fire(fake, "done", subject="agent:a1", title="on screen")
    assert fake.shown == []
    show(fake, focused=True, active="other")  # another worktree is open
    await fire(fake, "done", subject="agent:a1", title="elsewhere")
    show(fake, focused=False)  # the window lost focus
    await fire(fake, "done", subject="agent:a1", title="blurred")
    show(fake, focused=True, connected=False)  # no TUI is connected: nobody is looking
    await fire(fake, "done", subject="agent:a1", title="closed")
    assert [s["title"] for s in fake.shown] == ["elsewhere", "blurred", "closed"]


async def test_suppress_while_focused_can_be_turned_off(fake):
    fake.register_service(
        "agents", SimpleNamespace(get=lambda sid: SimpleNamespace(worktree_id="wt1"))
    )
    set_notifications(fake, suppress_when_focused=False)
    show(fake, focused=True)
    await fire(fake, "done")
    assert len(fake.shown) == 1


async def test_unknown_focus_suppresses_nothing(fake):
    """A terminal or tmux that never reports focus: the layout alone is not enough."""
    fake.register_service(
        "agents", SimpleNamespace(get=lambda sid: SimpleNamespace(worktree_id="wt1"))
    )
    write_layout(fake.store, "main", LayoutValue(active_group="wt1"), None)
    fake.connections = {"c1": SimpleNamespace(client="tui")}
    await fire(fake, "done")
    assert len(fake.shown) == 1


def test_desktop_command_sounds():
    mac = notify.desktop_command("t", "b", platform="darwin", sound="Glass")
    assert mac[-3:] == ["t", "b", "Glass"] and "sound name (item 3 of argv)" in " ".join(mac)
    system = notify.desktop_command("t", "b", platform="darwin", sound="system")
    assert system[-1] == "default"
    silent = notify.desktop_command("t", "b", platform="darwin", sound=None)
    assert silent[-2:] == ["t", "b"] and "sound name" not in " ".join(silent)
    # a name with quotes goes in as argv, never into the script
    odd = notify.desktop_command("t", "b", platform="darwin", sound='x" & beep & "')
    assert all("beep" not in part for part in odd[:-3]) and odd[-1] == 'x" & beep & "'


@pytest.mark.skipif(not sys.platform.startswith("darwin"), reason="macOS sounds")
def test_system_sounds_lists_the_macos_folder():
    assert "Glass" in notify.system_sounds()


def test_system_sounds_of_a_missing_folder_is_empty(tmp_path):
    assert notify.system_sounds(str(tmp_path / "none")) == []
    (tmp_path / "Ping.aiff").write_text("")
    (tmp_path / "x.txt").write_text("")
    assert notify.system_sounds(str(tmp_path)) == ["Ping"]


async def test_notify_test_uses_the_chosen_sound(fake):
    set_notifications(fake, sound="Hero")
    with pytest.raises(RpcError, match="only a person"):  # an agent or the CLI cannot
        await fake.invoke("notify.test")
    await fake.invoke("notify.test", client="tui")
    assert fake.shown[-1]["sound"] == "Hero"


def test_policy_allow_bell_reads_the_switch(fake):
    set_notifications(fake, terminal_bell=False)
    assert policy.allow_bell(fake, "t1") is None


def test_fix_a_bell_follows_focus_connection_and_the_suppress_switch(fake):
    """A bell is quiet only while the TUI is focused, connected and shows the terminal."""
    set_notifications(fake, terminal_bell=True)
    show(fake, focused=True)  # t1 is the open tab
    assert policy.allow_bell(fake, "t1") is None
    show(fake, focused=False)  # the window lost focus: the person is not looking
    assert policy.allow_bell(fake, "t1") is not None
    show(fake, focused=True, connected=False)  # no TUI is connected
    assert policy.allow_bell(fake, "t1") is not None
    show(fake, focused=True, active="other")  # another worktree is open
    assert policy.allow_bell(fake, "t1") is not None
    set_notifications(fake, terminal_bell=True, suppress_when_focused=False)
    show(fake, focused=True)  # on screen, but "Suppress while focused" is off
    assert policy.allow_bell(fake, "t1") is not None

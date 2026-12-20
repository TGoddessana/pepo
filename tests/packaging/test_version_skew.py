"""After an upgrade the running daemon is the previous pepo: the app says so once, and so does
`pepo doctor`."""

from __future__ import annotations

import asyncio

from pepo.cli import _requirements as req
from pepo.cli.doctor import WARN
from pepo.tui import version_skew
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import FakeAttachFactory


def test_skew_only_between_two_real_versions_that_differ():
    assert version_skew.skew({"daemon_version": "0.1.0"}, "0.2.0") == ("0.1.0", "0.2.0")
    assert version_skew.skew({"daemon_version": "0.2.0"}, "0.2.0") is None
    assert version_skew.skew({"daemon_version": "fake"}, "0.2.0") is None  # tui/fake_client.py
    assert version_skew.skew({"daemon_version": "0.1.0"}, "0.0.0+source") is None  # PYTHONPATH=src
    assert version_skew.skew({}, "0.2.0") is None
    assert version_skew.skew(None, "0.2.0") is None


def test_notice_names_both_versions_and_the_restart():
    text = version_skew.notice({"daemon_version": "0.1.0"}, "0.2.0")
    assert text is not None
    assert "0.1.0" in text and "0.2.0" in text
    assert "pepo daemon stop" in text and "pepo daemon start" in text
    assert "Terminals keep running" in text
    assert version_skew.notice({"daemon_version": "0.2.0"}, "0.2.0") is None


def test_doctor_row_for_an_old_daemon():
    c = req.check_daemon_version({"daemon_version": "0.1.0", "pid": 1}, "0.2.0")
    assert c is not None and c.status == WARN
    assert "0.1.0" in c.value and "0.2.0" in c.value
    assert c.fix.startswith("pepo daemon stop && pepo daemon start")
    assert req.check_daemon_version({"daemon_version": "0.2.0"}, "0.2.0") is None
    assert req.check_daemon_version(None, "0.2.0") is None


async def _open(tmp_path, monkeypatch, daemon_version: str, own: str) -> list[str]:
    """The app against a real daemon that reports `daemon_version`, while this app is `own`."""
    import pepo
    from pepo.client import AsyncClient
    from pepo.daemon import server
    from pepo.daemon.testing import running_daemon

    monkeypatch.setattr(server, "daemon_version", lambda: daemon_version)
    monkeypatch.setattr(pepo, "__version__", own, raising=False)
    async with running_daemon(tmp_path, modules=["store"]) as (_daemon, sock):
        client = AsyncClient(socket_path=sock)
        app = PepoApp(client=client, start_daemon=False, attach=FakeAttachFactory())
        async with app.run_test(size=(160, 45)) as pilot:
            await asyncio.wait_for(app.loaded.wait(), 5)
            await pilot.pause()
            app._tell_version_skew()  # a reconnect does not repeat it
            await pilot.pause()
            shown = [str(n.message) for n in app._notifications]
            await pilot.press("ctrl+q")
            await pilot.pause()
    return shown


async def test_the_app_tells_once_when_the_daemon_is_another_version(tmp_path, monkeypatch):
    shown = await _open(tmp_path, monkeypatch, "0.1.0", "0.2.0")
    told = [m for m in shown if "still runs version 0.1.0" in m]
    assert len(told) == 1 and "this app is 0.2.0" in told[0]


async def test_the_app_says_nothing_when_versions_agree(tmp_path, monkeypatch):
    shown = await _open(tmp_path, monkeypatch, "0.2.0", "0.2.0")
    assert not [m for m in shown if "still runs version" in m]

"""New versions (pepo/updates.py, `pepo update`): what is asked, how often, and what is run."""

from __future__ import annotations

import http.server
import json
import threading

import pytest

import pepo
from pepo import updates
from pepo.cli import update as cli
from pepo.cli.main import main
from pepo.contracts.paths import PepoPaths
from pepo.tui.app import PepoApp


@pytest.fixture
def paths():
    p = PepoPaths.from_env()
    p.home.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture
def github(monkeypatch):
    """A stand-in for /releases/latest. `location` is where it redirects; None answers 404."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            server.asked.append(dict(self.headers))
            self.send_response(302 if server.location else 404)
            if server.location:
                self.send_header("Location", server.location)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.location = [], "https://github.com/TGoddessana/pepo/releases/tag/v0.2.0"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("PEPO_UPDATE_URL", f"http://127.0.0.1:{server.server_port}/latest")
    yield server
    server.shutdown()
    server.server_close()


def test_only_a_higher_release_counts():
    assert updates.newer("0.10.0", "0.9.1") and updates.newer("1.0.0", "0.9.9")
    assert not updates.newer("0.1.0", "0.1.0") and not updates.newer("0.1.0", "0.2.0")
    assert not updates.newer(None, "0.1.0") and not updates.newer("0.2.0", "0.0.0+source")


def test_the_redirect_names_the_version_and_nothing_personal_is_sent(github):
    assert updates.fetch_latest() == "0.2.0"
    assert set(github.asked[0]) <= {"Host", "User-Agent", "Accept-Encoding", "Connection"}
    assert github.asked[0]["User-Agent"] == "pepo"
    for where in (None, "https://github.com/TGoddessana/pepo/releases", "https://x/tag/evil"):
        github.location = where
        assert updates.fetch_latest() is None


def test_asked_once_a_day_and_again_an_hour_after_a_failure(github, paths):
    assert updates.cached_latest(paths, now=1000.0) == "0.2.0"
    assert updates.cached_latest(paths, now=1000.0 + 23 * 3600) == "0.2.0"
    assert len(github.asked) == 1
    github.location = None
    later = 1000.0 + 25 * 3600
    assert updates.cached_latest(paths, now=later) == "0.2.0"  # what was known stays known
    assert updates.cached_latest(paths, now=later + 1800) == "0.2.0" and len(github.asked) == 2
    updates.cached_latest(paths, now=later + 3700)
    assert len(github.asked) == 3
    (paths.home / "update-check.json").write_text("[broken")
    assert updates.cached_latest(paths, now=later) is None


def test_the_notice_can_be_switched_off(monkeypatch, paths, capsys):
    assert not updates.checks_enabled(paths)  # PEPO_NO_UPDATE_CHECK, set for every test
    monkeypatch.delenv("PEPO_NO_UPDATE_CHECK")
    assert updates.checks_enabled(paths)
    paths.settings.write_text('{"theme": "dark"}')
    assert main(["update", "--notices", "off"]) == 0 and not updates.checks_enabled(paths)
    assert json.loads(paths.settings.read_text())["theme"] == "dark"
    assert main(["update", "--notices", "on"]) == 0 and updates.checks_enabled(paths)


def test_how_pepo_was_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(updates.shutil, "which", lambda name: f"/tools/{name}")
    uv = tmp_path / "uv" / "tools" / "pepo"
    pipx = tmp_path / "pipx" / "venvs" / "pepo"
    keg = tmp_path / "brew" / "Cellar" / "pepo" / "0.1.0" / "libexec"
    for folder in (uv, pipx, keg, tmp_path / "brew" / "bin", tmp_path / "checkout"):
        folder.mkdir(parents=True)
    (uv / "uv-receipt.toml").touch()
    (pipx / "pipx_metadata.json").touch()
    (tmp_path / "brew" / "bin" / "brew").touch()

    one = updates.detect(str(uv))
    assert (one.method, one.tool) == ("uv", "/tools/uv")
    command = updates.upgrade_commands(one, "0.2.0")[0]
    assert command[:4] == ["/tools/uv", "tool", "install", "--force"]
    assert command[-1].endswith("/releases/download/v0.2.0/pepo-0.2.0-py3-none-any.whl")
    two = updates.detect(str(pipx))
    assert two.method == "pipx"
    assert updates.upgrade_commands(two, "0.2.0")[0][:3] == ["/tools/pipx", "install", "--force"]
    three = updates.detect(str(keg))
    brew = str((tmp_path / "brew" / "bin" / "brew").resolve())
    assert (three.method, three.tool) == ("homebrew", brew)
    assert "Cellar" not in three.command  # the keg's folder changes with the version
    assert updates.upgrade_commands(three, "0.2.0") == [
        [brew, "update"],
        [brew, "upgrade", "tgoddessana/pepo/pepo"],
    ]
    four = updates.detect(str(tmp_path / "checkout"))
    assert four.method == "source" and updates.upgrade_commands(four, "0.2.0") == []


@pytest.fixture
def old_install(tmp_path, monkeypatch, github):
    """pepo 0.1.0 installed with a fake uv that "installs" by writing the version file."""
    log = tmp_path / "log"
    version = tmp_path / "version"
    version.write_text("0.1.0")
    new = tmp_path / "pepo"
    new.write_text(
        f'#!/bin/sh\necho "pepo $*" >> "{log}"\n'
        f'[ "$1" = --version ] && echo "pepo $(cat "{version}") (contracts 0)"\nexit 0\n'
    )
    uv = tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\necho "uv $*" >> "{log}"\necho 0.2.0 > "{version}"\n')
    for f in (new, uv):
        f.chmod(0o755)
    monkeypatch.setattr(pepo, "__version__", "0.1.0", raising=False)
    monkeypatch.setattr(updates, "detect", lambda: updates.Install("uv", str(new), str(uv)))
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    return log, uv


def test_update_installs_and_restarts_only_when_told(old_install, capsys):
    log, _uv = old_install
    assert main(["update", "--check"]) == 0 and not log.exists()
    assert "pepo 0.2.0 is available" in capsys.readouterr().out
    assert main(["update", "--json"]) == 0 and not log.exists()
    assert json.loads(capsys.readouterr().out)["available"] is True
    assert main(["update"]) == 0  # no terminal to ask in: the daemon is left alone
    assert "Updated to pepo 0.2.0" in (out := capsys.readouterr().out)
    assert "pepo daemon stop && pepo daemon start" in out
    assert "daemon" not in log.read_text()
    assert main(["update", "--restart"]) == 0
    assert log.read_text().splitlines()[-2:] == ["pepo daemon stop", "pepo daemon start"]


def test_a_failed_upgrade_is_reported(old_install, capsys, github):
    log, uv = old_install
    uv.write_text("#!/bin/sh\nexit 3\n")
    assert main(["update", "--restart"]) == 1
    assert "exit code 3" in capsys.readouterr().err and not log.exists()
    uv.write_text("#!/bin/sh\nexit 0\n")  # says yes, changes nothing
    assert main(["update", "--restart"]) == 1
    assert "is 0.1.0, not 0.2.0" in capsys.readouterr().err
    assert "daemon" not in log.read_text()
    github.location = None
    assert main(["update"]) == 1


def test_nothing_to_do_when_up_to_date(github, monkeypatch, capsys):
    monkeypatch.setattr(pepo, "__version__", "0.2.0", raising=False)
    assert main(["update"]) == 0
    assert "up to date" in capsys.readouterr().out


async def test_the_app_tells_once(github, monkeypatch, paths):
    monkeypatch.delenv("PEPO_NO_UPDATE_CHECK")
    monkeypatch.setattr(pepo, "__version__", "0.1.0", raising=False)
    monkeypatch.setattr(updates, "detect", lambda: updates.Install("uv", "pepo", "uv"))
    app = PepoApp(start_daemon=False)
    told: list[str] = []
    monkeypatch.setattr(app, "notify", lambda text, **kw: told.append(text))
    await app._tell_new_version()
    await app._tell_new_version()
    assert len(told) == 1 and "pepo 0.2.0 is available" in told[0] and "pepo update" in told[0]
    monkeypatch.setattr(updates, "detect", lambda: updates.Install("source", "pepo"))
    app._update_told = False
    await app._tell_new_version()
    assert len(told) == 1

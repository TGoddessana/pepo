"""daemon/shell_path.py: the login shell's PATH reaches a daemon that was started before a tool
was installed. The "login shell" here is a script written by the test, never the real one."""

from __future__ import annotations

import os
import shutil
import stat
import time

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.daemon import shell_path
from pepo.git.runner import git


def fake_shell(tmp_path, path_value: str, *, noise: str = "", sleep: float = 0.0, name="fakesh"):
    """A program that takes `-ilc <command>` like a shell and runs it with PATH set."""
    script = tmp_path / name
    script.write_text(
        "#!/bin/sh\n"
        f"sleep {sleep}\n"
        f"printf '%s' '{noise}'\n"
        f'echo "$PEPO_SHELL_PATH_PROBE" > "{tmp_path}/marker"\n'
        f'PATH="{path_value}"\n'
        'exec /bin/sh -c "$2"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    shell_path.reset_for_tests()
    monkeypatch.delenv("PEPO_NO_SHELL_PATH", raising=False)
    yield
    shell_path.reset_for_tests()


def test_parse_takes_what_is_between_the_markers_and_drops_escapes():
    m = shell_path.MARK
    out = f"\x1b[1mWelcome\x1b[0m\n\x1b]0;title\x07{m}/a:/b::/a: /c {m}trailing prompt"
    assert shell_path.parse(out) == ["/a", "/b", "/c"]
    assert shell_path.parse("no markers at all") == []
    assert shell_path.parse(f"{m}only one marker") == []
    assert shell_path.parse(f"{m}{m}") == []


def test_probe_argv_follows_the_shell():
    sh = shell_path.probe_argv("/bin/zsh")
    assert sh[:2] == ["/bin/zsh", "-ilc"] and '"$PATH"' in sh[2]
    nu = shell_path.probe_argv("/opt/homebrew/bin/nu")
    assert nu[1] == "-ilc" and "$env.PATH" in nu[2]


def test_login_shell_default_by_platform(monkeypatch):
    assert shell_path.login_shell({"SHELL": "/bin/fish"}) == "/bin/fish"
    monkeypatch.setattr(shell_path.sys, "platform", "darwin")
    assert shell_path.login_shell({}) == "/bin/zsh"
    monkeypatch.setattr(shell_path.sys, "platform", "linux")
    assert shell_path.login_shell({}) == "/bin/bash"


def test_merge_keeps_the_order_and_appends_only_new_folders():
    env = {"PATH": "/venv/bin:/usr/bin"}
    assert shell_path.merge(["/usr/bin", "/new/bin", "/new/bin", "/other"], env) == [
        "/new/bin",
        "/other",
    ]
    assert env["PATH"] == "/venv/bin:/usr/bin:/new/bin:/other"
    assert shell_path.merge(["/usr/bin"], env) == []


async def test_probe_reads_the_shell_and_marks_the_run(tmp_path):
    sh = fake_shell(tmp_path, "/from/profile:/usr/bin:/bin", noise="\x1b[32mhello from rc\x1b[0m")
    assert await shell_path.probe(sh) == ["/from/profile", "/usr/bin", "/bin"]
    assert (tmp_path / "marker").read_text().strip() == "1"  # a profile can see it is a probe


async def test_probe_gives_up_on_a_shell_that_hangs_or_is_missing(tmp_path):
    slow = fake_shell(tmp_path, "/x", sleep=5)
    t0 = time.monotonic()
    assert await shell_path.probe(slow, timeout=0.3) == []
    assert time.monotonic() - t0 < 3
    assert await shell_path.probe(str(tmp_path / "no-such-shell")) == []


async def test_refresh_adds_new_folders_once_per_ttl_and_can_be_turned_off(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SHELL", fake_shell(tmp_path, f"{tools}:/usr/bin:/bin"))
    monkeypatch.setenv("PEPO_NO_SHELL_PATH", "1")
    assert await shell_path.refresh() == [] and os.environ["PATH"] == "/usr/bin:/bin"
    monkeypatch.delenv("PEPO_NO_SHELL_PATH")
    assert await shell_path.refresh() == [str(tools)]
    assert os.environ["PATH"] == f"/usr/bin:/bin:{tools}"
    # within the TTL nothing runs again, even when the profile changed
    monkeypatch.setenv("SHELL", fake_shell(tmp_path, "/later:/usr/bin", name="fakesh2"))
    assert await shell_path.refresh() == []
    assert await shell_path.refresh(force=True) == ["/later"]


async def test_refresh_if_missing_only_probes_when_a_command_is_not_found(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    agent = tools / "some-agent"
    agent.write_text("#!/bin/sh\necho 1.0\n")
    agent.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SHELL", fake_shell(tmp_path, f"{tools}:/usr/bin:/bin"))
    assert await shell_path.refresh_if_missing(["sh"]) == []  # found: no probe
    assert not (tmp_path / "marker").exists()
    assert shutil.which("some-agent") is None
    assert await shell_path.refresh_if_missing(["sh", "some-agent"]) == [str(tools)]
    assert shutil.which("some-agent") == str(agent)


async def test_agent_detect_finds_an_agent_installed_after_the_daemon_started(
    tmp_path, monkeypatch
):
    """agent.detect through a real daemon: codex appears in a folder only the login shell knows."""
    from pepo.client import AsyncClient
    from pepo.daemon.testing import running_daemon

    tools = tmp_path / "tools"
    tools.mkdir()
    codex = tools / "codex"
    codex.write_text("#!/bin/sh\necho codex-cli 9.9.9\n")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SHELL", fake_shell(tmp_path, f"{tools}:/usr/bin:/bin"))
    async with running_daemon(tmp_path, modules=["store", "agents"]) as (_daemon, sock):
        client = AsyncClient(socket_path=sock, client="cli")
        await client.connect()
        try:
            found = {a["id"]: a for a in (await client.call("agent.detect", {}))["agents"]}
        finally:
            await client.close()
    assert found["codex"]["path"] == str(codex) and found["codex"]["version"] == "codex-cli 9.9.9"
    assert found["claude"]["path"] is None


async def test_git_missing_is_said_in_words_and_heals_when_the_shell_has_it(tmp_path, monkeypatch):
    real_git = shutil.which("git")
    assert real_git
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("SHELL", fake_shell(tmp_path, str(tmp_path / "empty")))
    with pytest.raises(RpcError) as e:
        await git("--version", cwd=tmp_path)
    assert e.value.code == ErrorCode.UNAVAILABLE
    assert "git is not installed" in e.value.message and "pepo doctor" in e.value.message
    # git gets installed; the daemon is not restarted
    shell_path.reset_for_tests()
    gitdir = os.path.dirname(real_git)
    monkeypatch.setenv("SHELL", fake_shell(tmp_path, f"{gitdir}:/usr/bin:/bin", name="fakesh2"))
    res = await git("--version", cwd=tmp_path)
    assert res.ok and res.stdout.startswith("git version")

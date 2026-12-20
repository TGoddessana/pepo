"""`pepo agent catalog | show | hooks` against a real daemon (contracts v2.12, docs/10 section 3)."""

from __future__ import annotations

import asyncio
import json

from pepo.cli.main import main
from pepo.daemon.testing import running_daemon
from pepo.settings import read_settings


async def run(capsys, *argv: str, rc: int = 0) -> str:
    got = await asyncio.to_thread(main, list(argv))
    assert got == rc, capsys.readouterr()
    return capsys.readouterr().out


async def test_agent_catalog_show_and_hooks(tmp_path, capsys, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gemini = bin_dir / "gemini"
    gemini.write_text("#!/bin/sh\necho 0.70.1\n")
    gemini.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    async with running_daemon(tmp_path, modules=["store", "attention", "pty", "agents"]) as (d, _):
        out = await run(capsys, "agent", "catalog")
        lines = out.splitlines()
        assert lines[0].split() == [
            "ID",
            "NAME",
            "INSTALLED",
            "CHAT",
            "STATUS",
            "HOOKS",
            "PERMISSIONS",
        ]
        row = next(ln for ln in lines if ln.startswith("gemini "))
        assert "0.70.1" in row and "ACP" in row and "can install" in row
        assert "ask, full-access" in row
        codex = next(ln for ln in lines if ln.startswith("codex "))
        assert "not installed" in codex and "app-server" in codex and "per run" in codex
        assert lines[-1] == "1 of 47 installed. Details: pepo agent show <id>"
        only = await run(capsys, "agent", "catalog", "--installed")
        assert [ln.split()[0] for ln in only.splitlines()[1:2]] == ["gemini"]
        listed = json.loads(await run(capsys, "agent", "catalog", "--json"))["agents"]
        assert len(listed) == 47 and listed[0]["id"] == "claude"

        shown = await run(capsys, "agent", "show", "kiro")
        assert "Agent:        Kiro (kiro)" in shown and "Command:      kiro-cli" in shown
        assert "Chat:         yes, through ACP" in shown
        assert "First prompt: typed in after start" in shown
        assert "Chat needs:   version 3.1.0 or newer" in shown
        assert "Sign in:      kiro-cli login" in shown
        await run(capsys, "agent", "show", "nope", rc=2)

        status = await run(capsys, "agent", "hooks")
        assert any(ln.startswith("claude") and "per run" in ln for ln in status.splitlines())
        assert any(ln.startswith("gemini") and "not installed" in ln for ln in status.splitlines())
        installed = await run(capsys, "agent", "hooks", "install", "gemini")
        assert installed.startswith("gemini") and "installed" in installed and "kept" in installed
        settings_file = d.paths.agent_home / ".gemini" / "settings.json"
        assert set(json.loads(settings_file.read_text())["hooks"]) == {
            "BeforeAgent",
            "AfterAgent",
            "AfterTool",
            "BeforeTool",
        }
        assert read_settings(d.paths).managed_agent_hooks == ["gemini"]
        res = json.loads(await run(capsys, "agent", "hooks", "status", "--json"))
        assert {h["agent"]: h["state"] for h in res["hooks"]}["gemini"] == "installed"
        await run(capsys, "agent", "hooks", "remove", "gemini")
        assert json.loads(settings_file.read_text()) == {}
        assert read_settings(d.paths).managed_agent_hooks == []


async def test_kept_hooks_are_repaired_when_the_daemon_starts(tmp_path, monkeypatch):
    from pepo.agents import hook_install
    from pepo.agents.hook_specs import HOOK_SPECS
    from pepo.contracts.paths import PepoPaths
    from pepo.daemon.testing import temp_paths
    from pepo.settings import update_settings

    paths: PepoPaths = temp_paths(tmp_path)
    paths.home.mkdir(parents=True, exist_ok=True)
    update_settings(paths, {"managed_agent_hooks": ["cursor"]})
    cursor = hook_install.config_path(HOOK_SPECS["cursor"], paths)
    gemini = hook_install.config_path(HOOK_SPECS["gemini"], paths)
    async with running_daemon(tmp_path, modules=["store", "attention", "pty", "agents"]):
        assert hook_install.status(HOOK_SPECS["cursor"], paths).state == "installed"
        assert cursor.exists()
        assert not gemini.exists()  # not kept: never written

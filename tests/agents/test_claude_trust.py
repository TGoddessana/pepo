"""Claude folder pre-trust (port of orca's claude-folder-trust-file.ts): the merge, the atomic
replace, a missing or invalid config, CLAUDE_CONFIG_DIR, and when a launch writes it. Every file
lives under tmp_path; the real ~/.claude.json is never read or written."""

from __future__ import annotations

import json
import os
import stat

import pytest

from pepo.agents import claude_trust as ct
from pepo.contracts.paths import SETTING_AGENT_WORKSPACE_TRUST


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "agent-home"
    h.mkdir()
    return h


def read(p):
    return json.loads(p.read_text())


def test_merge_keeps_every_other_key_and_mode(home, tmp_path):
    cfg = home / ".claude.json"
    cfg.write_text(
        json.dumps(
            {
                "numStartups": 7,
                "oauthAccount": {"email": "x"},
                "projects": {"/other": {"allowedTools": ["Bash"], "hasTrustDialogAccepted": True}},
            }
        )
    )
    os.chmod(cfg, 0o640)
    wt = tmp_path / "ws" / "fix-add"
    wt.mkdir(parents=True)
    assert ct.grant_workspace_trust(cfg, str(wt)) == "granted"
    data = read(cfg)
    assert data["numStartups"] == 7 and data["oauthAccount"] == {"email": "x"}
    assert data["projects"]["/other"] == {"allowedTools": ["Bash"], "hasTrustDialogAccepted": True}
    assert data["projects"][os.path.realpath(wt)] == {"hasTrustDialogAccepted": True}
    assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o640
    assert cfg.read_text().endswith("}\n") and '\n  "numStartups": 7' in cfg.read_text()
    assert not list(home.glob("*.tmp")) and not (home / ".claude.json.lock").exists()
    # already trusted: the file is left alone
    before = cfg.stat().st_mtime_ns
    assert ct.grant_workspace_trust(cfg, str(wt)) == "unchanged"
    assert cfg.stat().st_mtime_ns == before


def test_existing_project_entry_keeps_its_fields(home):
    cfg = home / ".claude.json"
    cfg.write_text(json.dumps({"projects": {"/w": {"allowedTools": [], "x": 1}}}))
    assert ct.grant_folder_trust(cfg, ["/w"]) == "granted"
    assert read(cfg)["projects"]["/w"] == {
        "allowedTools": [],
        "x": 1,
        "hasTrustDialogAccepted": True,
    }


def test_invalid_or_odd_configs_are_never_rewritten(home):
    cfg = home / ".claude.json"
    for text in ("{not json", "[1, 2]", json.dumps({"projects": ["/w"]})):
        cfg.write_text(text)
        assert ct.grant_folder_trust(cfg, ["/w"]) == "unreadable"
        assert cfg.read_text() == text
    cfg.write_text("﻿" + json.dumps({"a": 1}))  # a BOM an editor saved
    assert ct.grant_folder_trust(cfg, ["/w"]) == "granted"
    assert read(cfg) == {"a": 1, "projects": {"/w": {"hasTrustDialogAccepted": True}}}


def test_missing_config_is_created_owner_only(home):
    cfg = home / ".claude.json"
    assert ct.grant_folder_trust(cfg, ["/w"]) == "granted"
    assert read(cfg) == {"projects": {"/w": {"hasTrustDialogAccepted": True}}}
    assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o600
    # never its folder, and never while Claude has a backup to restore
    assert ct.grant_folder_trust(home / "nope" / ".claude.json", ["/w"]) == "missing-config"
    assert not (home / "nope").exists()
    other = home / "b" / ".claude.json"
    (home / "b" / "backups").mkdir(parents=True)
    (home / "b" / "backups" / ".claude.json.backup.123").write_text("{}")
    assert ct.grant_folder_trust(other, ["/w"]) == "missing-config" and not other.exists()


def test_symlinked_config_stays_a_link(home, tmp_path):
    real = tmp_path / "dotfiles" / "claude.json"
    real.parent.mkdir()
    real.write_text(json.dumps({"k": "v"}))
    cfg = home / ".claude.json"
    cfg.symlink_to(real)
    assert ct.grant_folder_trust(cfg, ["/w"]) == "granted"
    assert cfg.is_symlink() and read(real)["projects"] == {"/w": {"hasTrustDialogAccepted": True}}


def test_claudes_lock_is_respected(home, monkeypatch):
    monkeypatch.setattr(ct, "LOCK_DELAYS_S", (0.01, 0.01))
    cfg = home / ".claude.json"
    cfg.write_text("{}")
    (home / ".claude.json.lock").mkdir()  # Claude is writing it
    assert ct.grant_folder_trust(cfg, ["/w"]) == "locked"
    assert cfg.read_text() == "{}" and not list(home.glob("*.tmp"))


def test_config_file_location(home, tmp_path):
    assert ct.resolve_config_file({}, home) == home / ".claude.json"
    assert ct.resolve_config_file({"CLAUDE_CODE_CUSTOM_OAUTH_URL": "x"}, home) == (
        home / ".claude-custom-oauth.json"
    )
    cdir = tmp_path / "cdir"
    cdir.mkdir()
    assert ct.resolve_config_file({"CLAUDE_CONFIG_DIR": str(cdir)}, home) == cdir / ".claude.json"
    assert ct.resolve_config_file({"CLAUDE_CONFIG_DIR": ""}, home) == home / ".claude.json"
    (cdir / ".config.json").write_text("{}")  # legacy name wins
    assert ct.resolve_config_file({"CLAUDE_CONFIG_DIR": str(cdir)}, home) == cdir / ".config.json"
    (home / ".claude").mkdir()
    (home / ".claude" / ".config.json").write_text("{}")
    assert ct.resolve_config_file({}, home) == home / ".claude" / ".config.json"


def test_never_a_home_or_root(home):
    assert ct.too_broad("/", [str(home)])
    assert ct.too_broad(str(home), [str(home)])
    assert ct.too_broad(str(home.parent), [str(home)])
    assert not ct.too_broad(str(home / "ws" / "x"), [str(home)])


# ------------------------------------------------------------------ on launch


async def launch_in(env, wid: str, path, *, is_main: bool = False):
    d, mgr, _, _ = env
    ws = d.service("workspace")
    path.mkdir(parents=True, exist_ok=True)
    wt = ws.add(wid, wid)
    ws.worktrees[wid] = wt.model_copy(update={"path": str(path), "is_main": is_main})
    # the trust write is done before launch returns
    await mgr.launch(
        worktree_id=wid, agent="fake", prompt="hi", extra_env={"FAKE_AGENT_STEP_MS": "30"}
    )


async def test_launch_trusts_only_worktrees_pepo_made(env):
    d = env[0]
    cfg = d.paths.agent_home / ".claude.json"
    d.paths.agent_home.mkdir(parents=True, exist_ok=True)
    made = d.paths.workspaces / "acme" / "fix-add"
    await launch_in(env, "wt_made", made)
    assert read(cfg)["projects"] == {os.path.realpath(made): {"hasTrustDialogAccepted": True}}

    # a main checkout, or a worktree pepo did not make, is left to Claude's dialog
    await launch_in(env, "wt_main_co", d.paths.workspaces / "acme" / "main", is_main=True)
    await launch_in(env, "wt_outside", d.paths.home.parent / "elsewhere")
    assert list(read(cfg)["projects"]) == [os.path.realpath(made)]

    # settings.json turns it off
    d.paths.settings.write_text(json.dumps({SETTING_AGENT_WORKSPACE_TRUST: False}))
    await launch_in(env, "wt_off", d.paths.workspaces / "acme" / "later")
    assert list(read(cfg)["projects"]) == [os.path.realpath(made)]

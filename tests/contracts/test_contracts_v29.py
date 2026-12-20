"""Contracts v2.9 (docs/08 section 9): the whole settings model, its reader and writer."""

from __future__ import annotations

import json

import pytest

from pepo.contracts import rpc
from pepo.contracts.paths import PepoPaths
from pepo.settings import read_settings, update_settings


@pytest.fixture
def paths(tmp_path, monkeypatch):
    for var in ("PEPO_DEFAULT_AGENT", "PEPO_WORKSPACES", "PEPO_GLYPHS", "PEPO_NO_NOTIFY"):
        monkeypatch.delenv(var, raising=False)
    return PepoPaths(
        home=tmp_path, workspaces=tmp_path / "ws", skills_home=tmp_path / "sk", agent_home=tmp_path
    )


def test_version_and_methods():
    assert tuple(map(int, rpc.CONTRACT_VERSION.split("."))) >= (2, 10, 0)
    for m in ("agent.detect", "project.update", "notify.test"):
        assert m in rpc.METHODS
    assert rpc.METHODS["settings.get"][1] is rpc.Settings


def test_defaults_are_orcas(paths):
    s = read_settings(paths)
    assert s.agent_permission_default == "full-access"  # user decision 2026-12-14, orca's
    assert s.agent_default_surface == "terminal" and s.default_agent is None
    assert s.theme == "system" and s.glyphs == "auto"
    assert s.notifications.enabled and not s.notifications.terminal_bell
    assert s.nested_worker_max_depth == 4 and s.onboarding is None
    assert s.worker_permission == "full-access" and not s.coordinator_approvals


def test_one_bad_value_falls_back_alone(paths):
    paths.settings.write_text(
        json.dumps({"theme": "blue", "glyphs": "ascii", "coordinator_approvals": "yes"})
    )
    s = read_settings(paths)
    assert s.theme == "system" and s.glyphs == "ascii" and s.coordinator_approvals is False


def test_env_wins_and_is_named(paths, monkeypatch):
    monkeypatch.setenv("PEPO_DEFAULT_AGENT", "codex")
    assert read_settings(paths).from_env == {"default_agent": "PEPO_DEFAULT_AGENT"}


def test_update_keeps_other_keys_and_reset_removes(paths):
    paths.settings.write_text(json.dumps({"mine": 1, "theme": "dark"}))
    update_settings(paths, {"glyphs": "ascii"}, reset=["theme"])
    assert json.loads(paths.settings.read_text()) == {"mine": 1, "glyphs": "ascii"}


def test_update_params_refuse_unknown_and_bounds():
    with pytest.raises(ValueError):
        rpc.SettingsUpdateParams(colour="red")
    with pytest.raises(ValueError):
        rpc.SettingsUpdateParams(nested_worker_max_depth=0)

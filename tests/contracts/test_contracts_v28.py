"""Contracts v2.8 (orchestration gaps): migration 006, the 31 commands, settings, who is a person."""

from __future__ import annotations

import json
import sqlite3

import pytest

import pepo.orchestration.rpc  # noqa: F401  (registers the handlers)
from pepo.contracts import rpc
from pepo.contracts.paths import PepoPaths
from pepo.contracts.runtime import CallContext, registered_handlers
from pepo.contracts.testing import FakeDaemon
from pepo.settings import orchestration_settings, update_settings

COMMANDS = """run-create run-use run-current run-list run-show task-create task-list task-update
worker-start worker-list worker-show worker-read worker-stop worker-keep-open worker-release
worker-abandon approve deny send reply ask check inbox gate-create gate-resolve gate-list dispatch
dispatch-show brief request-show reset""".split()


def test_every_command_has_a_method_and_a_handler():
    assert len(COMMANDS) == 31
    for c in COMMANDS:
        assert f"orchestration.{c}" in rpc.METHODS
        assert f"orchestration.{c}" in registered_handlers()


def test_old_calls_still_validate():
    """New fields are optional: what 2.7 callers send keeps working."""
    M = rpc.METHODS
    M["orchestration.worker-start"][0].model_validate(
        {"spec": "x", "agent": "fake", "mode": "chat"}
    )
    M["orchestration.send"][0].model_validate({"to": "owner", "subject": "s"})
    M["orchestration.check"][0].model_validate({"peek": True})
    M["orchestration.ask"][0].model_validate({"question": "q", "timeout_s": 0})
    assert M["orchestration.worker-list"][0].model_validate({}).limit is None


def test_migration_006_defaults_for_old_rows(tmp_path):
    c = FakeDaemon.open(tmp_path).store.conn
    c.execute("INSERT INTO runs(id,objective,created_at,updated_at) VALUES('r','o',1,1)")
    c.execute("INSERT INTO tasks(id,run_id,spec,created_at) VALUES('t','r','s',1)")
    c.execute(
        "INSERT INTO dispatch_contexts(id,run_id,task_id,created_at,updated_at)"
        " VALUES('d','r','t',1,1)"
    )
    c.execute("INSERT INTO worker_dispatches(dispatch_id,created_at,updated_at) VALUES('d',1,1)")
    c.execute("INSERT INTO decision_gates(id,asker,question,created_at) VALUES('g','a','q',1)")
    wd = dict(c.execute("SELECT * FROM worker_dispatches").fetchone())
    assert (wd["host"], wd["owns_terminal"], wd["keep_open"]) == ("local", 1, 0)
    assert wd["auto_close_at"] is None and wd["release_state"] is None
    assert c.execute("SELECT kind FROM decision_gates").fetchone()[0] == "ask"
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO worker_approvals(id,dispatch_id,title,state,created_at)"
            " VALUES('a','d','t','nope',1)"
        )


def test_settings_defaults_and_bad_values(tmp_path):
    paths = PepoPaths(tmp_path, tmp_path, tmp_path, tmp_path)
    s = orchestration_settings(paths)
    assert (s.worker_permission, s.coordinator_approvals) == ("full-access", False)
    assert s.worker_auto_close and s.resume_work_on_restart
    for bad in ("yes", 1, "true", None, []):
        paths.settings.write_text(json.dumps({"coordinator_approvals": bad}))
        assert orchestration_settings(paths).coordinator_approvals is False
    paths.settings.write_text(json.dumps({"worker_permission": "everything"}))
    assert orchestration_settings(paths).worker_permission == "ask"


def test_update_settings_keeps_other_keys_and_refuses_a_broken_file(tmp_path):
    paths = PepoPaths(tmp_path, tmp_path, tmp_path, tmp_path)
    paths.settings.write_text('{"agent_workspace_trust": false}')
    update_settings(paths, {"coordinator_approvals": True})
    assert json.loads(paths.settings.read_text()) == {
        "agent_workspace_trust": False,
        "coordinator_approvals": True,
    }
    paths.settings.write_text("{ not json")
    with pytest.raises(ValueError):
        update_settings(paths, {"coordinator_approvals": True})
    assert paths.settings.read_text() == "{ not json"


def test_only_the_tui_without_an_agent_caller_is_a_person(tmp_path):
    d = FakeDaemon.open(tmp_path)
    assert CallContext(d, "owner", client="tui").is_person
    assert not CallContext(d, "owner", client="cli").is_person  # a CLI call without a token
    assert not CallContext(d, "terminal:t", client="tui").is_person


async def test_an_agent_cannot_change_settings(tmp_path):
    d = FakeDaemon.open(tmp_path)
    for caller, client in (("owner", "cli"), ("chat:c", "agent"), ("terminal:t", "tui")):
        with pytest.raises(rpc.RpcError) as e:
            await d.invoke(
                "settings.update", {"coordinator_approvals": True}, caller=caller, client=client
            )
        assert e.value.code == rpc.ErrorCode.REFUSED
    res = await d.invoke("settings.update", {"coordinator_approvals": True}, client="tui")
    assert res.coordinator_approvals and d.events_of("settings.changed")

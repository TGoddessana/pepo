"""`pepo automations ...` parsing and output, with the daemon call replaced (no daemon)."""

from __future__ import annotations

from typing import Any

import pytest

import pepo.cli.automations as cli
from pepo.cli.main import main

A = {
    "id": "auto_1",
    "name": "standup",
    "prompt": "p",
    "bot": {"bot_id": "bot_1", "runs_in": "new", "chat_id": None,
            "results_to": {"kind": "channel", "label": "C1 (Slack)"}},
    "project": None,
    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    "cron": None,
    "dtstart": 0,
    "timezone": "UTC",
    "once": None,
    "on": [{"id": "t", "source": "slack", "event": "mentioned", "in_": ["C1"], "from_": None}],
    "precheck": {"command": "true", "timeout_s": 60},
    "enabled": True,
    "next_run_at": None,
    "last_run_at": None,
}  # fmt: skip
RUN = {
    "id": "arun_1", "automation_id": "auto_1", "status": "skipped_missed", "trigger": "scheduled",
    "scheduled_for": 0, "occurrence_count": 3, "error": "pepo was not running",
}  # fmt: skip


@pytest.fixture
def calls(monkeypatch):
    got: list[tuple[str, dict[str, Any]]] = []

    def fake_call(method: str, params: dict[str, Any] | None = None) -> Any:
        got.append((method, params or {}))
        if method in ("automations.create", "automations.edit"):
            return A
        if method == "automations.show":
            return {"automation": A, "runs": [RUN], "schedule_text": "Daily at 09:00 (UTC)",
                    "results_text": "results to: C1 (Slack)"}  # fmt: skip
        if method == "automations.list":
            return {"automations": [A]}
        if method == "automations.runs":
            return {"runs": [RUN]}
        if method in ("automations.run", "automations.cancel-run"):
            return {**RUN, "status": "dispatched", "error": None}
        if method == "automations.trigger-options":
            return {"sources": {"slack": ["mentioned"], "github": ["comment"]}}
        return {"ok": True}

    monkeypatch.setattr(cli, "call", fake_call)
    return got


def test_create_sends_orca_flags_and_prints_results_to(calls, capsys):
    rc = main([
        "automations", "create", "--name", "standup", "--prompt", "Say hi", "--bot", "scout",
        "--trigger", "weekdays", "--time", "08:30", "--timezone", "Asia/Seoul",
        "--runs-in", "chat:bc_1", "--results-to", "channel:conn_s:C1", "--precheck", "true",
        "--precheck-timeout", "30", "--missed-run-grace-minutes", "60", "--disabled",
    ])  # fmt: skip
    assert rc == 0
    method, p = calls[0]
    assert method == "automations.create"
    assert p == {
        "name": "standup", "prompt": "Say hi", "bot": "scout", "runs_in": "chat", "chat": "bc_1",
        "results_to": "channel:conn_s:C1", "trigger": "weekdays", "time": "08:30",
        "timezone": "Asia/Seoul", "precheck": "true", "precheck_timeout_s": 30, "enabled": False,
        "missed_run_grace_minutes": 60,
    }  # fmt: skip
    out = capsys.readouterr().out
    assert out.startswith("created standup  auto_1")
    assert "results to: C1 (Slack)" in out and "Daily at 09:00 (UTC)" in out
    assert "on slack.mentioned in=C1" in out and "skipped_missed x3" in out


def test_on_rules_and_a_wait(calls):
    main([
        "automations", "create", "--name", "w", "--prompt", "p", "--bot", "scout", "--once",
        "--by", "2h", "--on", 'slack.message in=C1 contains="ship it" from=@U07',
        "--on", "github:pr_merged:acme/web", "--json",
    ])  # fmt: skip
    p = calls[0][1]
    assert p["once"] is True and p["once_by"] > 0
    first, second = p["on"]
    assert (first["source"], first["event"], first["in"], first["text_contains"], first["from"]) == (
        "slack", "message", ["C1"], "ship it", ["slack:U07"],
    )  # fmt: skip
    assert (second["source"], second["event"], second["in"]) == (
        "github",
        "pr_merged",
        ["acme/web"],
    )


def test_parse_by():
    assert cli.parse_by("1h30m", now_ms=0) == 90 * 60_000
    assert cli.parse_by("3d", now_ms=0) == 3 * 86_400_000
    assert cli.parse_by("2026-12-11T09:00:00+09:00") == 1_796_947_200_000
    assert cli.parse_by("2026-12-11T00:00:00Z") == 1_796_947_200_000
    with pytest.raises(SystemExit):
        cli.parse_by("someday")


def test_edit_remove_run_cancel_runs_options(calls, capsys):
    main(
        [
            "automations",
            "edit",
            "auto_1",
            "--trigger",
            "none",
            "--on",
            "none",
            "--precheck",
            "",
            "--enabled",
        ]
    )
    assert calls[-2] == (
        "automations.edit",
        {"id": "auto_1", "trigger": "none", "on": [], "precheck": "", "enabled": True},
    )
    main(["automations", "remove", "--id", "auto_1"])
    assert calls[-1] == ("automations.remove", {"id": "auto_1"})
    main(["automations", "run", "auto_1"])
    assert calls[-1] == ("automations.run", {"id": "auto_1"})
    main(["automations", "cancel-run", "auto_1", "--run", "arun_1"])
    assert calls[-1] == ("automations.cancel-run", {"run_id": "arun_1"})
    main(
        [
            "automations",
            "runs",
            "--id",
            "auto_1",
            "--status",
            "completed,dispatch_failed",
            "--limit",
            "5",
        ]
    )
    assert calls[-1] == (
        "automations.runs",
        {"automation_id": "auto_1", "status": ["completed", "dispatch_failed"], "limit": 5},
    )
    capsys.readouterr()
    main(["automations", "trigger-options", "--source", "slack"])
    assert capsys.readouterr().out == "slack: mentioned\n"
    main(["automations", "list"])
    assert "auto_1  standup  bot bot_1  FREQ=DAILY" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv,msg",
    [
        (["create", "--prompt", "p"], "--name is required"),
        (["create", "--name", "n", "--prompt", "p", "--runs-in", "elsewhere"], "--runs-in takes"),
        (["create", "--name", "n", "--prompt", "p", "--by", "2h"], "--by goes with --once"),
        (["create", "--name", "n", "--prompt", "p", "--on", "slack.typing"], "no event 'typing'"),
        (["show"], "which automation"),
        (["cancel-run", "auto_1"], "which run"),
    ],
)
def test_cli_refusals(calls, capsys, argv, msg):
    with pytest.raises(SystemExit) as e:
        main(["automations", *argv])
    assert e.value.code == 2 and msg in capsys.readouterr().err
    assert calls == []


def test_let_bot_react_flags(calls):
    main(["automations", "create", "--name", "n", "--prompt", "p", "--bot", "scout",
          "--trigger", "daily", "--let-bot-react", "--json"])  # fmt: skip
    assert calls[-1][1]["let_bot_react"] is True
    main(["automations", "create", "--name", "n", "--prompt", "p", "--bot", "scout",
          "--trigger", "daily", "--json"])  # fmt: skip
    assert "let_bot_react" not in calls[-1][1]  # the daemon's default: a note
    main(["automations", "edit", "auto_1", "--no-let-bot-react", "--json"])
    assert calls[-1] == ("automations.edit", {"id": "auto_1", "let_bot_react": False})

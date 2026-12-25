"""ACP round 2 (contracts v2.14, docs/10-p5.html section 2): the version check before a start,
per-agent instruction delivery, the agents' own additions (subagents, background tasks, usage
limits), the model list, shared servers and the tool-free run. Against tools/fake-acp-agent,
which stands in for the agent named in PEPO_FAKE_ACP_AS."""

from __future__ import annotations

import dataclasses
import json
import os
import stat
import time

import pytest

from pepo.agents import acp_instructions, acp_models, acp_preflight, acp_specs
from pepo.chat import acp_dialects, acp_pool
from pepo.chat.acp_dialects import HelperUpdate, Roster
from pepo.settings import update_settings
from tests.waiting import patience

AGENT = "fake-acp"


async def finished(env, chat_id, n=1):
    return await env.wait_event(chat_id, "turn_finished", n)


def texts(env, chat_id):
    return [e["data"]["text"] for e in env.events(chat_id, "assistant_text")]


def notes(env, chat_id):
    return [e["data"]["text"] for e in env.events(chat_id, "system")]


@pytest.fixture
def probe(tmp_path, monkeypatch):
    path = tmp_path / "acp-probe.json"
    monkeypatch.setenv("FAKE_ACP_PROBE", str(path))
    return lambda: json.loads(path.read_text())


@pytest.fixture
def stand_in(monkeypatch):
    def as_agent(name: str) -> None:
        monkeypatch.setenv("PEPO_FAKE_ACP_AS", name)

    return as_agent


# ---------------------------------------------------------------------------- the version check


def test_versions_are_read_and_compared_as_orca_does():
    read = acp_preflight.parse_cli_version
    assert read("GitHub Copilot CLI 1.0.109.") == "1.0.109"
    assert read("opencode v1.18.34\n") == "1.18.34"
    assert read("codebuddy 2.121.0-beta.1+build.5") == "2.121.0-beta.1+build.5"
    assert read("version 1.2.3.4") is None and read("no version here") is None
    cmp = acp_preflight.compare_versions
    assert cmp("1.18.31", "1.18.4") == 1 and cmp("2.0.0", "2.0.0") == 0
    assert cmp("2.0.14-rc.1", "2.0.14") == -1 and cmp("2.0.14-rc.2", "2.0.14-rc.10") == -1
    floor = acp_preflight.minimum_for
    # OpenCode: each release line has its own floor
    assert floor("1.18.40", ("1.18.31", "2.0.14")) == "1.18.31"
    assert floor("2.0.3", ("1.18.31", "2.0.14")) == "2.0.14"
    assert floor("0.9.0", ("1.18.31", "2.0.14")) == "1.18.31"
    # Cursor: dated builds and the 2.x line
    assert floor("2025.10.21", (), "cursor") == "2026.10.21"
    assert floor("2.1.0", (), "cursor") == "2.0.13"
    assert acp_specs.ACP_SPECS["opencode"].min_versions == ("1.18.31", "2.0.14")


async def test_a_cli_older_than_its_acp_server_is_refused_before_it_starts(tmp_path):
    def cli(version: str, code: int = 0):
        path = tmp_path / f"agent-{version or 'none'}-{code}"
        path.write_text(f"#!/bin/sh\necho 'agent {version}'\nexit {code}\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return str(path)

    old = await acp_preflight.check(cli("0.60.2"), agent="gemini", floors=("0.68.0",))
    assert (old.status, old.version, old.minimum) == ("too_old", "0.60.2", "0.68.0")
    assert "0.60.2 is too old for a chat" in acp_preflight.too_old_message("Gemini", old)
    assert "version 0.68.0 or newer" in acp_preflight.too_old_message("Gemini", old)
    ok = await acp_preflight.check(cli("0.70.0"), agent="gemini", floors=("0.68.0",))
    assert ok.status == "ready"
    # an answer pepo cannot read lets the start go on
    assert (
        await acp_preflight.check(cli("", 0), agent="gemini", floors=("0.68.0",))
    ).status == "unknown"
    assert (
        await acp_preflight.check(cli("0.1.0", 3), agent="gemini", floors=("0.68.0",))
    ).status == "unknown"
    missing = await acp_preflight.check(str(tmp_path / "nope"), agent="gemini", floors=("0.68.0",))
    assert missing.status == "missing"
    assert (await acp_preflight.check(cli("0.1.0"), agent="kilo", floors=())).status == "unknown"


async def test_the_chat_says_which_version_it_needs(env, monkeypatch):
    spec = dataclasses.replace(acp_specs.ACP_SPECS[AGENT], min_version="2.0.0")
    monkeypatch.setitem(acp_specs.ACP_SPECS, AGENT, spec)
    monkeypatch.setenv("FAKE_ACP_VERSION", "fake-acp-agent 1.4.0")
    acp_preflight._cache.clear()
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure"
    assert "1.4.0 is too old for a chat" in fin["data"]["error"]
    assert "needs version 2.0.0 or newer" in fin["data"]["error"]
    acp_preflight._cache.clear()


# ---------------------------------------------------------------------------- instructions


@pytest.mark.parametrize(
    ("agent", "meta"),
    [
        ("grok", {"rules": "Be brief."}),
        (
            "kiro",
            {
                "kiro": {
                    "steering": [{"name": "pepo", "inclusion": "always", "content": "Be brief."}]
                }
            },
        ),
    ],
)
async def test_instructions_ride_on_the_new_session(env, probe, stand_in, agent, meta):
    stand_in(agent)
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, system_prompt="Be brief.", prompt="!context"
    )
    await finished(env, chat.id)
    assert probe()["session_meta"] == meta
    assert texts(env, chat.id) == ["blocks: 1; first: !context"]  # not ahead of the message


async def test_an_agy_that_takes_no_system_prompt_gets_it_with_the_message(env, probe, stand_in):
    stand_in("antigravity")
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, system_prompt="Be brief.", prompt="!context"
    )
    await finished(env, chat.id)
    assert probe()["session_meta"] is None
    assert texts(env, chat.id) == ["blocks: 2; first: Be brief."]
    assert acp_instructions._agy_takes_prompt(
        {"agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}}}
    )


@pytest.mark.parametrize(
    ("agent", "flag"),
    [
        ("omp", "--append-system-prompt="),
        ("aug", "--append-system-prompt="),
        ("droid", "--append-system-prompt-file"),
    ],
)
async def test_instructions_as_a_file_on_the_command_line(env, probe, stand_in, agent, flag):
    stand_in(agent)
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, system_prompt="Be brief.", prompt="!context"
    )
    await finished(env, chat.id)
    argv = probe()["argv"]
    if flag.endswith("="):
        path = next(a for a in argv if a.startswith(flag))[len(flag) :]
    else:
        path = argv[argv.index(flag) + 1]
    assert open(path).read() == "Be brief." and stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert str(env.daemon.paths.home / "acp-instructions") in path
    assert texts(env, chat.id) == ["blocks: 1; first: !context"]
    await env.chat.release(chat.id)
    assert not os.path.exists(path)  # gone with the chat's process


@pytest.mark.parametrize(
    ("agent", "rel", "name"),
    [
        ("gemini", "GEMINI.md", "Gemini"),
        ("qwen-code", "QWEN.md", "Qwen Code"),
        ("hermes", ".hermes.md", "Hermes"),
        ("kimi", ".kimi-code/AGENTS.md", "Kimi"),
        ("goose", ".goosehints", "Goose"),
        ("cline", ".cline/rules/pepo.md", "Cline"),
        ("devin", "AGENTS.local.md", "Devin"),
        ("codebuddy", "CODEBUDDY.local.md", "CodeBuddy"),
    ],
)
async def test_instructions_as_a_file_only_that_agent_reads(env, stand_in, agent, rel, name):
    stand_in(agent)
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, system_prompt="Be brief.", prompt="!context"
    )
    await finished(env, chat.id)
    path = os.path.join(env.cwd, rel)
    assert open(path).read() == f"{acp_instructions.header(name)}\n\nBe brief.\n"
    assert texts(env, chat.id) == ["blocks: 1; first: !context"]
    acp_instructions.remove(agent, env.cwd)
    assert not os.path.exists(path)


def test_a_folder_file_the_person_wrote_keeps_their_text(tmp_path):
    mine = tmp_path / "GEMINI.md"
    mine.write_text("# My rules\n\nUse tabs.\n")
    assert acp_instructions.write_folder_file(str(tmp_path), "GEMINI.md", "Gemini", "Be brief.")
    assert mine.read_text() == (
        "# My rules\n\nUse tabs.\n\n<!-- pepo:begin -->\nBe brief.\n<!-- pepo:end -->\n"
    )
    acp_instructions.write_folder_file(str(tmp_path), "GEMINI.md", "Gemini", "Be kind.")
    assert mine.read_text().count("pepo:begin") == 1 and "Be kind." in mine.read_text()
    acp_instructions.remove_folder_file(str(tmp_path), "GEMINI.md", "Gemini")
    assert mine.read_text() == "# My rules\n\nUse tabs.\n"
    # a symlink is the person's: left alone
    target = tmp_path / "elsewhere.md"
    target.write_text("x")
    (tmp_path / "QWEN.md").symlink_to(target)
    assert not acp_instructions.write_folder_file(str(tmp_path), "QWEN.md", "Qwen Code", "t")
    assert target.read_text() == "x"


def test_the_other_deliveries(tmp_path):
    def ctx(agent, **kw):
        return acp_instructions.Context(
            agent=agent,
            text="Be brief.",
            cwd=str(tmp_path),
            env=kw.pop("env", {}),
            home=tmp_path / "home",
            key="chat-1",
            **kw,
        )

    # OpenCode 1.x, Kilo, MiMo: the file joins the person's own inline instructions
    d = acp_instructions.deliver(
        ctx(
            "opencode",
            env={"OPENCODE_CONFIG_CONTENT": '{"instructions": ["mine.md"], "theme": "x"}'},
        )
    )
    inline = json.loads(d.env["OPENCODE_CONFIG_CONTENT"])
    assert inline["theme"] == "x" and inline["instructions"][0] == "mine.md"
    assert open(inline["instructions"][1]).read() == "Be brief."
    assert list(acp_instructions.deliver(ctx("kilo")).env) == ["KILO_CONFIG_CONTENT"]
    assert list(acp_instructions.deliver(ctx("mimo-code")).env) == ["MIMOCODE_CONFIG_CONTENT"]
    assert acp_instructions.deliver(
        ctx("opencode", env={"OPENCODE_CONFIG_CONTENT": "{broken"})
    ).fallback
    # OpenCode 2: a config folder whose AGENTS.md ends with the text, the rest linked
    theirs = tmp_path / "their-config"
    theirs.mkdir()
    (theirs / "AGENTS.md").write_text("Mine.\n")
    (theirs / "opencode.json").write_text("{}")
    d = acp_instructions.deliver(ctx("opencode2", env={"OPENCODE_CONFIG_DIR": str(theirs)}))
    folder = d.env["OPENCODE_CONFIG_DIR"]
    assert open(os.path.join(folder, "AGENTS.md")).read() == "Mine.\n\nBe brief."
    assert os.path.islink(os.path.join(folder, "opencode.json"))
    assert acp_instructions.deliver(ctx("opencode", version="2.0.20")).env.get(
        "OPENCODE_CONFIG_DIR"
    )
    # Copilot: a folder of instructions, added to its list
    d = acp_instructions.deliver(ctx("copilot", env={"COPILOT_CUSTOM_INSTRUCTIONS_DIRS": "/mine"}))
    first, mine_dir = d.env["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"].split(",")
    assert first == "/mine"
    text = open(os.path.join(mine_dir, ".github", "instructions", "pepo.instructions.md")).read()
    assert text == '---\napplyTo: "**"\n---\nBe brief.\n'
    # DSH: a patch that mounts a prompt section, nothing in the workspace
    d = acp_instructions.deliver(ctx("dsh"))
    patch = json.loads(open(d.args[1]).read())
    assert d.args[0] == "--patch" and patch[0]["insert"][0]["id"] == "pepo-instructions"
    assert '"Be brief."' in open(patch[0]["insert"][0]["name"]).read()
    # Cursor: a rule in the folder while the session opens, then gone
    d = acp_instructions.deliver(ctx("cursor"))
    undo = d.around_open()
    rules = list((tmp_path / ".cursor" / "rules").glob("pepo-standing-instructions-*.mdc"))
    assert len(rules) == 1 and "alwaysApply: true" in rules[0].read_text()
    undo()
    assert not (tmp_path / ".cursor").exists()
    # kept with the session: a reopened one is not given them again
    assert acp_instructions.deliver(ctx("grok", fresh=False)) == acp_instructions.Delivery()
    assert acp_instructions.deliver(ctx("qoder-cn")).args[0] == "--append-system-prompt-file"
    for agent in acp_specs.ACP_SPECS:
        if agent != AGENT:
            assert not acp_instructions.deliver(ctx(agent)).fallback or agent == "antigravity", (
                agent
            )


# ---------------------------------------------------------------------------- dialects


def test_reset_waits_and_quota_notices():
    wait = acp_dialects.reset_wait_ms
    assert wait("Resets in 2h30m0s.") == 9_000_000
    assert wait("Please retry in 3 hours, and 5 minutes") == 11_100_000
    assert wait("reset after 45s") == 45_000 and wait("try later") is None
    agy = "\u26a0 Individual quota reached. Please upgrade your subscription. Resets in 2h30m0s."
    assert acp_dialects.is_agy_quota_notice(agy)
    assert not acp_dialects.is_agy_quota_notice("The model says: Individual quota reached")
    got = acp_dialects.reply_notice("antigravity", agy, at_ms=1_000)
    assert got.resets_at == 9_001_000 and got.detail.startswith("Individual quota reached")
    assert acp_dialects.reply_notice("gemini", agy) is None
    fail = acp_dialects.prompt_failure
    assert fail("gemini", 429, "Too many requests", None) and fail("gemini", 500, "x", None) is None
    assert fail("grok", acp_dialects.GROK_RATE_LIMITED, "rate limited", None)
    oc = fail(
        "opencode", -32603, "quota", {"errorName": "provider.quota", "retryAfterMs": 60_000}, 5
    )
    assert oc.resets_at == 60_005 and fail("opencode", -32603, "x", {"errorName": "other"}) is None
    devin = fail(
        "devin", -32603, "Your weekly usage quota has been exhausted. Resets in 3 days", None, 0
    )
    assert devin.window == "weekly" and devin.resets_at == 3 * 86_400_000
    utc = fail("devin", -32603, "Reached free model rate limit. Try again at 23:30 UTC", None, 0)
    assert utc.resets_at == (23 * 60 + 31) * 60_000
    assert fail("devin", -32603, "boom", None) is None
    assert "It resets at" in acp_dialects.describe_reset(int(time.time() * 1000) + 3_600_000)


def test_helpers_per_agent():
    grok = acp_dialects.session_update
    assert grok(
        "grok", {"sessionUpdate": "subagent_spawned", "subagent_id": "s1", "description": "Review"}
    ) == [HelperUpdate("s1", "subagent", "working", "Review")]
    done = grok(
        "grok",
        {
            "sessionUpdate": "subagent_finished",
            "subagent_id": "s1",
            "status": "success",
            "output": "ok<subagent_meta>x</subagent_meta>",
        },
    )
    assert (done[0].state, done[0].detail) == ("completed", "ok")
    assert (
        grok(
            "grok",
            {"sessionUpdate": "task_backgrounded", "task_id": "t1", "command": "npm run dev"},
        )[0].kind
        == "background"
    )
    assert (
        grok(
            "grok",
            {"sessionUpdate": "task_backgrounded", "task_id": "t2", "command": "[subagent:x] go"},
        )
        == []
    )
    killed = grok(
        "grok",
        {
            "sessionUpdate": "task_completed",
            "task_snapshot": {"task_id": "t1", "explicitly_killed": True},
        },
    )
    assert killed[0].state == "stopped" and killed[0].known_only
    assert grok("gemini", {"sessionUpdate": "subagent_spawned", "subagent_id": "s1"}) == []
    droid = acp_dialects.tool_update
    start = droid(
        "droid",
        {"toolCallId": "c1", "status": "in_progress", "title": "Task"},
        "Task",
        {"description": "Audit"},
    )
    assert start == [HelperUpdate("c1", "subagent", "working", "Audit")]
    assert (
        droid("droid", {"toolCallId": "c1", "status": "pending", "title": "Task"}, "Task", {}) == []
    )
    assert (
        droid("droid", {"toolCallId": "c1", "status": "completed", "title": "Task"}, "Task", {})
        == []
    )
    end = droid(
        "droid",
        {
            "toolCallId": "c1",
            "status": "completed",
            "title": "Task",
            "rawOutput": {"text": "All good"},
        },
        "Task",
        {},
    )
    assert (end[0].state, end[0].detail) == ("completed", "All good")
    cut = droid(
        "droid",
        {
            "toolCallId": "c1",
            "status": "failed",
            "title": "Task",
            "rawOutput": {"text": "Tool execution cancelled by user"},
        },
        "Task",
        {},
    )
    assert cut[0].state == "stopped"
    shell = {
        "toolCallId": "c2",
        "status": "completed",
        "rawOutput": {"metadata": {"status": "running", "shellID": "sh1"}},
    }
    assert droid("opencode", shell, "Bash", {"command": "npm run dev"}) == [
        HelperUpdate("sh1", "background", "working", "npm run dev")
    ]
    over = {
        "toolCallId": "c3",
        "status": "completed",
        "rawOutput": {"metadata": {"status": "exited", "shellID": "sh1", "exit": 1}},
    }
    assert droid("opencode", over, "Bash", {})[0].state == "failed"
    child = acp_dialects.notification(
        "opencode",
        acp_dialects.OPENCODE_CHILD_METHOD,
        {
            "type": "status",
            "status": "running",
            "childSessionId": "k1",
            "rootSessionId": "r",
            "parentSessionId": "r",
            "title": "explore",
        },
    )
    assert child == [HelperUpdate("k1", "subagent", "working", "explore")]
    assert acp_dialects.client_meta("opencode") == {"opencode/child-session-updates": True}
    assert acp_dialects.client_meta("gemini") is None
    roster = Roster()
    assert (
        roster.apply(HelperUpdate("s1", "subagent", "working", "Review"))
        == "Subagent started: Review"
    )
    assert roster.apply(HelperUpdate("s1", "subagent", tokens=500)) is None
    assert roster.apply(HelperUpdate("zz", "background", "completed", known_only=True)) is None
    assert (
        roster.apply(HelperUpdate("s1", "subagent", "failed", detail="no quota"))
        == "Subagent failed: Review (no quota)"
    )
    assert (
        roster.apply(HelperUpdate("t1", "background", "working", "npm run dev"))
        == "Background task started: npm run dev"
    )
    roster.settle_turn(True)
    assert [h.id for h in roster.running()] == ["t1"] and list(roster.helpers) == ["t1"]


async def test_grok_subagents_and_background_tasks_show_in_the_chat(env, stand_in):
    stand_in("grok")
    script = "\n".join(
        [
            '!raw {"sessionUpdate": "subagent_spawned", "subagent_id": "s1", "description": "Review the diff"}',
            '!raw {"sessionUpdate": "task_backgrounded", "task_id": "t1", "command": "npm run dev"}',
            '!raw {"sessionUpdate": "subagent_finished", "subagent_id": "s1", "status": "success", "output": "fine"}',
            "!say done",
        ]
    )
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt=script)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    assert notes(env, chat.id) == [
        "Subagent started: Review the diff",
        "Background task started: npm run dev",
        "Subagent finished: Review the diff",
        "Still running after this turn: npm run dev",
    ]
    last = [e["data"] for e in env.events(chat.id, "system")][-1]
    assert [h for h in last["helpers"] if h["state"] == "working"] == [
        {"id": "t1", "kind": "background", "label": "npm run dev", "state": "working"}
    ]
    # the background task ends in a later turn
    await env.chat.send(
        chat.id,
        '!raw {"sessionUpdate": "task_completed", "task_snapshot": {"task_id": "t1", "exit_code": 0}}',
    )
    await finished(env, chat.id, 2)
    assert notes(env, chat.id)[-1] == "Background task finished: npm run dev"


async def test_opencode_child_sessions_are_asked_for_and_shown(env, probe, stand_in):
    stand_in("opencode")
    child = {
        "type": "status",
        "status": "running",
        "childSessionId": "k1",
        "rootSessionId": "$SID",
        "parentSessionId": "$SID",
        "title": "explore",
    }
    script = f"!notify opencode/session/child_update {json.dumps(child)}\n!say ok"
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt=script)
    await finished(env, chat.id)
    assert probe()["init"]["clientCapabilities"]["_meta"] == {
        "opencode/child-session-updates": True
    }
    assert "Subagent started: explore" in notes(env, chat.id)


async def test_a_usage_limit_ends_the_turn_with_when_it_resets(env, stand_in):
    stand_in("antigravity")
    notice = "\u26a0 Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h30m0s."
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=AGENT,
        prompt=f"!raw {json.dumps({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': notice}})}",
    )
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure"
    assert "Fake ACP Agent reached its usage limit. It resets at" in fin["data"]["error"]
    assert texts(env, chat.id) == []  # the notice is not the model's reply
    limit = [e["data"] for e in env.events(chat.id, "system") if "usage_limit" in e["data"]][0]
    assert limit["usage_limit"]["resets_at"] > time.time() * 1000 + 8_900_000
    stand_in("devin")
    other = await env.chat.start(
        cwd=env.cwd,
        agent=AGENT,
        prompt="!error -32603|Your weekly usage quota has been exhausted. Resets in 2 days|",
    )
    fin = await finished(env, other.id)
    assert "reached its weekly usage limit" in fin["data"]["error"]


# ---------------------------------------------------------------------------- the model list


async def test_the_models_an_agent_offers(env, tmp_path, monkeypatch):
    acp_models._cache.clear()
    home = str(env.daemon.paths.home)
    got = await acp_models.probe(AGENT, {}, home=home)
    assert [(m["id"], m["current"]) for m in got.models] == [("fake-1", True), ("fake-2", False)]
    assert got.current == "fake-1" and not got.cached
    assert not os.listdir(os.path.join(home, "acp-model-probe"))  # the probe folder is gone
    assert (await acp_models.probe(AGENT, {}, home=home)).cached
    assert not (await acp_models.probe(AGENT, {}, home=home, refresh=True)).cached
    monkeypatch.setenv("FAKE_ACP_AUTH", "required")
    acp_models._cache.clear()
    out = await acp_models.probe(AGENT, {}, home=home)
    assert out.models == [] and "signed out" in out.detail
    options = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "currentValue": "b",
                "options": [
                    {"value": "a", "name": "A"},
                    {"group": "x", "options": [{"value": "b", "name": "B"}]},
                ],
            }
        ]
    }
    assert [(m["id"], m["current"]) for m in acp_models.read_models(options)[0]] == [
        ("a", False),
        ("b", True),
    ]


# ---------------------------------------------------------------------------- shared servers


async def test_chats_the_person_starts_can_share_one_process(env, monkeypatch):
    monkeypatch.setattr(acp_pool.POOL, "idle_close_s", 0.0)
    update_settings(env.daemon.paths, {"acp_shared_servers": [AGENT]})
    a = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!pid")
    await finished(env, a.id)
    other = os.path.join(env.cwd, "other")
    os.makedirs(other)
    b = await env.chat.start(cwd=other, agent=AGENT, prompt="!pid\n!bash pwd")
    await env.wait_event(b.id, "permission_request")
    req = env.events(b.id, "permission_request")[0]["data"]
    from pepo.contracts.models import PermissionDecision

    await env.chat.respond_permission(
        b.id, req["request_id"], PermissionDecision(decision="allow_once")
    )
    await finished(env, b.id)
    assert texts(env, a.id) == texts(env, b.id)[:1] and texts(env, a.id)[0].startswith("pid: ")
    # each session has its own folder, and its request reached its own chat
    result = env.events(b.id, "tool_result")[0]["data"]
    assert os.path.realpath(other) in str(result)
    assert len(acp_pool.POOL.servers) == 1
    # a second turn on the first chat still reaches it
    await env.chat.send(a.id, "!say again")
    await finished(env, a.id, 2)
    assert texts(env, a.id)[-1] == "again"
    await env.chat.release(a.id)
    assert len(acp_pool.POOL.servers) == 1  # the other chat keeps the process
    await env.chat.release(b.id)
    assert not acp_pool.POOL.servers


async def test_a_shared_process_carries_no_chats_identity(env, probe, monkeypatch):
    monkeypatch.setattr(acp_pool.POOL, "idle_close_s", 0.0)
    update_settings(env.daemon.paths, {"acp_shared_servers": [AGENT]})
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    await finished(env, chat.id)
    assert probe()["env"]["PEPO_CALLER"] == acp_pool.NO_CALLER
    # a worker's chat reports through `pepo` as itself: never on a shared process
    worker = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi", owner="worker")
    await finished(env, worker.id)
    assert probe()["env"]["PEPO_CALLER"] == f"chat:{worker.id}"
    await env.chat.release(chat.id)
    await env.chat.release(worker.id)
    key_a, env_a = acp_pool.server_key(
        ["/bin/sh"], {"A": "1", "PEPO_CALLER": "chat:1", "PEPO_CALLER_TOKEN": "x"}
    )
    key_b, _ = acp_pool.server_key(
        ["/bin/sh"], {"A": "1", "PEPO_CALLER": "chat:2", "PEPO_CALLER_TOKEN": "y"}
    )
    key_c, _ = acp_pool.server_key(["/bin/sh"], {"A": "2"})
    assert key_a == key_b != key_c and "PEPO_CALLER_TOKEN" not in env_a


async def test_a_stopping_daemon_ends_the_shared_process(env):
    update_settings(env.daemon.paths, {"acp_shared_servers": [AGENT]})
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!pid")
    await finished(env, chat.id)
    pid = int(texts(env, chat.id)[0].removeprefix("pid: "))
    os.kill(pid, 0)  # alive
    await env.chat.shutdown()
    assert not acp_pool.POOL.servers
    for _ in patience():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await __import__("asyncio").sleep(0.05)
    else:
        raise AssertionError("the shared agent process outlived the daemon")

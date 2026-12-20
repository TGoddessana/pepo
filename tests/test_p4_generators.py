"""P4 gaps in AI commit / PR / branch naming (docs/09): every generator orca supports, model
discovery, extra arguments, the custom command, and the first-work branch rename. The agents
are small scripts in the temp folder; no real model is called."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from pepo.contracts import rpc
from pepo.contracts.rpc import RpcError, Settings
from pepo.contracts.testing import FakeDaemon
from pepo.settings import read_settings, update_settings
from pepo.workspace import autorename, generators
from tests.git.helpers import isolate_git, make_repo, run


def settings(**values):
    return Settings(**{"default_agent": "claude", **values})


def script(path: Path, body: str, python=False) -> str:
    path.write_text((f"#!{sys.executable}\n" if python else "#!/bin/sh\n") + body)
    path.chmod(0o700)
    return str(path)


def test_resolve_follows_action_then_setting_then_default():
    pick = generators.resolve
    assert pick(settings(), "commit").agent == "claude"
    assert pick(settings(source_agent="auto", default_agent="codex"), "pr").agent == "codex"
    # a default agent that cannot generate falls back to Claude, like orca
    assert pick(settings(default_agent="blank"), "commit").agent == "claude"
    chosen = pick(
        settings(
            source_agent="codex",
            source_model="gpt-5.5",
            pr_agent="opencode",
            pr_model="opencode/gpt-5.4-mini",
            source_thinking="high",
            source_args="--foo 'two words'",
            agent_cmd_overrides={"opencode": "/opt/oc"},
        ),
        "pr",
    )
    assert (chosen.agent, chosen.model, chosen.thinking) == (
        "opencode",
        "opencode/gpt-5.4-mini",
        "high",
    )
    assert chosen.args == ["--foo", "two words"] and chosen.command == "/opt/oc"
    assert pick(settings(source_agent="codex", source_model="gpt-5.5"), "commit").model == "gpt-5.5"
    for bad in (
        dict(source_agent="nope"),
        dict(source_agent="codex", disabled_agents=["codex"]),
        dict(source_agent="custom"),
        dict(source_args="'unclosed"),
        dict(source_agent="amp"),  # naming only: no read-only tool policy for a diff
    ):
        with pytest.raises(RpcError):
            pick(settings(**bad), "commit")
    assert pick(settings(branch_agent="amp"), "branch").agent == "amp"
    assert pick(settings(source_agent="custom", source_custom_command="llm -m x"), "pr").command


def test_every_agent_plans_its_own_arguments(tmp_path):
    def argv(agent, model="", thinking="", args=(), prompt="PROMPT"):
        choice = generators.Choice(agent, model, thinking, list(args))
        return generators.plan(choice, prompt, tmp_path)

    claude = argv("claude", "haiku", "low")
    assert claude.argv == ["claude", "-p", "--tools", "", "--no-session-persistence"] + [
        "--model",
        "haiku",
        "--effort",
        "low",
    ]
    assert claude.stdin == "PROMPT"
    codex = argv("codex", "gpt-5.5", "high", ["--skip-git-repo-check"])
    assert codex.argv[:5] == ["codex", "exec", "--sandbox", "read-only", "--ephemeral"]
    assert codex.argv[-4:] == ["-c", "model_reasoning_effort=high", "--skip-git-repo-check", "-"]
    assert codex.output == "file" and str(tmp_path / "answer") in codex.argv
    # a blank model leaves the choice to the agent; these CLIs need one, so the default is sent
    assert "--model" not in argv("claude").argv
    assert argv("cursor").argv[-2:] == ["--model", "auto"]
    assert argv("amp").argv[5:7] == ["--mode", "smart"]
    assert argv("opencode2", "a/b", "high").argv[1:4] == ["run", "--model", "a/b#high"]
    assert argv("opencode", "default").argv == ["opencode", "run", "--agent", "build"] + [
        "--format",
        "json",
    ]
    # the prompt travels as an argument for these, extra arguments go in front of it
    kimi = argv("kimi", args=["--verbose"])
    assert kimi.stdin is None and kimi.argv[:3] == ["kimi", "--prompt", "PROMPT"]
    muse = argv("muse", args=["--x"])
    assert muse.argv[-3:] == ["--x", "--", "PROMPT"]
    jcode = argv("jcode", "m1", args=["--y"])
    assert jcode.argv[-4:] == ["run", "--json", "--y", "PROMPT"] and "--tools=" in jcode.argv
    copilot = argv("copilot")
    assert copilot.argv[1:3] == ["--prompt", "PROMPT"] and "--deny-tool=shell" in copilot.argv
    omp = argv("omp")
    assert omp.argv[-1] == f"@{tmp_path / 'prompt.txt'}"
    assert (tmp_path / "prompt.txt").read_text() == "PROMPT"
    agy = argv("antigravity")
    assert json.loads(agy.stdin)["message"]["content"][0]["text"] == "PROMPT"
    assert argv("dsh").argv == ["dsh", "--profile", "headless", "-"]
    assert argv("pi", "x/y", "low").argv[-4:] == ["--model", "x/y", "--thinking", "low"]
    # the user's own --model replaces the generated one instead of repeating it
    replaced = argv("claude", "haiku", args=["--model", "opus", "--verbose"])
    assert replaced.argv.count("--model") == 1 and replaced.argv[-3:] == [
        "--model",
        "opus",
        "--verbose",
    ]
    assert argv("codex", "gpt-5.5", args=["-m", "other"]).argv.count("gpt-5.5") == 0
    assert set(generators.SPECS) == {
        "claude",
        "codex",
        "opencode",
        "opencode2",
        "pi",
        "omp",
        "amp",
        "cursor",
        "kimi",
        "muse",
        "dsh",
        "copilot",
        "antigravity",
        "jcode",
    }


def test_custom_command_takes_the_prompt_by_argument_or_stdin(tmp_path):
    def custom(command, args=()):
        choice = generators.Choice("custom", command=command, args=list(args))
        return generators.plan(choice, "the prompt", tmp_path)

    piped = custom("llm -m local --no-stream")
    assert piped.argv == ["llm", "-m", "local", "--no-stream"] and piped.stdin == "the prompt"
    placed = custom("FOO=1 BAR='a b' ollama run 'my model' {prompt}", ["--quiet"])
    assert placed.env == {"FOO": "1", "BAR": "a b"} and placed.stdin is None
    assert placed.argv == ["ollama", "run", "my model", "--quiet", "the prompt"]
    assert custom("tool --ask={prompt} --json").argv == ["tool", "--ask=the prompt", "--json"]
    for bad in ("A=1", "'open"):
        with pytest.raises(RpcError):
            custom(bad)


async def test_run_reads_each_output_shape_and_masks_failures(tmp_path):
    async def answer(agent, body, **choice):
        command = script(tmp_path / f"{agent}-bin", body)
        return await generators.run(
            generators.Choice(agent, command=command, **choice), "a prompt", str(tmp_path)
        )

    assert await answer("claude", "cat >/dev/null; echo '```\nfeat: add x\n```'") == "feat: add x"
    assert await answer("codex", 'cat >/dev/null; echo "- fix: y" > "$6"') == "fix: y"
    opencode = (
        'cat >/dev/null; echo \'{"type":"text","part":{"id":"a","text":"old"}}\';'
        ' echo \'{"type":"step_start"}\';'
        ' echo \'{"type":"text","part":{"id":"b","text":"chore: z"}}\''
    )
    assert await answer("opencode", opencode) == "chore: z"
    kimi = (
        'echo \'{"role":"assistant","content":"x","tool_calls":[{"type":"function","id":"1",'
        '"function":{"name":"n","arguments":"{}"}}]}\';'
        ' echo \'{"role":"tool","tool_call_id":"1","content":"r"}\';'
        ' echo \'{"role":"assistant","content":"docs: readme"}\''
    )
    assert await answer("kimi", kimi) == "docs: readme"
    agy = 'cat >/dev/null; echo \'{"event":"result","result":{"status":"SUCCESS","response":"test: t"}}\''
    assert await answer("antigravity", agy) == "test: t"
    assert await answer("jcode", 'echo \'{"text":"perf: faster"}\'') == "perf: faster"
    assert (
        await answer(
            "pi",
            "cat >/dev/null; printf 'Thinking...\\n<think>hm</think>\\nstyle: s\\n[Tokens] 3\\n'",
        )
        == "style: s"
    )
    custom = script(tmp_path / "mine", 'printf "plan</think>\\nrefactor: r\\n"')
    choice = generators.Choice("custom", command=f"{custom} {{prompt}}")
    assert await generators.run(choice, "p", str(tmp_path)) == "refactor: r"
    with pytest.raises(RpcError, match="Empty"):
        await answer("claude", "cat >/dev/null")
    with pytest.raises(RpcError) as error:
        await answer(
            "opencode",
            'cat >/dev/null; echo \'{"type":"error","error":{"message":"no key sk-ant-api03-SECRETSECRET"}}\'',
        )
    assert "SECRETSECRET" not in error.value.message
    with pytest.raises(RpcError) as error:
        await answer("claude", "cat >/dev/null; echo 'API_KEY=abcdef123456 rejected' >&2; exit 3")
    assert "status 3" in error.value.message and "abcdef123456" not in error.value.message
    with pytest.raises(RpcError, match="could not start"):
        await generators.run(
            generators.Choice("claude", command="/no/such/bin"), "p", str(tmp_path)
        )


def test_model_listings_parse_like_orca():
    assert [m.id for m in generators.parse_line_models("a/b\n\nnot a model\ngpt-5.4\n")] == [
        "a/b",
        "gpt-5.4",
    ]
    assert generators.parse_line_models("gpt-5.4\n")[0].thinking == generators.OPENAI
    pi = generators.parse_pi_models(
        "provider model context max thinking images\nanthropic claude-x 200k 8k yes yes\n"
        "local tiny 8k 2k no no\n"
    )
    assert [(m.id, bool(m.thinking)) for m in pi] == [
        ("anthropic/claude-x", True),
        ("local/tiny", False),
    ]
    cursor = generators.parse_cursor_models(
        "Available models\nauto - Auto (current, default)\ngpt-5 - GPT 5\n"
    )
    assert [(m.id, m.label, m.default) for m in cursor] == [
        ("auto", "Auto", True),
        ("gpt-5", "GPT 5", False),
    ]
    agy = generators.parse_antigravity_models(
        "id\tname\ngem-3\tGemini 3\nGemini 3 Pro (high)\nnoise line\n"
    )
    assert [m.id for m in agy] == ["gem-3", "Gemini 3 Pro (high)"]
    omp = generators.parse_omp_models(
        'log line\n{"models":[{"provider":"x","id":"m","name":"M"},{"selector":"y/z"}]}'
    )
    assert [(m.id, m.label) for m in omp] == [("x/m", "M"), ("y/z", "Y Z")]
    listing = json.dumps(
        {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "response": {
                    "models": [
                        {"value": "default", "resolvedModel": "claude-sonnet-5"},
                        {
                            "value": "sonnet",
                            "displayName": "Claude Sonnet 5",
                            "resolvedModel": "claude-sonnet-5",
                            "supportsEffort": True,
                            "supportedEffortLevels": ["low", "high", "weird"],
                        },
                        {"value": "old", "disabled": True},
                    ]
                },
            },
        }
    )
    (claude,) = generators.parse_claude_models("noise\n" + listing + "\n")
    assert (claude.id, claude.label, claude.thinking, claude.default) == (
        "sonnet",
        "Sonnet 5",
        ("low", "high"),
        True,
    )
    assert generators.label_from_id("claude-opus-4-5") == "Claude Opus 4.5"
    assert generators.label_from_id("gpt-5.4-mini") == "GPT 5.4 Mini"


CODEX_SERVER = """import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        print(json.dumps({"id": m["id"], "result": {}}), flush=True)
    elif m.get("method") == "model/list":
        if not m["params"].get("cursor"):
            page = {"data": [{"model": "gpt-a", "displayName": "GPT A", "isDefault": True,
                "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}]},
                {"model": "secret", "hidden": True}], "nextCursor": "2"}
        else:
            page = {"data": [{"id": "gpt-b"}]}
        print(json.dumps({"method": "noise"}), flush=True)
        print(json.dumps({"id": m["id"], "result": page}), flush=True)
"""


async def test_models_are_discovered_per_provider(tmp_path):
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    try:
        listing = json.dumps(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "response": {"models": [{"value": "fable", "displayName": "Fable 5"}]},
                },
            }
        )
        claude = script(tmp_path / "claude", f"grep -q list_models && echo '{listing}'")
        codex = script(tmp_path / "codex", CODEX_SERVER, python=True)
        opencode = script(tmp_path / "opencode", 'test "$1" = models && printf "p/one\\np/two\\n"')
        update_settings(
            d.paths,
            {
                "agent_cmd_overrides": {
                    "claude": claude,
                    "codex": codex,
                    "opencode": opencode,
                    "pi": "/no/pi",
                }
            },
        )

        async def models(agent, **more):
            return await d.invoke("workspace.assist", dict(action="models", agent=agent, **more))

        found = await models("claude")
        assert found["discovered"] and [m["id"] for m in found["models"]] == ["fable"]
        found = await models("codex", refresh=True)
        assert [(m["id"], m["thinking"], m["default"]) for m in found["models"]] == [
            ("gpt-a", ["low", "high"], True),
            ("gpt-b", [], False),
        ]
        found = await models("opencode")
        # "Config default" stays on top of what the CLI lists
        assert [m["id"] for m in found["models"]] == ["default", "p/one", "p/two"]
        missing = await models("pi")  # not installed: the built-in list stands, with the reason
        assert (
            not missing["discovered"]
            and missing["error"]
            and missing["models"][0]["id"] == "default"
        )
        static = await models("copilot")
        assert not static["dynamic"] and len(static["models"]) == 16
        with pytest.raises(RpcError):
            await models("nope")
        agents = (await d.invoke("workspace.assist", dict(action="agents")))["agents"]
        assert [a["id"] for a in agents][-1] == "custom" and len(agents) == 15
        assert next(a for a in agents if a["id"] == "amp")["naming_only"]
        with pytest.raises(RpcError):
            await d.invoke("workspace.assist", dict(action="agents"), caller="chat:x")
    finally:
        await d.service("workspace").shutdown()
        d.store.conn.close()


def test_branch_names_from_work():
    assert autorename.is_creature_name("Dolphin") or autorename.is_creature_name("dolphin-2")
    assert not autorename.is_creature_name("fix-login") and not autorename.is_creature_name("")
    assert autorename.slug("Fix the Login  Page, please! Now") == "fix-the-login-page"
    assert autorename.slug("한글만") == ""
    assert autorename.strip_prefix("maya-fix-login", "Maya") == "fix-login"
    assert autorename.strip_prefix("maya", "maya") == "" and autorename.strip_prefix("x", "") == "x"
    assert autorename.humanize("fix-login-page") == "Fix login page"
    prompt = autorename.build_prompt("Make login faster", "On it", custom="Use Korean romanization")
    assert (
        prompt.startswith("Use Korean romanization")
        and "User request:\nMake login faster" in prompt
    )
    assert "Agent's initial response:\nOn it" in prompt and "short git" not in prompt
    assert "Changes so far:" in autorename.build_prompt("a.py | 2", from_changes=True)


@pytest.fixture
async def named(tmp_path, monkeypatch):
    from pepo.orchestration.naming import MARINE_CREATURES

    isolate_git(tmp_path, monkeypatch)
    monkeypatch.delenv("PEPO_NO_AUTO_RENAME")  # on here: the generator is this test's script
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    repo = make_repo(tmp_path / "sample", files={"a": "hello\n"})
    run(repo, "config", "user.name", "Maya Kim")
    project = await d.invoke("project.add", {"path": str(repo)})
    creature = MARINE_CREATURES[0]
    agent = script(
        tmp_path / "namer", 'cat > "$0.prompt"; echo "maya-kim/Speed Up The Login Page Now"'
    )
    update_settings(d.paths, {"agent_cmd_overrides": {"claude": agent}, "default_agent": "claude"})

    async def make(name):
        wt = await d.invoke(
            "worktree.create", dict(project_id=project.id, name=name, run_setup=False)
        )
        return d.service("workspace").get_worktree(wt["id"])

    async def working(wt, prompt="Make the login page faster"):
        d.store.conn.execute(
            "INSERT OR REPLACE INTO agent_sessions(id,agent,mode,worktree_id,prompt,created_at)"
            " VALUES (?,?,?,?,?,1)",
            ("s" + wt.id, "claude", "terminal", wt.id, prompt),
        )
        d.publish(
            "agent.status", {"agent": {"id": "s" + wt.id, "worktree_id": wt.id, "state": "working"}}
        )
        renamer = d.service("workspace_actions").autorename
        if wt.id in renamer.running:
            await renamer.running[wt.id]
        return d.service("workspace").get_worktree(wt.id)

    yield NS(d=d, repo=repo, make=make, working=working, creature=creature, agent=agent)
    await d.service("workspace").shutdown()
    d.store.conn.close()


async def test_first_work_renames_only_a_creature_branch_never_a_pushed_one(named):
    n = named
    wt = await n.make(n.creature)
    assert wt.branch == f"Maya-Kim/{n.creature}" or wt.branch.endswith(n.creature)
    renamed = await n.working(wt)
    # the model echoed the prefix and wrote too many words: prefix once, four words
    assert renamed.branch.endswith("/speed-up-the-login") and renamed.name == "Speed up the login"
    assert renamed.branch.count("aya") == 1
    assert renamed.branch in run(n.repo, "branch", "--list", renamed.branch)
    assert "Make the login page faster" in Path(n.agent + ".prompt").read_text()
    assert [
        e for e in n.d.events_of("worktree.changed") if e["worktree"]["branch"] == renamed.branch
    ]
    # settled: a later prompt does not rename again
    assert (await n.working(renamed)).branch == renamed.branch
    # a second creature workspace gets a numbered name, not a clash
    second = await n.working(await n.make(n.creature))
    assert second.branch == renamed.branch + "-2"
    # a name somebody chose is never replaced
    chosen = await n.working(await n.make("billing-fix"))
    assert chosen.branch.endswith("billing-fix")
    # the setting turns it off
    update_settings(n.d.paths, {"auto_rename_branch": False})
    off = await n.make(n.creature)
    assert (await n.working(off)).branch == off.branch
    assert read_settings(n.d.paths).auto_rename_branch is False
    # and so does the environment switch test runs use
    update_settings(n.d.paths, {"auto_rename_branch": True})
    monkeypatch_env = __import__("os").environ
    monkeypatch_env["PEPO_NO_AUTO_RENAME"] = "1"
    try:
        held = await n.make(n.creature)
        assert (await n.working(held)).branch == held.branch
    finally:
        del monkeypatch_env["PEPO_NO_AUTO_RENAME"]


async def test_rename_branch_by_hand_and_pushed_branches(named, tmp_path):
    n = named
    wt = await n.make(n.creature)

    async def rename(**data):
        return await n.d.invoke(
            "workspace.source",
            dict(worktree_id=wt.id, action="rename_branch", data=data),
            client="tui",
        )

    done = await rename(name="hand picked")
    assert done["renamed"] and done["branch"] == "hand-picked" and done["previous"] == wt.branch
    assert n.d.service("workspace").get_worktree(wt.id).branch == "hand-picked"
    with pytest.raises(RpcError) as error:
        await rename(name="main")
    assert error.value.code == rpc.ErrorCode.CONFLICT
    # no name: the generator names it from the changes (no prompt was recorded)
    Path(wt.path, "a").write_text("changed\n")
    auto = await rename()
    assert auto["branch"].endswith("speed-up-the-login")
    assert "Changes so far:" in Path(n.agent + ".prompt").read_text()
    # published: the name stays, by hand with a reason and automatically without a word
    bare = tmp_path / "bare.git"
    run(tmp_path, "init", "--bare", str(bare))
    run(Path(wt.path), "remote", "add", "origin", str(bare))
    run(Path(wt.path), "push", "-u", "origin", "HEAD")
    with pytest.raises(RpcError, match="pushed"):
        await rename(name="too-late")
    pushed = await n.make(n.creature)
    run(Path(pushed.path), "push", "-u", "origin", "HEAD")
    assert (await n.working(pushed)).branch == pushed.branch


def test_antigravity_events_are_recovered_by_their_braces():
    """v2.14: orca's reader (antigravity-generation-stream.ts). agy's output is not always one
    event per line."""
    from pepo.workspace import antigravity_stream as agy

    spread = "\n".join(
        [
            "starting agy 1.5.9",
            "{not json at all}",
            '{"event": "progress", "text": "a } in a string {"}',
            "{",
            '  "event": "result",',
            '  "result": {',
            '    "status": "SUCCESS",',
            '    "response": "fix: handle {braces} in \\"quotes\\""',
            "  }",
            "}",
            "done",
        ]
    )
    assert agy.parse_output(spread) == 'fix: handle {braces} in "quotes"'
    assert (
        agy.parse_output(
            '\ufeff{"event":"result","result":{"status":"SUCCESS","response":"a"}}\r\n'
        )
        == "a"
    )
    # the last result wins; an earlier error does not undo a later success
    two = '{"event":"error","error":{"message":"retrying"}}\n{"event":"result","result":{"status":"SUCCESS","response":"b"}}'
    assert agy.parse_output(two) == "b"
    objects = agy.parse_json_objects(["{", '"a": 1', "}", "{ nope", '{"b": 2}'])
    assert objects == [{"a": 1}, {"b": 2}]
    # a line that ends inside a string cannot be part of an object: the search starts over
    assert agy.parse_json_objects(['{"a": "unterminated', '"}', '{"c": 3}']) == [{"c": 3}]

    def fails(stdout: str) -> str:
        with pytest.raises(agy.AntigravityOutputError) as ei:
            agy.parse_output(stdout)
        return str(ei.value)

    failed = '{"event":"result","result":{"status":"ERROR","error":{"detail":{"message":"quota exceeded"}}}}'
    assert fails(failed) == "quota exceeded"
    assert fails('{"event":"error","message":"auth failed"}') == "auth failed"
    assert (
        fails('{"event":"result","result":{"status":"SUCCESS","response":{"x":1}}}')
        == agy.INVALID_RESULT
    )
    assert fails('{"event":"result","result":"nope"}') == agy.INVALID_RESULT
    assert fails("plain words, no events") == agy.INVALID_EVENTS
    assert fails('{"event":"progress"}') == agy.NO_FINAL_RESULT
    assert fails("") == agy.NO_FINAL_RESULT
    assert agy.extract_error_text({"error": "", "message": {"detail": "deep"}}) == "deep"
    assert generators.parse_output("antigravity-stream-json", spread, Path("/nonexistent")) == (
        'fix: handle {braces} in "quotes"'
    )
    with pytest.raises(RpcError, match="quota exceeded"):
        generators.parse_output("antigravity-stream-json", failed, Path("/nonexistent"))

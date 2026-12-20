"""A stand-in for the agents whose status hook is a command in a config file: Antigravity (agy),
DeepSeek Harness (dsh), Kiro and jcode. It reads the file pepo's installer wrote, in that agent's
own format, finds the command for each event of one turn, and runs it the way the agent does: the
event's JSON on stdin through `sh -c`, or for jcode the JCODE_HOOK_* variables and a command split
into words. What each command prints is checked where the agent reads it as an answer.

    python hook_agent.py <agent>      (the config folders come from HOME and the agent's variables)
"""

import json
import os
import shlex
import subprocess
import sys
import time
import tomllib

agent = sys.argv[1]
home = os.environ["HOME"]
step = float(os.environ.get("HOST_STEP_MS", "150")) / 1000


def run(command, payload, env=None, argv=None):
    data = json.dumps(payload).encode()
    r = subprocess.run(
        argv or ["/bin/sh", "-c", command], input=data, capture_output=True, env=env or os.environ
    )
    time.sleep(step)
    return r.stdout.decode()


def fail(message):
    print("STANDIN FAILED:", message, flush=True)
    sys.exit(4)


if agent == "antigravity":
    bundle = json.load(open(os.path.join(home, ".gemini", "config", "hooks.json")))["pepo-status"]

    def agy(event, payload):
        entry = bundle[event][-1]
        hook = entry["hooks"][0] if "hooks" in entry else entry
        # agy's ACP host splits the command into argv; the first word must be a program
        argv = shlex.split(hook["command"])
        if argv[0] != "/bin/sh":
            fail(f"{event}: not runnable as argv: {argv[0]}")
        return run(None, payload, argv=argv)

    conv = "11111111-2222-3333-4444-555555555555"
    base = {"conversationId": conv, "transcriptPath": "/tmp/agy/t.jsonl"}
    if agy("PreInvocation", {**base, "lastUserInput": "plan the release"}).strip() != "{}":
        fail("PreInvocation must print {}")
    if (
        agy(
            "PreToolUse",
            {
                **base,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}},
                "stepIdx": 1,
            },
        )
        != ""
    ):
        fail("PreToolUse must print nothing")
    agy(
        "PostToolUse",
        {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, "stepIdx": 1},
    )
    # a child conversation reports on the same terminal
    agy("PreInvocation", {"conversationId": "child-conv", "parentConversationId": conv})
    agy("Stop", {"conversationId": "child-conv", "parentConversationId": conv, "fullyIdle": True})
    # between tools the lead's Stop says it is not idle yet
    agy("Stop", {**base, "fullyIdle": False})
    if json.loads(
        agy(
            "Stop",
            {
                **base,
                "fullyIdle": True,
                "terminationReason": os.environ.get("AGY_END", "DONE"),
                "last_assistant_message": "Planned.",
            },
        )
    ) != {"decision": ""}:
        fail('Stop must print {"decision":""}')
    # the idle title report after /resume
    settings = json.load(open(os.path.join(home, ".gemini", "antigravity-cli", "settings.json")))
    title = shlex.split(settings["title"]["command"])
    other = "99999999-2222-3333-4444-555555555555"
    out = run(None, {"agent_state": "idle", "conversation_id": other}, argv=title)
    if out != "":
        fail("the title command must print nothing")
elif agent == "dsh":
    text = open(
        os.path.join(os.environ.get("DSH_HOME") or os.path.join(home, ".dsh"), "cordis.patch.yml")
    ).read()
    import yaml

    rows = yaml.safe_load(text)
    row = next(
        r for entry in rows for r in entry.get("insert", []) if r["id"] == "pepo-agent-hooks"
    )
    if row["name"] != "@deepseek-ai/dsh-hooks-claude-code":
        fail("the block must load DSH's Claude-hooks package")
    hooks = json.load(open(row["config"]["configPath"]))["hooks"]

    def dsh(event, payload):
        return run(hooks[event][0]["hooks"][0]["command"], {"hook_event_name": event, **payload})

    dsh("SessionStart", {"session_id": "lead"})
    dsh("UserPromptSubmit", {"session_id": "lead", "prompt": "port the parser"})
    dsh(
        "PreToolUse", {"session_id": "lead", "tool_name": "bash", "tool_input": {"command": "make"}}
    )
    dsh("SubagentStart", {"session_id": "lead", "agent_id": "kid"})
    dsh("UserPromptSubmit", {"session_id": "kid", "prompt": "child work"})
    dsh("Stop", {"session_id": "kid"})
    dsh("SubagentStop", {"session_id": "lead", "agent_id": "kid"})
    dsh("PostToolUse", {"session_id": "lead", "tool_name": "bash"})
    dsh("Stop", {"session_id": "lead", "last_assistant_message": "Ported."})
elif agent == "kiro":
    base = os.environ.get("KIRO_HOME") or os.path.join(home, ".kiro")
    doc = json.load(open(os.path.join(base, "hooks", "pepo-agent-status.json")))
    if doc["version"] != "v1":
        fail("a V3 hooks file is version v1")
    by = {h["trigger"]: h for h in doc["hooks"]}

    def kiro(trigger, payload):
        h = by[trigger]
        if h["action"]["type"] != "command":
            fail("the action must be a command")
        return run(h["action"]["command"], {"hook_event_name": trigger, **payload})

    kiro("SessionStart", {})
    kiro("UserPromptSubmit", {"prompt": "write the changelog"})
    kiro("PreToolUse", {"tool_name": "fs_write", "tool_input": {"path": "CHANGELOG.md"}})
    kiro("PostToolUse", {"tool_name": "fs_write"})
    kiro("Stop", {"assistant_response": "Changelog written."})
    # V2: the same turn through an agent file's hooks, as kiro-cli 2.x runs them
    agent_file = os.path.join(base, "agents", "reviewer.json")
    if os.path.exists(agent_file):
        v2 = json.load(open(agent_file))["hooks"]
        run(
            v2["userPromptSubmit"][-1]["command"],
            {"hook_event_name": "userPromptSubmit", "prompt": "again"},
        )
        run(
            v2["stop"][-1]["command"],
            {"hook_event_name": "stop", "assistant_response": "Done again."},
        )
elif agent == "jcode":
    base = os.environ.get("JCODE_HOME") or os.path.join(home, ".jcode")
    table = tomllib.load(open(os.path.join(base, "config.toml"), "rb"))["hooks"]

    def jcode(event, payload, stdin=None):
        commands = table[event] if isinstance(table[event], list) else [table[event]]
        for command in commands:
            argv = shlex.split(command)  # jcode splits the command into words and runs it
            if not os.access(argv[0], os.X_OK):
                continue  # the person's own gate in this test is not a real program
            env = {
                **os.environ,
                "JCODE_HOOK_EVENT": event,
                "JCODE_HOOK_SESSION_ID": "jc-1",
                "JCODE_HOOK_CWD": os.getcwd(),
                "JCODE_HOOK_PAYLOAD": json.dumps(payload),
            }
            subprocess.run(argv, input=(stdin or "").encode(), env=env, capture_output=True)
        time.sleep(step)

    jcode("session_start", {})
    jcode("turn_start", {"prompt": "bump the version", "model": "jm-1"})
    jcode(
        "pre_tool",
        {"tool_name": "bash", "tool_input": json.dumps({"command": "make bump"})},
        stdin="x" * 100000,
    )
    time.sleep(0.5)  # the pre_tool report is sent in the background
    jcode("post_tool", {"tool_name": "bash", "status": "ok"})
    if os.environ.get("JCODE_END") == "error":
        jcode("turn_end", {"status": "error", "error": "provider overloaded"})
    else:
        jcode("turn_end", {"status": "ok", "last_assistant_text": "Bumped."})
else:
    fail(f"unknown agent {agent}")
time.sleep(1.5)
print("host done", flush=True)
time.sleep(30)

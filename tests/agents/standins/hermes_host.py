"""A stand-in for Hermes Agent: it loads the plugins its config.yaml enables from
$HERMES_HOME/plugins/<name> (plugin.yaml + __init__.py with register(ctx)), as Hermes does, and
calls the hooks of one turn with the keyword arguments Hermes passes."""

import importlib.util
import os
import sys
import time

import yaml

home = os.environ["HERMES_HOME"]
config = yaml.safe_load(open(os.path.join(home, "config.yaml"))) or {}
enabled = (config.get("plugins") or {}).get("enabled") or []
hooks: dict[str, list] = {}


class Ctx:
    def register_hook(self, name, fn):
        hooks.setdefault(name, []).append(fn)


for name in enabled:
    folder = os.path.join(home, "plugins", name)
    manifest = yaml.safe_load(open(os.path.join(folder, "plugin.yaml")))
    spec = importlib.util.spec_from_file_location(
        f"hermes_plugin_{name.replace('-', '_')}", os.path.join(folder, "__init__.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.register(Ctx())
    missing = [h for h in manifest["provides_hooks"] if h not in hooks]
    if missing:
        print("plugin did not register", missing)
        sys.exit(4)


def fire(name, **kwargs):
    for fn in hooks.get(name, []):
        fn(**kwargs)
    time.sleep(float(os.environ.get("HOST_STEP_MS", "150")) / 1000)


sid = "hermes-s1"
fire("on_session_start", session_id=sid, model="m", platform="cli")
fire(
    "pre_llm_call",
    session_id=sid,
    user_message="tidy the notes",
    is_first_turn=True,
    platform="cli",
)
fire(
    "pre_tool_call",
    session_id=sid,
    tool_name="terminal",
    args={"command": "ls"},
    task_id="t",
    tool_call_id="c1",
)
fire(
    "post_tool_call",
    session_id=sid,
    tool_name="terminal",
    args={"command": "ls"},
    result="a b",
    duration_ms=3,
)
if os.environ.get("HERMES_HOST_APPROVAL") == "1":
    fire(
        "pre_approval_request",
        command="rm -rf notes",
        description="delete",
        surface="cli",
        session_key=sid,
    )
    time.sleep(float(os.environ.get("HOST_HOLD_MS", "1500")) / 1000)
    fire(
        "post_approval_response",
        command="rm -rf notes",
        description="delete",
        surface="cli",
        choice="once",
    )
# a delegated child's turn must not end the lead's
fire("pre_llm_call", session_id="child-1", user_message="sub task", platform="subagent")
fire("post_llm_call", session_id="child-1", assistant_response="sub done", platform="subagent")
fire(
    "post_llm_call",
    session_id=sid,
    user_message="tidy the notes",
    assistant_response="Tidied.",
    platform="cli",
)
# Hermes's memory review fires tool hooks after the turn ended
fire("pre_tool_call", session_id=sid, tool_name="memory", args={})
time.sleep(1.5)
print("host done", flush=True)
time.sleep(30)

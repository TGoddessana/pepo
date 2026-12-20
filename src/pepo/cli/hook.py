"""`pepo hook <agent> [<Event>]`: forward one agent hook event to the daemon (hook.ingest).

v2.12 (docs/10 section 4): every agent with status hooks reports through here, not only Claude.
`<Event>` names the event for an agent whose own payload does not (it never replaces a name the
payload has). For an agent other than Claude nothing is ever printed (its stdout may be read as an
answer), and outside a pepo terminal (no PEPO_AGENT_SESSION_ID and no PEPO_TERMINAL_ID) the event
is dropped at once: a hook kept in an agent's own config must do nothing when the person runs that
agent by hand. What follows is the Claude contract it started with.


Claude runs this for every hook event and waits for it, so it must be fast and must never fail
the agent: stdlib only, one socket round trip (hello + hook.ingest pipelined), exit 0 on any
error with a line in $PEPO_HOME/logs/hook.log. The daemon injects it as
`<python> -m pepo.cli.hook claude` (pepo.agents.hooks), which skips the `pepo` entry point.

The terminal identity comes from the PTY env (PEPO_TERMINAL_ID, PEPO_AGENT_SESSION_ID), not from
hook arguments (P0 S4 decision 3). The response is awaited (2 s max) so events stay in order.

One event waits longer: a PermissionRequest of a supervised worker, until pepo has an answer
(pepo.orchestration.approval_holds; every other agent's gets its reply at once). The answer is
printed to stdout, where Claude reads it; nothing is ever printed otherwise, and Claude's own dialog
is up meanwhile, so a hook that gives up leaves the prompt to the terminal. A daemon that is dead or
does not answer the hello within 2 s is not waited for.

Terminals outlive the daemon (pepo.pty.host), so a hook can fire while no daemon runs. Then the
event goes to $PEPO_HOME/run/hook-spool/ and the next daemon applies it on start
(AgentManager.ingest_spool), so the agent's status is right after a restart.
"""

from __future__ import annotations

import sys

TIMEOUT_S = 2.0
# orca's curl --max-time for a held PermissionRequest (tmp/orca/src/main/agent-hooks/server/
# claude-permission-hook-hold.ts:8): past the daemon's 122 s, inside the hook's own 130 s
HOLD_TIMEOUT_S = 126.0
SPOOL_DIR = "hook-spool"  # pepo.agents.service.HOOK_SPOOL_DIR
SPOOL_MAX_FILES = 2000


def _home() -> str:
    import os

    home = os.environ.get("PEPO_HOME") or os.path.join(os.path.expanduser("~"), ".pepo")
    return os.path.expanduser(home)


def _socket_path() -> str:
    import os

    return os.environ.get("PEPO_SOCKET") or os.path.join(_home(), "run", "pepo.sock")


def _log(msg: str) -> None:
    try:
        import os
        import time

        d = os.path.join(_home(), "logs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "hook.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except Exception:
        pass


# Sources whose payload is Claude's own: the answer to a held PermissionRequest is printed for
# them, and their events are sent wherever they fire (pepo.agents.hook_events.VERBATIM).
CLAUDE_SOURCES = ("claude", "fake")
# v2.14: agents whose PermissionRequest hook reads an answer in Claude's shape from stdout
# (pepo.agents.hook_specs.HOOK_ANSWERS; kept here as a literal so the hook imports nothing)
ANSWERED_SOURCES = ("claude", "fake", "codex", "fake-codex")
EVENT_KEYS = ("hook_event_name", "hookEventName", "hook_type", "hookType", "event", "type")
# v2.14: agents whose payload does not name the event, or uses those keys for something else: the
# event given on the command line is the one (jcode's JCODE_HOOK_EVENT, agy's per-event command,
# kiro's and dsh's per-event commands)
ARGV_NAMED = ("jcode", "antigravity", "kiro", "dsh")


def parse_event(source: str, raw: bytes, event_name: str | None = None) -> dict:
    """The payload as a JSON object with hook_event_name set. Some agents send no stdin, or name
    the event under another key (copilot-tool-fields.ts:44-46), or not at all (then `<Event>`)."""
    import json

    try:
        event = json.loads(raw) if raw and raw.strip() else {}
    except ValueError:
        if source in CLAUDE_SOURCES:
            raise
        event = {"raw": raw.decode(errors="replace")[:4000]}
    if not isinstance(event, dict):
        if source in CLAUDE_SOURCES:
            raise ValueError("hook payload is not a JSON object")
        event = {"value": event}
    if event_name and source in ARGV_NAMED:
        event["hook_event_name"] = event_name
    if not event.get("hook_event_name"):
        named = next((event[k] for k in EVENT_KEYS if isinstance(event.get(k), str)), None)
        if named or event_name:
            event["hook_event_name"] = named or event_name
    if source not in CLAUDE_SOURCES:
        import os

        # v2.14: an agent that gives its hook the session and folder in its environment, not in
        # the payload (jcode: JCODE_HOOK_SESSION_ID, JCODE_HOOK_CWD; pepo's script passes them on)
        for key, var in (("session_id", "PEPO_HOOK_SESSION_ID"), ("cwd", "PEPO_HOOK_CWD")):
            if not event.get(key) and os.environ.get(var):
                event[key] = os.environ[var]
    return event


def in_pepo_terminal() -> bool:
    import os

    return bool(os.environ.get("PEPO_AGENT_SESSION_ID") or os.environ.get("PEPO_TERMINAL_ID"))


def send_hook(source: str, raw: bytes, event_name: str | None = None) -> dict | None:
    """Send one event; returns the daemon's HookIngestResult, None when no daemon took it."""
    import json
    import os
    import socket

    event = parse_event(source, raw, event_name)
    hello: dict = {"client": "hook"}
    if os.environ.get("PEPO_CALLER"):
        hello["caller"] = os.environ["PEPO_CALLER"]
        hello["token"] = os.environ.get("PEPO_CALLER_TOKEN")
    params: dict = {"source": source, "event": event}
    if os.environ.get("PEPO_TERMINAL_ID"):
        params["terminal_id"] = os.environ["PEPO_TERMINAL_ID"]
    if os.environ.get("PEPO_AGENT_SESSION_ID"):
        params["agent_session_id"] = os.environ["PEPO_AGENT_SESSION_ID"]
    reqs = (
        {"jsonrpc": "2.0", "id": 1, "method": "system.hello", "params": hello},
        {"jsonrpc": "2.0", "id": 2, "method": "hook.ingest", "params": params},
    )
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT_S)
    try:
        try:
            s.connect(_socket_path())
        except (FileNotFoundError, ConnectionRefusedError):
            _spool(hello, params)  # no daemon right now: the next one applies it
            return None
        s.sendall(b"".join(json.dumps(r).encode() + b"\n" for r in reqs))
        buf = b""
        while True:
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    raise ConnectionError("daemon closed the connection")
                buf += chunk
            line, _, buf = buf.partition(b"\n")
            msg = json.loads(line)
            if msg.get("id") != 2:
                if event.get("hook_event_name") == "PermissionRequest":
                    s.settimeout(HOLD_TIMEOUT_S)  # the daemon is alive: it may hold this one
                continue
            if "error" in msg:
                raise RuntimeError(f"hook.ingest: {msg['error'].get('message')}")
            return msg.get("result") or {}
    finally:
        s.close()


def _spool(hello: dict, params: dict) -> None:
    import json
    import os
    import time

    d = os.path.join(_home(), "run", SPOOL_DIR)
    os.makedirs(d, mode=0o700, exist_ok=True)
    if len(os.listdir(d)) >= SPOOL_MAX_FILES:
        raise RuntimeError("daemon unreachable and the hook spool is full")
    name = f"{time.time_ns():020d}-{os.getpid()}"
    tmp = os.path.join(d, name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"caller": hello.get("caller"), "token": hello.get("token"), "params": params}, f)
    os.replace(tmp, os.path.join(d, name + ".json"))
    _log(f"{params.get('source')}: daemon unreachable, spooled {name}")


def run(source: str, event_name: str | None = None) -> int:
    try:
        if source not in CLAUDE_SOURCES and not in_pepo_terminal():
            return 0  # not an agent pepo started: none of pepo's business
        raw = b"" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.buffer.read()
        response = (send_hook(source, raw, event_name) or {}).get("response")
        if response and source in ANSWERED_SOURCES:
            import json

            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    except Exception as e:  # never block or fail the agent
        _log(f"{source}: {type(e).__name__}: {e}")
    return 0


def register(subparsers) -> None:
    p = subparsers.add_parser("hook", help="forward an agent hook event to the daemon (internal)")
    p.add_argument("source", help="agent whose hook payload is on stdin (claude, codex, ...)")
    p.add_argument("event", nargs="?", help="the event, for an agent whose payload has no name")
    p.set_defaults(func=lambda a: run(a.source, a.event))


if __name__ == "__main__":
    sys.exit(
        run(
            sys.argv[1] if len(sys.argv) > 1 else "claude",
            sys.argv[2] if len(sys.argv) > 2 else None,
        )
    )

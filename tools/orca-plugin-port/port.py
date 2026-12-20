#!/usr/bin/env python3
"""Rebuild pepo's in-agent status plugins from orca's sources (docs/10-p5.html section 4).

    python3 tools/orca-plugin-port/port.py [<orca checkout>]     # default: tmp/orca

orca builds each plugin's source in code (string arrays in src/main/amp, hermes, opencode, pi).
This tool runs those functions under Node (render.mjs), then changes only what must differ in pepo:

- names: ORCA_* -> PEPO_*, orca -> pepo, so nothing collides with an orca on the same computer;
- identity: orca's pane key and launch token become pepo's terminal id and agent session id;
- transport: orca posts to a loopback HTTP listener; pepo's daemon listens on a Unix socket, so the
  one `fetch` call goes to pepoHookFetch (transport.js), which speaks hook.ingest over the socket;
- Hermes: the HTTP post becomes the same socket call, and orca's per-chat tool environment (for its
  shared Hermes gateway) is left out, since pepo starts one `hermes acp` per chat.

The results are committed under src/pepo/agents/plugin_assets and listed in THIRD_PARTY_NOTICES.md.
Rerun after moving the orca pin. Needs Node 23.6 or newer (it runs TypeScript directly).
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
ASSETS = REPO / "src" / "pepo" / "agents" / "plugin_assets"
PIN = "19f0a42"

HEADER = (
    "Managed by pepo. Do not edit; changes may be overwritten.\n"
    "Ported from stablyai/orca @ {pin} ({source}), MIT License, Copyright (c) Stably AI.\n"
    "Changed for pepo: names, and the hook transport (a Unix socket instead of loopback HTTP).\n"
    "See THIRD_PARTY_NOTICES.md in the pepo repository."
)


def rename(text: str) -> str:
    text = text.replace("ORCA_", "PEPO_")
    text = re.sub(r"Orca(?=[A-Z])", "Pepo", text)
    text = re.sub(r"orca(?=[A-Z])", "pepo", text)
    text = text.replace("Orca", "pepo").replace("orca", "pepo").replace("ORCA", "PEPO")
    # what identifies the terminal and the launch in pepo (pepo.contracts.paths)
    text = text.replace("PEPO_PANE_KEY", "PEPO_TERMINAL_ID")
    text = text.replace("PEPO_AGENT_LAUNCH_TOKEN", "PEPO_AGENT_SESSION_ID")
    return text


def comment(source: str, prefix: str = "// ") -> str:
    return "".join(
        f"{prefix}{line}\n" for line in HEADER.format(pin=PIN, source=source).split("\n")
    )


COORDS_JS = """function resolveHookCoords() {
  // pepo: the daemon's socket never moves while a terminal lives, so there is no endpoint file to
  // re-read. Outside a pepo terminal there is nothing to report to.
  const inside = Boolean(process.env.PEPO_TERMINAL_ID || process.env.PEPO_AGENT_SESSION_ID);
  return { port: inside ? "pepo" : "", token: inside ? "pepo" : "", env: "", version: "1", openCodeTui: "1" };
}
"""


def replace_function(text: str, start: str, body: str) -> str:
    """Replace one top-level function (from `start` to its closing brace in column 0)."""
    i = text.index(start)
    j = text.index("\n}\n", i) + 3
    return text[:i] + body + text[j:]


def port_js(text: str, source: str, *, typed: bool) -> str:
    text = rename(text)
    start = "function resolveHookCoords()"
    coords = COORDS_JS
    if typed:
        coords = coords.replace(
            "function resolveHookCoords() {", "function resolveHookCoords(): any {"
        )
    text = replace_function(text, start, coords)
    count = len(re.findall(r"(?<![A-Za-z.])fetch\(", text))
    if count != 1:
        raise SystemExit(f"{source}: expected one fetch call, found {count}")
    text = re.sub(r"(?<![A-Za-z.])fetch\(", "pepoHookFetch(", text)
    transport = (HERE / "transport.js").read_text()
    if typed:
        transport = transport.replace("(url, init)", "(url: any, init: any): Promise<any>")
        transport = transport.replace("(resolve) =>", "(resolve: any) =>")
        transport = transport.replace("(ok) =>", "(ok: any) =>")
        transport = transport.replace("(chunk) =>", "(chunk: any) =>")
        transport = transport.replace("const hello = {", "const hello: any = {")
        transport = transport.replace("const params = {", "const params: any = {")
    return comment(source) + "\n" + transport + "\n" + text


def port_amp(text: str) -> str:
    # the import lines must stay first in the module
    text = port_js(text, "src/main/amp/agent-status-plugin-source.ts", typed=True)
    lines = text.split("\n")
    imports = [ln for ln in lines if ln.startswith("import ")]
    rest = [ln for ln in lines if not ln.startswith("import ")]
    return "\n".join([*imports, *rest])


HERMES_TRANSPORT = """def _pane_env() -> Optional[dict[str, str]]:
    if bound_client_env is None:
        return dict(os.environ)
    # The shared gateway's os.environ is whichever terminal started it; unbound events have no proven terminal.
    client_env = bound_client_env()
    if client_env is None:
        return None
    return dict(client_env)


def _socket_path(env: dict[str, str]) -> str:
    home = env.get("PEPO_HOME") or os.path.join(os.path.expanduser("~"), ".pepo")
    return env.get("PEPO_SOCKET") or os.path.join(os.path.expanduser(home), "run", "pepo.sock")


def _post_to_pepo(payload: dict[str, Any]) -> None:
    # pepo: one hook.ingest over the daemon's Unix socket (the same call `pepo hook` makes).
    env = _pane_env()
    if env is None:
        return
    terminal = env.get("PEPO_TERMINAL_ID", "")
    session = env.get("PEPO_AGENT_SESSION_ID", "")
    if not terminal and not session:
        return
    hello: dict[str, Any] = {"client": "hook"}
    if env.get("PEPO_CALLER"):
        hello["caller"] = env["PEPO_CALLER"]
        hello["token"] = env.get("PEPO_CALLER_TOKEN")
    params: dict[str, Any] = {"source": "hermes", "event": payload}
    if terminal:
        params["terminal_id"] = terminal
    if session:
        params["agent_session_id"] = session
    data = b"".join(
        json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\\n"
        for message in (
            {"jsonrpc": "2.0", "id": 1, "method": "system.hello", "params": hello},
            {"jsonrpc": "2.0", "id": 2, "method": "hook.ingest", "params": params},
        )
    )
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(0.75)
        try:
            sock.connect(_socket_path(env))
            sock.sendall(data)
            buffer = b""
            while buffer.count(b"\\n") < 2:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buffer += chunk
        finally:
            sock.close()
    except OSError:
        return


"""


def port_hermes_init(text: str) -> str:
    text = rename(text)
    text = text.replace("import urllib.error\nimport urllib.request\n", "import socket\n")
    i, j = text.index("def _pane_env()"), text.index("def _payload_for_event(")
    text = text[:i] + HERMES_TRANSPORT + text[j:]
    i, j = text.index("def _published_env("), text.index("def _make_hook(")
    text = text[:i] + text[j:]
    i = text.index("def register(ctx: Any) -> None:")
    text = text[:i] + (
        "def register(ctx: Any) -> None:\n"
        "    for event_name in EVENTS:\n"
        "        ctx.register_hook(event_name, _make_hook(event_name))\n"
    )
    # the per-chat tool environment of orca's shared gateway is not ported: drop its constants
    keep = []
    skipping = False
    for line in text.split("\n"):
        if line.startswith(
            (
                "# Why: the gateway runs every chat",
                "# <home>/plugins/",
                "# Why: under `plugins.isolation",
            )
        ):
            skipping = True
        if skipping and line.startswith(("# Why: hook args/results", "MAX_JSONABLE_DEPTH")):
            skipping = False
        if not skipping:
            keep.append(line)
    text = "\n".join(keep)
    text = text.replace("import re\n", "")
    text = re.sub(
        r"\ntry:\n    from gateway\.session_context import _bound_session_value\nexcept ImportError:\n    _bound_session_value = None\n",
        "\n",
        text,
    )
    first, rest = text.split("\n", 1)
    assert first.startswith("# Managed by pepo"), first
    return comment("src/main/hermes/hermes-managed-plugin-source.ts", "# ") + rest


def port_hermes_manifest(text: str) -> str:
    text = rename(text)
    text = text.replace(
        "Reports Hermes Agent lifecycle events to pepo and runs each pepo chat's tools as that chat.",
        "Reports Hermes Agent lifecycle events to pepo.",
    )
    first, rest = text.split("\n", 1)
    assert first.startswith("# Managed by pepo"), first
    return comment("src/main/hermes/hermes-managed-plugin-source.ts", "# ") + rest


def main() -> int:
    orca = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "tmp" / "orca"
    if not (orca / "src" / "main").is_dir():
        raise SystemExit(f"no orca checkout at {orca}")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [
                "node",
                "--no-warnings",
                "--import",
                str(HERE / "register.mjs"),
                str(HERE / "render.mjs"),
                str(orca),
                tmp,
            ],
            check=True,
            cwd=HERE,
        )
        out = Path(tmp)
        files = {
            "amp/pepo-agent-status.ts": port_amp((out / "amp.ts").read_text()),
            "hermes/plugin.yaml": port_hermes_manifest((out / "hermes-plugin.yaml").read_text()),
            "hermes/init.py.txt": port_hermes_init((out / "hermes-init.py").read_text()),
        }
        oc = "src/main/opencode/status-hooks/plugin-source/status-plugin-module-source.ts"
        for agent, name in (
            ("opencode", "pepo-opencode-status.js"),
            ("opencode2", "pepo-opencode2-status.js"),
            ("mimo-code", "pepo-mimocode-status.js"),
        ):
            files[f"{agent}/{name}"] = port_js((out / f"{agent}.js").read_text(), oc, typed=False)
        pi = "src/main/pi/managed-extensions/agent-status/agent-status-extension-source.ts"
        for kind in ("pi", "omp", "prime-agent"):
            text = port_js((out / f"pi-{kind}.ts").read_text(), pi, typed=True)
            # titlebar-extension-service.ts:21,56: the marker that says the file is pepo's
            files[f"{kind}/pepo-agent-status.ts"] = "// @pepo-managed-pi-extension\n" + text
    for rel, text in files.items():
        path = ASSETS / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        print(f"{rel}  {len(text.splitlines())} lines")
    return 0


if __name__ == "__main__":
    sys.exit(main())

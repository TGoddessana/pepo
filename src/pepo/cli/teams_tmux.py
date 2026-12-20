"""The `tmux` Claude Code Agent Teams talks to inside pepo: `python -m pepo.cli.teams_tmux <tmux
args>` hands one tmux command to the daemon (agent.teams.tmux) and prints its answer
(pepo.agents.teams, docs/10-p5.html section 3).

It is started by the stand-in script pepo puts first on the lead's PATH, never by a person. Like
`pepo hook` it is stdlib only and makes one socket round trip. Which team and which pane come from
the environment the team's tabs start with (PEPO_AGENT_TEAMS_TEAM_ID, PEPO_AGENT_TEAMS_TOKEN,
TMUX_PANE). Outside a team it fails the way a missing tmux server does, so nothing mistakes it for
a real tmux.

orca: `orca agent-teams-tmux` (tmp/orca/src/main/runtime/terminal/launch/
claude-agent-teams-shim-env.ts:142-156, the request in agent-teams/claude-agent-teams-types.ts:1-14).
"""

from __future__ import annotations

import sys

TIMEOUT_S = 30.0  # split-window starts a terminal; kill-pane waits for one to stop


def _socket_path() -> str:
    import os

    home = os.environ.get("PEPO_HOME") or os.path.join(os.path.expanduser("~"), ".pepo")
    return os.environ.get("PEPO_SOCKET") or os.path.join(
        os.path.expanduser(home), "run", "pepo.sock"
    )


def request(argv: list[str]) -> dict:
    import json
    import os
    import socket

    team = os.environ.get("PEPO_AGENT_TEAMS_TEAM_ID") or ""
    token = os.environ.get("PEPO_AGENT_TEAMS_TOKEN") or ""
    if not team or not token:
        return {"ok": False, "stdout": "", "stderr": "tmux: no agent team here\n", "exit_code": 1}
    hello: dict = {"client": "agent-teams-tmux"}
    if os.environ.get("PEPO_CALLER"):
        hello["caller"] = os.environ["PEPO_CALLER"]
        hello["token"] = os.environ.get("PEPO_CALLER_TOKEN")
    params = {
        "team_id": team,
        "token": token,
        "env_pane": os.environ.get("TMUX_PANE") or "",
        "argv": argv,
    }
    reqs = (
        {"jsonrpc": "2.0", "id": 1, "method": "system.hello", "params": hello},
        {"jsonrpc": "2.0", "id": 2, "method": "agent.teams.tmux", "params": params},
    )
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT_S)
    try:
        s.connect(_socket_path())
        s.sendall(b"".join(json.dumps(r).encode() + b"\n" for r in reqs))
        buf = b""
        while True:
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    raise ConnectionError("pepo closed the connection")
                buf += chunk
            line, _, buf = buf.partition(b"\n")
            msg = json.loads(line)
            if msg.get("id") != 2:
                if "error" in msg:  # the hello was refused
                    raise RuntimeError(msg["error"].get("message") or "refused")
                continue
            if "error" in msg:
                raise RuntimeError(msg["error"].get("message") or "failed")
            return msg.get("result") or {}
    finally:
        s.close()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        res = request(argv)
    except Exception as e:
        sys.stderr.write(f"tmux: {e}\n")
        return 1
    sys.stdout.write(res.get("stdout") or "")
    sys.stderr.write(res.get("stderr") or "")
    sys.stdout.flush()
    return int(res.get("exit_code") or 0)


if __name__ == "__main__":
    sys.exit(main())

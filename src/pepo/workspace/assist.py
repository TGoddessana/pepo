"""Read-only text generation and explicit delivery to live agents of a single worktree."""

from __future__ import annotations

import asyncio

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.settings import read_settings


def targets(cc, wt) -> list[dict]:
    return [
        dict(row)
        for row in cc.daemon.store.conn.execute(
            """SELECT id, agent, mode FROM agent_sessions
        WHERE worktree_id=? AND ended_at IS NULL ORDER BY created_at DESC""",
            (wt.id,),
        )
    ]


async def send(cc, wt, agent_id: str, text: str) -> None:
    row = cc.daemon.store.conn.execute(
        """SELECT * FROM agent_sessions WHERE id=? AND worktree_id=? AND ended_at IS NULL""",
        (agent_id, wt.id),
    ).fetchone()
    if not row:
        raise RpcError(ErrorCode.NOT_FOUND, "Agent is no longer available in this workspace")
    if row["mode"] == "chat":
        await cc.daemon.service("chat").send(row["chat_session_id"], text, "owner")
    else:
        # A repository can contain terminal controls, including an end-paste marker.
        clean = "".join(c for c in text if c.isprintable() or c in "\n\t")
        pty = cc.daemon.service("pty")
        await pty.send(row["terminal_id"], b"\x1b[200~" + clean.encode() + b"\x1b[201~")
        await asyncio.sleep(0.1)
        await pty.send(row["terminal_id"], b"\r")


async def generate(cc, wt, prompt: str, operation: str = "commit") -> str:
    """One answer from the generator chosen for this kind of text (workspace/generators.py)."""
    from . import generators

    settings = read_settings(cc.daemon.paths)
    choice = generators.resolve(settings, operation)
    return await generators.run(choice, prompt, wt.path, account_env_of(cc.daemon, choice.agent))


def account_env_of(daemon, agent: str) -> dict[str, str] | None:
    """The selected AI provider account's folder for a generation agent (docs/11 section 4), so a
    commit message is written on the same account as the agents (orca: prepareForClaudeLaunch /
    prepareForCodexLaunch in text-generation/execution/commit-message-agent-environment.ts)."""
    from pepo.accounts.service import account_env

    return account_env(daemon, agent, None)

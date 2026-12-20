"""Moving an orchestration worker to another AI provider account (round 2, docs/11 "계정").

A worker's agent is reopened on the account new launches get, in its own conversation, and its
Dispatch, its mail and its place under its coordinator follow it. The order matters: the new
agent is started and bound first, the old one is stopped after, so the worker is never seen
stopping (a stop without a report would block its Task, pepo.orchestration.lifecycle).

Only pepo.accounts calls this, for a worker at rest. It is a module of its own so the account
switch touches no other orchestration file; the reopen itself is the restart path's
(pepo.orchestration.restart._reopen_lost: backends.reopen, _bind with moved_from).
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

log = logging.getLogger("pepo.orchestration")


def _dispatch(orch: Any, agent_session_id: str) -> sqlite3.Row | None:
    """The open Dispatch this agent works as a worker pepo started and may reopen."""
    row = orch.conn.execute(
        "SELECT dispatch_id FROM worker_dispatches WHERE agent_session_id=?"
        " ORDER BY updated_at DESC LIMIT 1",
        (agent_session_id,),
    ).fetchone()
    if row is None:
        return None
    d = orch._dispatch_row(row[0])
    if d is None or not orch._is_active(d) or not d["supervised"] or not d["owns_terminal"]:
        return None
    return d


def can_move(orch: Any, agent_session_id: str) -> bool:
    """A terminal worker whose conversation the agent can resume: Claude by the id pepo started
    it with, a hook-reporting agent (Codex, OpenCode ...) by what its hooks reported and the
    catalog's resume words."""
    d = _dispatch(orch, agent_session_id)
    if d is None:
        return False
    ref = orch.ref_for_dispatch(d["id"])
    if ref is None or not ref.terminal_id or not ref.worktree_id:
        return False
    backend = orch.backends.of(ref)
    resume_of = getattr(backend, "resume_of", None)
    if resume_of is not None:
        # a hook-reporting agent: the catalog's resume words and the conversation its hooks named
        return bool(resume_of(ref))
    conversation = getattr(backend, "_conversation", None)
    agent_row = getattr(backend, "_agent_row", None)
    if conversation is None or agent_row is None:
        return False
    from pepo.agents.catalog import CATALOG

    spec = CATALOG.get(ref.agent)
    return bool(spec and spec.session_id_flag and conversation(agent_row(ref)))


async def move(orch: Any, agent_session_id: str) -> Any | None:
    """Reopen the worker (it starts on the selected account), bind its Dispatch to the new
    agent, then stop the old one. None when it could not be reopened; the old agent is then
    left as it was."""
    d = _dispatch(orch, agent_session_id)
    if d is None:
        return None
    ref = orch.ref_for_dispatch(d["id"])
    if ref is None:
        return None
    session = await orch.backends.of(ref).reopen(ref, None, **orch._launch_options(d))
    if session is None:
        return None
    orch._bind(d["id"], session.id, moved_from=d["assignee_handle"])
    try:
        await orch._svc("agents").stop(agent_session_id)
    except Exception as e:  # the worker already runs on the new account
        log.warning("the old agent of a moved worker did not stop: %s", e)
    log.info("worker %s moved to the selected account", d["id"])
    return session

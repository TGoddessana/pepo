"""A card and its Linear issue move together.

Board to Linear is orca's "Sync board and issue status": moving a linked workspace sets its
issue to the workflow state whose name equals the column's name, when exactly one exists
(tmp/orca/src/renderer/src/components/sidebar/workspace-board/projection/
workspace-board-task-status-sync.ts:46-82 the request, 96-104 the name match, 169-246 the
update and its skip reasons). Linear to board is pepo's other half: a pull reads each linked
issue's state and moves the card to the column of the same name.

The Linear connection is one a bot already has (src/pepo/connectors/linear): pepo has no
Linear account of its own, so the first connected Linear connector's API key is used.
"""

from __future__ import annotations

import os
import re
from typing import Any

from pepo.connectors.github.polling import PollError
from pepo.connectors.linear.client import LinearClient

from .masking import mask

IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9]{0,9}-\d{1,9}")

ISSUE = """query BoardIssue($id: String!) {
  issue(id: $id) { id identifier title url state { id name type } team { id key } }
}"""
STATES = """query BoardTeamStates($id: String!) {
  team(id: $id) { states { nodes { id name type } } }
}"""
UPDATE = """mutation BoardIssueUpdate($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) { success issue { id state { id name type } } }
}"""


def _norm(name: str) -> str:
    return name.strip().lower()


def client_for(daemon) -> LinearClient | None:
    """A client on the first Linear connector that has a key, or None."""
    if not daemon.has_service("connectors"):
        return None
    hub = daemon.service("connectors")
    from pepo.contracts.connectors import API_BASE_DEFAULT, API_BASE_ENV

    for cfg in hub.list():
        if cfg.kind != "linear":
            continue
        key = hub.tokens.get(cfg.id, "api_key")
        if key:
            env = API_BASE_ENV.get("linear")
            url = (os.environ.get(env) if env else None) or API_BASE_DEFAULT.get("linear", "")
            return LinearClient(url.rstrip("/"), key)
    return None


def _result() -> dict[str, Any]:
    return dict(updated=0, skipped=0, failed=0, messages=[])


def _note(result: dict, kind: str, **fields: Any) -> None:
    message = dict(kind=kind, **fields)
    if message not in result["messages"]:
        result["messages"].append(message)


async def read_issue(client: LinearClient, identifier: str) -> dict | None:
    data = await client.query(ISSUE, {"id": identifier})
    issue = data.get("issue")
    return issue if isinstance(issue, dict) and (issue.get("team") or {}).get("id") else None


async def push(daemon, moves: list[tuple[Any, dict[str, str]]]) -> dict[str, Any]:
    """Board to Linear for the cards just moved: [(worktree, target column)]."""
    result = _result()
    linked = [(wt, column) for wt, column in moves if wt.linked_linear]
    if not linked:
        return result
    client = client_for(daemon)
    if client is None:
        result["skipped"] += len(linked)
        _note(result, "no-connection")
        return result
    svc = daemon.service("workspace")
    try:
        for wt, column in linked:
            ident = wt.linked_linear
            try:
                issue = await read_issue(client, ident)
                if issue is None:
                    result["skipped"] += 1
                    _note(result, "issue-read-failed", issue=ident)
                    continue
                data = await client.query(STATES, {"id": issue["team"]["id"]})
                states = ((data.get("team") or {}).get("states") or {}).get("nodes") or []
                matches = [s for s in states if _norm(s.get("name", "")) == _norm(column["label"])]
                if not matches:
                    result["skipped"] += 1
                    _note(result, "missing-workflow-state", status=column["label"])
                    continue
                if len(matches) > 1:
                    result["skipped"] += 1
                    _note(result, "ambiguous-workflow-state", status=column["label"])
                    continue
                state = matches[0]
                now = issue.get("state") or {}
                if _norm(now.get("name", "")) == _norm(state["name"]) and now.get(
                    "type"
                ) == state.get("type"):
                    result["skipped"] += 1
                    continue
                latest = svc.get_worktree(wt.id)
                if latest is None or latest.lane != column["id"]:
                    result["skipped"] += 1  # the card moved again while we were reading
                    continue
                done = await client.query(
                    UPDATE, {"id": issue["id"], "input": {"stateId": state["id"]}}
                )
                if (done.get("issueUpdate") or {}).get("success") is False:
                    result["failed"] += 1
                    _note(result, "update-failed", issue=issue["identifier"])
                    continue
                result["updated"] += 1
            except PollError as e:
                result["failed"] += 1
                _note(result, "provider-error", issue=ident, detail=mask(str(e))[:200])
    finally:
        await client.close()
    return result


async def pull(daemon, worktrees: list[Any], columns: list[dict[str, str]]) -> dict[str, Any]:
    """Linear to board: each linked card goes to the column named like its issue's state."""
    result = _result()
    linked = [wt for wt in worktrees if wt.linked_linear]
    result["moved"] = []
    if not linked:
        return result
    client = client_for(daemon)
    if client is None:
        result["skipped"] += len(linked)
        _note(result, "no-connection")
        return result
    by_label = {_norm(c["label"]): c for c in columns}
    try:
        for wt in linked:
            try:
                issue = await read_issue(client, wt.linked_linear)
            except PollError as e:
                result["failed"] += 1
                _note(result, "provider-error", issue=wt.linked_linear, detail=mask(str(e))[:200])
                continue
            if issue is None:
                result["skipped"] += 1
                _note(result, "issue-read-failed", issue=wt.linked_linear)
                continue
            column = by_label.get(_norm((issue.get("state") or {}).get("name", "")))
            if column is None or column["id"] == wt.lane:
                result["skipped"] += 1
                continue
            result["updated"] += 1
            result["moved"].append((wt.id, column["id"]))
    finally:
        await client.close()
    return result


async def check(daemon, identifier: str) -> dict:
    """Linking: the issue must be readable now, so a typo does not sit on the card."""
    from pepo.contracts.rpc import ErrorCode, RpcError

    if not IDENTIFIER.fullmatch(identifier):
        raise RpcError(ErrorCode.INVALID_PARAMS, "Enter a Linear issue like ENG-12.")
    client = client_for(daemon)
    if client is None:
        raise RpcError(
            ErrorCode.UNAVAILABLE, "Connect Linear to a bot first (Settings > Integrations)."
        )
    try:
        issue = await read_issue(client, identifier.upper())
    except PollError as e:
        raise RpcError(ErrorCode.UNAVAILABLE, mask(str(e))[:300]) from None
    finally:
        await client.close()
    if issue is None:
        raise RpcError(ErrorCode.NOT_FOUND, "That Linear issue was not found.")
    return issue

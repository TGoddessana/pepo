"""Mutation receipts: one caller's change happens once, however often it is sent (request-show,
--retry-request). Port of tmp/orca/src/main/runtime/rpc/orchestration/mutations/
orchestration-mutation-executor.ts and
tmp/orca/src/main/runtime/orchestration/db/mutation-receipts/.

A request id is the caller's name for one change:
- the first call runs it and records the result; a repeat gets that result back;
- a repeat while the first still runs waits for the same outcome, an error included;
- the same id with another method or other params is refused;
- a refused or failed change leaves no receipt, so the same id may try it again (orca does not
  record errors: nothing it did is left to repeat);
- a daemon that stopped half way leaves a pending receipt. Nobody knows how far that change got, so
  it is not run again, except for worker-stop and worker-release, which are safe to repeat.
The change runs in its own task: a caller that goes away does not cut it off."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, Handler
from pepo.contracts.status import DAY_MS

from .core import OrchestratorCore

log = logging.getLogger("pepo.orchestration")

# orca: db/mutation-receipts/mutation-receipt-capacity.ts:4-6
MAX_ROWS = 10_000
MAX_AGE_MS = 30 * DAY_MS
PRUNE_BATCH = 64
# orca: orchestration-mutation-executor.ts (RESUMABLE_PENDING_METHODS)
RESUMABLE = frozenset({"orchestration.worker-release", "orchestration.worker-stop"})
# These create a Dispatch; the pending receipt names it, for a daemon that stops half way.
MAKES_DISPATCH = frozenset(
    {"orchestration.worker-start", "orchestration.send", "orchestration.dispatch"}
)


@dataclass(eq=False)
class _Request:
    caller: str
    request_id: str
    method: str
    params_hash: str
    started_at: int
    task: asyncio.Task[Any] | None = None


_current: ContextVar[_Request | None] = ContextVar("pepo_orchestration_request", default=None)


def mutation(method: str) -> Callable[[Handler], Handler]:
    """Wrap the rpc handler of a mutating method: with params.request_id, the first call records
    its outcome and a repeat (same caller, id and params) gets that outcome back."""

    def deco(fn: Handler) -> Handler:
        async def handler(cc: CallContext, p: Any) -> Any:
            orch: ReceiptsMixin = cc.daemon.service("orchestration")
            return await orch.run_once(cc.caller, method, p, lambda: fn(cc, p))

        handler.__name__ = getattr(fn, "__name__", method)
        handler.__doc__ = fn.__doc__
        return handler

    return deco


def _changes_something(method: str, params: Any) -> bool:
    """orca: src/shared/orchestration/orchestration-rpc-contract.ts (isOrchestrationMutation)."""
    if method == "orchestration.check":
        return not (params.peek or params.all)
    if method == "orchestration.dispatch":
        return not params.dry_run
    return True


def _hash(method: str, params: BaseModel) -> str:
    body = {"method": method, "params": params.model_dump(mode="json", exclude={"request_id"})}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _result_json(method: str, result: Any) -> str:
    """The result as its method's result model writes it, so a replay reads back as one."""
    model = rpc.METHODS[method][1]
    if result is None and model is rpc.Ok:
        return model().model_dump_json()
    raw = result.model_dump(mode="json") if isinstance(result, BaseModel) else result
    return model.model_validate(raw).model_dump_json()


def describe_request(request_id: str, state: str, method: str | None = None) -> str:
    """orca: src/shared/orchestration/orchestration-mutation-request.ts
    (describeMutationRequestState)."""
    if state == "completed":
        by = f" ({method})" if method else ""
        return (
            f"Request {request_id} already took effect{by}. Replaying it with --retry-request"
            f" {request_id} returns the recorded outcome and starts nothing new."
        )
    if state == "pending":
        by = f" by {method}" if method else ""
        return (
            f"Request {request_id} was accepted{by} but its outcome is not recorded yet. The"
            " original mutation may still be running, or pepo may have restarted before recording"
            " its outcome. Wait for the original command when it is still running; otherwise"
            f" replay it with --retry-request {request_id}. Do not issue a fresh mutation."
        )
    return (
        f"No receipt for request {request_id} under this caller identity. It never reached this"
        " pepo daemon, failed before recording anything, or its receipt was pruned. Absent is not"
        " proof that nothing happened."
    )


class ReceiptsMixin(OrchestratorCore):
    def __init__(self, daemon: Any):
        super().__init__(daemon)
        self._requests: dict[tuple[str, str], _Request] = {}  # running now

    async def shutdown(self) -> None:
        """A change cut off here keeps its pending receipt: nobody knows how far it got."""
        running = [r.task for r in self._requests.values() if r.task is not None]
        for t in running:
            t.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        await super().shutdown()

    async def run_once(
        self, caller: str, method: str, params: Any, call: Callable[[], Awaitable[Any]]
    ) -> Any:
        request_id = getattr(params, "request_id", None)
        if not request_id or not _changes_something(method, params):
            return await call()
        key = (caller, request_id)
        digest = _hash(method, params)
        running = self._requests.get(key)
        if running is not None:
            self._same_input(request_id, running.method, running.params_hash, method, digest)
            assert running.task is not None
            return await asyncio.shield(running.task)
        req = _Request(caller, request_id, method, digest, now_ms())
        recorded = self._begin_receipt(req)
        if recorded is not None:
            return rpc.METHODS[method][1].model_validate_json(recorded)
        # No await since the lookup above, so a second call always finds this one.
        req.task = asyncio.get_running_loop().create_task(self._run_request(req, call))
        self._requests[key] = req
        req.task.add_done_callback(lambda t: self._request_done(key, t))
        return await asyncio.shield(req.task)

    def _request_done(self, key: tuple[str, str], task: asyncio.Task[Any]) -> None:
        self._requests.pop(key, None)
        if not task.cancelled():
            task.exception()  # seen: its caller may be gone

    async def _run_request(self, req: _Request, call: Callable[[], Awaitable[Any]]) -> Any:
        _current.set(req)  # this task's own context
        where = "caller=? AND request_id=? AND state='pending'"
        try:
            result = await call()
        except Exception:
            with self.daemon.store.tx() as c:
                c.execute(
                    f"DELETE FROM mutation_receipts WHERE {where}", (req.caller, req.request_id)
                )
            raise
        try:
            receipt = _result_json(req.method, result)
        except ValueError:  # it took effect all the same; the receipt stays pending
            log.exception("%s returned no %s", req.method, rpc.METHODS[req.method][1].__name__)
            return result
        with self.daemon.store.tx() as c:
            c.execute(
                f"UPDATE mutation_receipts SET state='completed', receipt=?, updated_at=? WHERE {where}",
                (receipt, now_ms(), req.caller, req.request_id),
            )
        return result

    def _begin_receipt(self, req: _Request) -> str | None:
        """Claim the request id. The recorded result when it already took effect, None to run it;
        raises for other input and for a change a restart cut off."""
        with self.daemon.store.tx() as c:
            row = c.execute(
                "SELECT * FROM mutation_receipts WHERE caller=? AND request_id=?",
                (req.caller, req.request_id),
            ).fetchone()
            if row is None:
                self._make_room(c)
                c.execute(
                    "INSERT INTO mutation_receipts(request_id, caller, method, params_hash, state,"
                    " created_at, updated_at) VALUES (?,?,?,?,'pending',?,?)",
                    (
                        req.request_id,
                        req.caller,
                        req.method,
                        req.params_hash,
                        req.started_at,
                        req.started_at,
                    ),
                )
                return None
        self._same_input(
            req.request_id, row["method"], row["params_hash"], req.method, req.params_hash
        )
        if row["state"] == "completed":
            return row["receipt"]
        if req.method in RESUMABLE:
            return None
        did = _accepted_dispatch(row["receipt"])
        data: dict[str, Any] = {"code": "operation_unknown", "request_id": req.request_id}
        if did is None:
            message = (
                f"Mutation {req.request_id} may have been accepted before restart. Retry inspection"
                " or recovery with the same request ID."
            )
            data["next"] = f"pepo orchestration request-show --request {req.request_id}"
        else:
            message = (
                f"Request {req.request_id} was accepted as Dispatch {did} before restart. Inspect"
                " that Dispatch; do not start another worker."
            )
            data["dispatch_id"] = did
            data["next"] = f"pepo orchestration worker-show --dispatch {did}"
        raise RpcError(ErrorCode.BAD_STATE, message, data)

    @staticmethod
    def _same_input(
        request_id: str, method: str, params_hash: str, new_method: str, new_hash: str
    ) -> None:
        if method != new_method or params_hash != new_hash:
            raise RpcError(
                ErrorCode.CONFLICT,
                f"Mutation request {request_id} was already used with different input.",
                {"code": "request_mismatch", "request_id": request_id, "effects_applied": False},
            )

    def _make_room(self, c: Any) -> None:
        """Old outcomes go, pending ones never. orca: mutation-receipt-capacity.ts."""
        c.execute(
            "DELETE FROM mutation_receipts WHERE state='completed' AND updated_at<?",
            (now_ms() - MAX_AGE_MS,),
        )
        count = c.execute("SELECT COUNT(*) FROM mutation_receipts").fetchone()[0]
        if count < MAX_ROWS:
            return
        c.execute(
            "DELETE FROM mutation_receipts WHERE rowid IN (SELECT rowid FROM mutation_receipts"
            " WHERE state='completed' ORDER BY updated_at, rowid LIMIT ?)",
            (count - MAX_ROWS + PRUNE_BATCH,),
        )
        if c.execute("SELECT COUNT(*) FROM mutation_receipts").fetchone()[0] >= MAX_ROWS:
            raise RpcError(
                ErrorCode.UNAVAILABLE,
                "The durable mutation ledger is full of unresolved operations. Resolve or inspect"
                " them before starting another mutation.",
                {"code": "mutation_ledger_full"},
            )

    def _publish_dispatch(self, dispatch_id: str) -> None:
        """Also notes the Dispatch a request makes on its pending receipt, so that after a restart
        the caller is pointed at it. Every start publishes its new Dispatch right after the insert,
        with no await between. orca: worker-start-mutation.ts ({accepted: {dispatchId}})."""
        req = _current.get()
        if req is not None and req.method in MAKES_DISPATCH:
            self.conn.execute(
                "UPDATE mutation_receipts SET receipt=? WHERE caller=? AND request_id=?"
                " AND state='pending' AND receipt IS NULL AND EXISTS"
                " (SELECT 1 FROM dispatch_contexts WHERE id=? AND created_at>=?)",
                (
                    json.dumps({"accepted": {"dispatch_id": dispatch_id}}),
                    req.caller,
                    req.request_id,
                    dispatch_id,
                    req.started_at,
                ),
            )
        super()._publish_dispatch(dispatch_id)

    def request_show(self, caller: str, request_id: str) -> rpc.RequestShown:
        """Reads only. orca: rpc/methods/orchestration/runs/mutation-request-show.ts."""
        row = self.conn.execute(
            "SELECT * FROM mutation_receipts WHERE caller=? AND request_id=?", (caller, request_id)
        ).fetchone()
        if row is None:
            return rpc.RequestShown(
                request_id=request_id,
                state="absent",
                interpretation=describe_request(request_id, "absent"),
            )
        receipt = json.loads(row["receipt"]) if row["receipt"] else None
        did = _accepted_dispatch(row["receipt"]) if row["state"] == "pending" else None
        return rpc.RequestShown(
            request_id=request_id,
            state=row["state"],
            method=row["method"],
            receipt=receipt,
            interpretation=describe_request(request_id, row["state"], row["method"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            next=f"pepo orchestration worker-show --dispatch {did}" if did else None,
        )


def _accepted_dispatch(receipt: str | None) -> str | None:
    if not receipt:
        return None
    accepted = json.loads(receipt).get("accepted")
    return accepted.get("dispatch_id") if isinstance(accepted, dict) else None

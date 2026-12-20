"""Gates: a decision that blocks a Task until it is recorded (gate-create / -resolve / -list).
Port of tmp/orca/src/main/runtime/orchestration/db/decision-gates/decision-gate-store.ts and
tmp/orca/src/main/runtime/rpc/methods/orchestration/gates/gates.ts.

The table also holds a worker's questions (`ask`, kind "ask"); everything here is kind "gate"."""

from __future__ import annotations

import json

from pepo.contracts import rpc
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import TaskStatus

from .core import OrchestratorCore


class GatesMixin(OrchestratorCore):
    def gate_create(self, caller: str, p: rpc.GateCreateParams) -> rpc.GateReceipt:
        with self.daemon.store.tx() as c:
            task = self.get_task(p.task_id)
            self.coordinated_run(caller, task.run_id)
            working = self.supervised_dispatch(task.id)
            if working is not None:
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"Task {task.id} cannot open a gate while supervised Dispatch {working} is"
                    " active; stop or settle its worker first.",
                    {"code": "task_not_startable", "task_id": task.id, "dispatch_id": working},
                )
            gid = new_id("gate")
            c.execute(
                "INSERT INTO decision_gates(id, run_id, task_id, asker, question, options, kind,"
                " created_at) VALUES (?,?,?,?,?,?,'gate',?)",
                (gid, task.run_id, task.id, caller, p.question, json.dumps(p.options), now_ms()),
            )
            # An unsupervised assignment ends here (orca: completeActiveDispatchesForTask).
            ended = self.settle_assignments(task.id, TaskStatus.COMPLETED)
            c.execute("UPDATE tasks SET status='blocked' WHERE id=?", (task.id,))
        for did in ended:
            self._publish_dispatch(did)
        return self._gate_receipt(
            gid, f'pepo orchestration gate-resolve --id {gid} --resolution "<answer>"'
        )

    def gate_resolve(self, caller: str, p: rpc.GateResolveParams) -> rpc.GateReceipt:
        """The first answer wins; the same answer again changes nothing."""
        with self.daemon.store.tx() as c:
            found = self._gates_of(id=p.gate_id)
            if not found:
                raise RpcError(ErrorCode.NOT_FOUND, f"Gate not found: {p.gate_id}")
            gate = found[0]
            self.coordinated_run(caller, gate.run_id or "")
            if gate.status == "pending":
                c.execute(
                    "UPDATE decision_gates SET status='resolved', resolution=?, resolved_at=?"
                    " WHERE id=?",
                    (p.resolution, now_ms(), gate.id),
                )
                # The answer lifts only the gate's block, once no other gate holds the Task; a
                # Task that moved on keeps its status. Unfinished deps wait in pending.
                task = self.get_task(gate.task_id or "")
                if task.status == TaskStatus.BLOCKED and not self._gates_of(
                    task_id=task.id, status="pending"
                ):
                    waits = self.unmet_dependencies(task)
                    self.update_task(task.id, "pending" if waits else "ready", None)
            elif not (gate.status == "resolved" and gate.resolution == p.resolution):
                with_what = f" with resolution: {gate.resolution}" if gate.resolution else ""
                raise RpcError(
                    ErrorCode.CONFLICT,
                    f"Gate {gate.id} is already {gate.status}{with_what}",
                    {
                        "code": "answer_conflict",
                        "gate_id": gate.id,
                        "status": gate.status,
                        "resolution": gate.resolution,
                    },
                )
        receipt = self._gate_receipt(p.gate_id)
        if receipt.task_status == TaskStatus.READY:
            receipt.next = f"pepo orchestration worker-start --task {receipt.task_id}"
        return receipt

    def gate_list(self, caller: str, p: rpc.GateListParams) -> rpc.GateList:
        run = self.inspected_run(caller, p.run_id)
        run_id = run.id if run is not None else None
        return rpc.GateList(
            gates=self._gates_of(run_id=run_id, task_id=p.task_id, status=p.status),
            run_id=run_id,
        )

    def _gate_receipt(self, gate_id: str, next_: str | None = None) -> rpc.GateReceipt:
        gate = self._gates_of(id=gate_id)[0]
        status = self.get_task(gate.task_id).status if gate.task_id else None
        return rpc.GateReceipt(**gate.model_dump(), task_status=status, next=next_)

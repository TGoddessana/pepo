"""Short calls shared by the lane A (v2.8) tests."""

from __future__ import annotations

from typing import Any


async def start(env, caller: str | None = None, **params: Any) -> Any:
    if not params.get("task_id"):
        params.setdefault("spec", "fix the flaky test")
    params.setdefault("agent", "fake")
    return await env.call("orchestration.worker-start", params, caller=caller or env.coord_handle)


async def done(
    env,
    res: Any,
    *,
    outcome: str = "succeeded",
    subject: str = "done",
    caller: str | None = None,
    **payload: Any,
) -> Any:
    d = getattr(res, "dispatch", res)
    return await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": subject,
            "payload": {"outcome": outcome, "dispatch_id": d.id, **payload},
        },
        caller=caller or d.assignee_handle,
    )


async def update(
    env, task_id: str, status: str, *, caller: str | None = None, **params: Any
) -> Any:
    return await env.call(
        "orchestration.task-update",
        {"task_id": task_id, "status": status, **params},
        caller=caller or env.coord_handle,
    )


def task_of(env, res: Any) -> Any:
    return env.orch.get_task(getattr(res, "dispatch", res).task_id)

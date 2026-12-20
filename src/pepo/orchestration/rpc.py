"""orchestration.* handlers and service('orchestration') = runtime.MailService (lane I).

Decisions:
- Caller identity comes from CallContext.caller (system.hello with PEPO_CALLER + token), so no
  command takes --from. A worker is the handle its Dispatch's assignee_handle names
  ("terminal:<id>" or "chat:<id>"); its coordinator is the Dispatch's creator_handle.
- Recipients are resolved when the mail is stored: dispatch:<id> -> the worker's handle,
  run:<id> and "coordinator" (or no --to from a worker) -> the coordinator. messages.to_handle is
  always a concrete mailbox (terminal:, chat:, bot:, bot-chat:, owner).
- worker-start without --task (spec only) reuses the newest Run the caller coordinates, else
  creates one (orca: "With --spec and no bound Run, a coordinator gets a new Run bound to it").
- The handlers live in rpc_runs, rpc_workers, rpc_mail, rpc_approvals and rpc_settings (v2.8),
  imported below so one import of this module registers them all.
- Agent status (terminal and chat workers) reaches us through daemon.add_listener("agent.status");
  chat workers also through ChatService.on_turn_end (both paths dedupe on the agent's state_at).
"""

from __future__ import annotations

import asyncio

from pepo.contracts.rpc import WorkerListParams  # noqa: F401  (re-export)
from pepo.contracts.runtime import DaemonContext

from . import rpc_approvals, rpc_mail, rpc_runs, rpc_settings, rpc_workers  # noqa: F401
from .rpc_workers import worker_list  # noqa: F401  (re-export)
from .service import Orchestrator


async def setup(daemon: DaemonContext) -> None:
    orch = Orchestrator(daemon)
    orch.recover()
    daemon.register_service("orchestration", orch)
    daemon.add_listener(["agent.status"], orch.observe)
    orch.hook_chat()

    # bots are set up after us: deliver held mail once every domain is up
    def later() -> None:
        orch.hook_chat()
        orch._spawn(orch.redrive())

    asyncio.get_running_loop().call_soon(later)


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("orchestration"):
        orch: Orchestrator = daemon.service("orchestration")
        await orch.shutdown()  # its listener stays registered but ignores events from now on

"""service('orchestration'): runs, tasks, worker dispatches and agent mail (runtime.MailService).

Rules ported from orca (stablyai/orca @ 19f0a42, MIT):
- Wake a terminal agent with one pointer line typed into its PTY, only while it takes input, and
  hold the mail until its next finished turn otherwise. The agent reads the mail with
  `pepo orchestration check` (orca: mailbox/formatting/message-formatting.ts:227-240, and the
  orca-cli guide "Messaging agents": tmp/orca/skill-guides/orca-cli.md). pepo types the pointer
  only when the agent is idle/done (lane I brief); orca also types while working.
- A chat gets each message whole as its own message (skill-guides/orchestration.md "When Orca
  wakes you"); ChatService.send queues it behind a running turn.
- A consuming check marks the batch it returns as handled; --peek reads without marking
  (tmp/orca/src/cli/specs/orchestration.ts:55-90).
- An unthreaded status from an active worker to its own coordinator is recorded passively and
  wakes no one (tmp/orca/src/shared/orchestration/mailbox/agent-status-rule.ts:11).
- worker_done settles its Dispatch and Task. The failure rules (what counts toward the circuit
  breaker, what a retry carries over) are in settlement.py.
- A worker that stops without worker_done mails its coordinator an escalation with stopReason
  (workers/turn-stops/worker-turn-stop-report.ts, worker-turn-stop-wording.ts:11-22). A worker
  resting on its own open question, or whose finished turn already mailed its coordinator, is
  deliberate and does not escalate (worker-turn-stop-report.ts isDeliberateRest).
- A stop is never a failure toward the circuit breaker
  (db/worker-dispatch/worker-terminal-recovery.ts:60).

The class is put together from one mixin per part of the work (docs/07 section 7):
  core        rows, identity, events           | runs, tasks, gates, settlement, dispatching,
  backends/   what pepo does to one agent      |   receipts, reset                (lane A)
  starting, lifecycle, followup       (lane B) | mail, groups, reading            (lane C)
  approvals, permissions              (lane D) | text: what agents read
A later mixin's method wins nowhere: names are unique, except the empty seams in core modules that
their owner overrides (SettlementMixin.on_worker_settled -> LifecycleMixin).
"""

from __future__ import annotations

from pepo.contracts.runtime import DaemonContext

from .approvals import ApprovalsMixin
from .backends import Backends
from .core import OrchestratorCore
from .dispatching import DispatchingMixin
from .followup import FollowupMixin
from .gates import GatesMixin
from .groups import GroupsMixin
from .lifecycle import LifecycleMixin
from .mail import MailMixin
from .permissions import PermissionsMixin
from .reading import ReadingMixin
from .receipts import ReceiptsMixin
from .reset import ResetMixin
from .runs import RunsMixin
from .settlement import SettlementMixin
from .starting import StartingMixin
from .tasks import TasksMixin


class Orchestrator(
    LifecycleMixin,  # before SettlementMixin: it overrides on_worker_settled
    FollowupMixin,
    StartingMixin,
    ApprovalsMixin,
    PermissionsMixin,
    MailMixin,
    GroupsMixin,
    ReadingMixin,
    RunsMixin,
    TasksMixin,
    GatesMixin,
    DispatchingMixin,
    ReceiptsMixin,
    ResetMixin,
    SettlementMixin,
    OrchestratorCore,
):
    def __init__(self, daemon: DaemonContext):
        super().__init__(daemon)
        self.backends = Backends(self)


__all__ = ["Orchestrator"]

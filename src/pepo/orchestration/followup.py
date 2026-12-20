"""send to a finished worker: a new Task for the same worker, in place, reopened in its saved
conversation, or a fresh agent that is told the earlier work.

Port of tmp/orca/src/main/runtime/rpc/methods/orchestration/messaging/worker-follow-up.ts and
settled-worker-follow-through.ts, worker/follow-up/*, and
tmp/orca/src/main/runtime/orchestration/db/dispatch-context/worker-follow-up-{lineage,plan}.ts.

The moment of closing (docs/07 scene 7): a close, a follow-up, a stop and a restart's reopen of one
worker all hold its life lock, and each reads the rows again once it has it. Under the lock the
follow-up decides where it goes and inserts its Dispatch without an await between, so that insert
is the claim: a racing send finds it and becomes mail to it, at the old handle when the new one is
not known yet. What is unread there moves along when the worker does."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from pepo.contracts.models import Task
from pepo.contracts.rpc import ErrorCode, RpcError, WorkerStarted
from pepo.contracts.status import Liveness

from . import text
from .backends.base import WorkerRef
from .starting import StartingMixin, StartPlan, _refuse
from .worker_records import FOLLOW_UP_TYPES

log = logging.getLogger("pepo.orchestration")

EARLIER_WORK_CLIP = 2_000  # orca: worker/follow-up/worker-earlier-work.ts
# settled-worker-follow-through.ts: the Task only points at the mail the follow-up holds
FOLLOW_UP_TASK = (
    "New messages",
    "You have new orchestration messages. Read them with the `check` command above, then continue.",
)
CHAT_FOLLOW_UP_TASK = (
    "New messages",
    "You have new orchestration messages. They arrive next, one at a time; act on each.",
)


@dataclass(frozen=True)
class FollowUpPlan:
    """start: `dispatch_id` is settled, its worker takes the message as a new Task.
    steer: a later follow-up of it is running; the message is mail to `dispatch_id`."""

    kind: str  # "start" | "steer"
    dispatch_id: str


class FollowupMixin(StartingMixin):
    def plan_follow_up(self, dispatch_id: str, mtype: str = "status") -> FollowUpPlan | None:
        """None: ordinary mail (a working worker, a lifecycle type). No await inside, so a send is
        admitted before anything can settle or close the worker (orca: planWorkerFollowUp)."""
        d = self._dispatch_row(dispatch_id)
        if d is None or self._is_active(d):
            return None
        latest = self._latest_dispatch(d)
        if self._is_active(latest):
            return FollowUpPlan("steer", latest["id"])
        if mtype not in FOLLOW_UP_TYPES or not latest["supervised"]:
            return None if latest["id"] == d["id"] else FollowUpPlan("steer", latest["id"])
        return FollowUpPlan("start", latest["id"])

    async def start_follow_up(
        self,
        caller: str,
        plan: FollowUpPlan,
        *,
        subject: str,
        body: str = "",
        item: int | None = None,
        for_message: str | None = None,
    ) -> WorkerStarted:
        """Raises before any change when the worktree is gone or the worker's state is unknown. A
        racing send that claimed the worker first is RpcError CONFLICT with data.follow_up =
        the running Dispatch; the caller then sends ordinary mail to it."""
        bot_ctx = None
        if caller.startswith("bot-chat:") and self.daemon.has_service("bots"):
            bot_ctx = self.daemon.service("bots").bot_of_caller(caller)
        async with self._life_lock(plan.dispatch_id):
            # ---- no await from here to the insert: it is the claim
            creator = self._creator_dispatch(caller)  # read here: it may have ended meanwhile
            addressed = self._found(plan.dispatch_id)  # type: ignore[attr-defined]
            latest = self._latest_dispatch(addressed)
            if self._is_active(latest):
                raise RpcError(
                    ErrorCode.CONFLICT,
                    f"Dispatch {addressed['id']} already continues as Dispatch {latest['id']}.",
                    {"follow_up": latest["id"]},
                )
            self._check_may_follow_up(caller, creator, latest)
            self._check_depth(creator)
            if item is not None:
                self._check_same_item(latest, bot_ctx, item)
            ref, where = self._place(latest)
            warnings = [w for w in [self._unlinked(caller, for_message)] if w]
            holder = self._holder(latest)
            opts = self._carried_options(holder if holder is not None else latest)
            opts["agent"] = opts.get("agent") or (holder["agent"] if holder is not None else None)
            opts["mode"] = opts.get("mode") or (holder["mode"] if holder is not None else None)
            opts["worktree"] = "existing"
            opts["for_message"] = for_message if not warnings else None
            # keep open belongs to the conversation, so a fresh agent does not inherit it
            # (worker-follow-up.ts:203-213)
            keep = bool(holder is not None and holder["keep_open"]) and where != "fresh"
            if not keep:
                opts.pop("kept_by", None)
            owns = True
            if where == "in_place" and holder is not None:
                owns = bool(holder["owns_terminal"])
            row = None
            if holder is not None and where == "in_place":
                # only then: an exit of the old agent that is told late must not end this Dispatch
                row = self.conn.execute(
                    "SELECT * FROM agent_sessions WHERE id=?", (holder["agent_session_id"],)
                ).fetchone()
            spec = body.strip() or subject
            task = self.create_task(  # type: ignore[attr-defined]
                run_id=latest["run_id"], spec=spec, title=subject, created_by=caller
            )
            did = self._insert_dispatch(
                task,
                caller,
                opts,
                creator=creator,
                worktree_id=latest["worktree_id"],
                keep_open=keep,
                follow_up_of=latest["id"],
                owns=owns,
                agent=row,
                # mail to it waits at the old handle until the new agent has one
                handle=holder["assignee_handle"] if holder is not None else None,
            )
            if holder is not None and where == "in_place":
                self._hand_on(holder)
            elif holder is not None:
                self._mark_closed(holder["id"])  # type: ignore[attr-defined]
            # ---- claimed
            p = StartPlan(
                dispatch_id=did,
                task=task,
                caller=caller,
                agent=opts["agent"] or "claude",
                mode=opts["mode"] or "terminal",
                options=opts,
                worktree_id=latest["worktree_id"],
                parent_session_id=self._follow_up_parent(caller, bot_ctx, holder),
                bot_ctx=bot_ctx,
                item=item,
                unread_mail=bool(self._unread(self._found(did), FOLLOW_UP_TYPES)),  # type: ignore[attr-defined]
            )
            delivery = await self._continue(p, ref, where, holder)
        agent, mode = p.agent, p.mode
        warnings += self._agent_warnings(did, agent, mode)
        self._stop_if_creator_stopped(did, creator)
        started = self._started(did, warnings=warnings, delivery=delivery)
        if started.dispatch.assignee_handle:
            # mail kept for this worker goes to it behind its brief
            # (settled-worker-follow-through.ts passHeldWorkerMail)
            self._spawn(self.deliver(started.dispatch.assignee_handle))  # type: ignore[attr-defined]
        return started

    # ------------------------------------------------------------------ admission

    def _check_may_follow_up(
        self, caller: str, creator: sqlite3.Row | None, latest: sqlite3.Row
    ) -> None:
        """orca: worker-follow-up-admission.ts and start/admission/helper-start-scope.ts. The Run's
        coordinator, whoever started the worker, or a person; a worker only its own helpers."""
        if caller == "owner" or caller == latest["creator_handle"]:
            return
        if caller == self.get_run(latest["run_id"]).coordinator_handle:
            return
        line = list(self._line_back(latest))
        if any(caller == d["creator_handle"] for d in line):
            return
        if creator is not None:
            raise _refuse(
                f"Dispatch {latest['id']} is not a helper of Dispatch {creator['id']}, so only the"
                " coordinator or the worker that started it can give it more work; to hand this to"
                " a helper, start new helper work with worker-start --spec.",
                ErrorCode.REFUSED,
            )
        raise _refuse(
            "worker-start needs the coordinator bound to the Run, or a worker on an active Dispatch"
            " in it.",
            ErrorCode.REFUSED,
        )

    def _check_same_item(self, latest: sqlite3.Row, bot_ctx: Any, item: int) -> None:
        """A worker on one item never takes another's: its line would then speak for both
        (worker-follow-up.ts assertSameItem)."""
        uid = self._item_uid(bot_ctx, item)
        if uid is None:
            raise _refuse(f"No item matches --item {item}.", ErrorCode.NOT_FOUND)
        ids = {d["id"] for d in self._line_back(latest)}
        for d in self._line_back(latest):
            if d["assignee_handle"]:
                ids |= {
                    r[0]
                    for r in self.conn.execute(
                        "SELECT id FROM dispatch_contexts WHERE assignee_handle=?",
                        (d["assignee_handle"],),
                    )
                }
        other = self.conn.execute(
            "SELECT 1 FROM bot_item_links WHERE kind='dispatch' AND item_uid<>?"
            f" AND ref IN ({','.join('?' * len(ids))}) LIMIT 1",
            (uid, *ids),
        ).fetchone()
        if other is not None:
            raise _refuse(
                f"This worker has worked for another item, so it can't take work for item {item}."
                f" Start one for it with `{text.CLI} orchestration worker-start --item {item}`.",
                ErrorCode.REFUSED,
            )

    def _follow_up_parent(
        self, caller: str, bot_ctx: Any, holder: sqlite3.Row | None
    ) -> str | None:
        """Under its sender; a person's follow-up stays where the worker was."""
        parent = self._parent_id(self.caller_agent(caller), bot_ctx)
        if parent is None and holder is not None:
            row = self.conn.execute(
                "SELECT parent_session_id FROM agent_sessions WHERE id=?",
                (holder["agent_session_id"],),
            ).fetchone()
            parent = row[0] if row is not None else None
        return parent

    # ------------------------------------------------------------------ placement

    def _place(self, latest: sqlite3.Row) -> tuple[WorkerRef | None, str]:
        """Where the follow-up goes: "in_place", "reopen" or "fresh"; refuses when nothing safe is
        left. Port of worker-follow-up-choice.ts chooseWorkerFollowUpPlacement."""
        did = latest["id"]
        if self._worktree_gone(latest["worktree_id"]):
            raise _refuse(
                f"The workspace Dispatch {did}'s worker ran in was removed; start a new worker with"
                " worker-start.",
                ErrorCode.NOT_FOUND,
                worktree_gone=True,
            )
        holder = self._holder(latest)
        if holder is None:
            return None, "fresh"  # it never got an agent
        ref = self.ref_for_dispatch(holder["id"])
        if ref is None:
            return None, "fresh"
        seen = self.backends.of(ref).observe(ref)
        if holder["release_state"] == "released" or seen.liveness == Liveness.EXITED:
            if ref.mode == "chat" and not holder["owns_terminal"]:
                raise self._not_restartable(did)  # a borrowed chat is not pepo's to reopen
            return ref, "reopen"
        if holder["release_state"] == "unknown" or seen.liveness == Liveness.UNVERIFIABLE:
            raise _refuse(
                f"pepo cannot tell whether Dispatch {did}'s worker still runs, so it starts no"
                " second one. Send again once worker-show reads it, or start a new worker if it"
                " stays unreadable.",
                ErrorCode.CONFLICT,
                unverifiable=True,
            )
        self._refuse_typing_over(f"Dispatch {did}", ref)
        return ref, "in_place"

    @staticmethod
    def _not_restartable(did: str) -> RpcError:
        return _refuse(
            f"Dispatch {did} has no worker pepo started that it can continue; start a new worker"
            " with worker-start.",
            ErrorCode.BAD_STATE,
        )

    async def _continue(
        self, p: StartPlan, ref: WorkerRef | None, where: str, holder: sqlite3.Row | None
    ) -> Any:
        """Give the claimed Dispatch its agent. Falls from in place to reopening when the agent ends
        under it, and from reopening to a fresh agent. Returns WorkerStarted.delivery."""
        did = p.dispatch_id
        old = holder["assignee_handle"] if holder is not None else None
        if where == "in_place" and ref is not None:
            self._record_bot_work(p.bot_ctx, did, p.worktree_id or "", p.item)
            self._link_item(p.bot_ctx, did, p.item)
            try:
                await self._give_brief(did, self._brief(p), p.task)
                return "follow_up"
            except Exception as e:
                d = self._dispatch_row(did)
                if d is None or self.backends.of(ref).observe(ref).liveness != Liveness.EXITED:
                    await self._fail_start(did, e)
                    raise
                log.info("worker of %s ended before its brief; reopening it", did)
                if not self._is_active(d):
                    raise  # its exit was seen and reported already
                # its exit may be told after this: it is not this Dispatch's agent any more
                self._update_worker(did, agent_session_id=None, terminal_id=None)
        session = None
        try:
            self._still_starting(did)
            if where != "fresh" and ref is not None:
                launch = self._launch_options(self._found(did))  # type: ignore[attr-defined]
                launch["parent_session_id"] = p.parent_session_id
                launch["display"] = text.brief_display(p.task.title, p.task.spec)
                session = await self.backends.of(ref).reopen(ref, self._brief(p), **launch)
        except Exception as e:
            await self._fail_start(did, e)
            raise
        if session is not None:
            if where != "in_place":
                self._record_bot_work(p.bot_ctx, did, p.worktree_id or "", p.item)
                self._link_item(p.bot_ctx, did, p.item)
            if holder is not None:
                self._close_bot_work(None, "superseded", holder["id"])
            self._bind(did, session.id, moved_from=old)
            await self._stop_unowned(did, session.id)
            return "reopened"
        # a fresh agent of the same kind, told the earlier task and report
        self._tell_earlier_work(p, holder)
        earlier = self._dispatch_row(self._found(did)["follow_up_of"])  # type: ignore[attr-defined]
        before = earlier["id"] if earlier is not None else None
        p.mode = self.start_mode(p.caller, p.mode, agent=p.agent, earlier=before)  # type: ignore[attr-defined]
        p.permission = self._permission_for(p.caller, p.agent, p.mode, earlier)
        self._set_options(did, mode=p.mode, permission_mode=p.permission.get("permission_mode"))
        self._update_worker(did, owns_terminal=1, keep_open=0)
        self._set_options(did, kept_by=None)
        if holder is not None:
            self._close_bot_work(None, "superseded", holder["id"])
        p.moved_from = old
        await self._open_worker(p)
        return "started_fresh"

    def _tell_earlier_work(self, p: StartPlan, holder: sqlite3.Row | None) -> None:
        """Port of worker-earlier-work.ts. The Task is new and nobody read it yet, so the earlier
        work goes into its spec and `brief` shows the same words."""
        d = self._dispatch_row(p.dispatch_id)
        earlier = self._dispatch_row(d["follow_up_of"]) if d is not None else None
        if earlier is None:
            return

        def clip(s: str) -> str:
            return s if len(s) <= EARLIER_WORK_CLIP else s[: EARLIER_WORK_CLIP - 1] + "…"

        task: Task = self.get_task(earlier["task_id"])
        lines = [
            "Earlier work on this worker (its conversation could not be reopened):",
            f"Earlier task: {clip(task.spec)}",
        ]
        report = task.result or (earlier["last_error"] if earlier["status"] == "failed" else None)
        if report:
            outcome = "succeeded" if earlier["status"] == "completed" else "failed"
            lines.append(f"Its report ({outcome}): {clip(report)}")
        spec = f"{p.task.spec}\n\n" + "\n".join(lines)
        with self.daemon.store.tx() as c:
            c.execute("UPDATE tasks SET spec=? WHERE id=?", (spec, p.task.id))
        p.task = self.get_task(p.task.id)

    # ------------------------------------------------------------------ mail it never read

    async def _continue_unread_mail(self, dispatch_id: str) -> None:
        """Mail the worker had not read when it reported is not lost: it becomes its next Task, as a
        send after the report would (settled-worker-follow-through.ts continueUnreadMail)."""
        d = self._dispatch_row(dispatch_id)
        if d is None or self._latest_dispatch(d)["id"] != dispatch_id:
            return  # a newer Dispatch of this worker has the mail
        mail = self._unread(d, FOLLOW_UP_TYPES)
        if not mail:
            if d["assignee_handle"]:
                await self.deliver(d["assignee_handle"])  # type: ignore[attr-defined]
            return
        if d["follow_up_of"] and not [m for m in mail if m.created_at >= d["created_at"]]:
            # another short Task would only repeat the one that just ignored it
            await self._mail_not_continued(
                d, "its follow-up reported without reading the mail it was started for"
            )
            return
        first = mail[0]
        chat = (d["assignee_handle"] or "").startswith("chat:")
        subject, body = CHAT_FOLLOW_UP_TASK if chat else FOLLOW_UP_TASK
        try:
            await self.start_follow_up(
                first.from_handle, FollowUpPlan("start", dispatch_id), subject=subject, body=body
            )
        except RpcError as e:
            if not e.data.get("follow_up"):
                await self._mail_not_continued(d, e.message)
            return
        except Exception as e:
            log.exception("unread mail of worker %s was not continued", dispatch_id)
            await self._mail_not_continued(d, f"{type(e).__name__}: {e}")
            return

    async def _mail_not_continued(self, d: sqlite3.Row, why: str) -> None:
        await self._tell_coordinator(
            d,
            "Mail did not reach the finished worker",
            f"pepo could not continue the worker of task {d['task_id']} with the mail it had not"
            f" read before reporting: {why}. The mail is kept for your next send to"
            f" dispatch:{d['id']}.",
            {"notice": "mail_not_continued", "reason": why},
        )

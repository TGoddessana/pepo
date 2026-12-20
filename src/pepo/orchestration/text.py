"""What orchestration writes for agents to read: the worker preamble, mail banners, the one-line
wake pointer typed into a terminal agent, and the automatic stop reports.

Ported from orca (stablyai/orca @ 19f0a42, MIT):
- preamble:  tmp/orca/src/main/runtime/orchestration/workers/launch/worker-dispatch-preamble.ts:80-230
- answer rule: tmp/orca/src/shared/orchestration/mailbox/agent-status-rule.ts:2
- banner, pointer: tmp/orca/src/main/runtime/orchestration/mailbox/formatting/message-formatting.ts:
  136-240
- stop subjects: tmp/orca/src/main/runtime/orchestration/workers/turn-stops/
  worker-turn-stop-wording.ts:11-22
Differences: pepo binds the caller from PEPO_CALLER + token (system.hello), so commands carry no
--from; there is no Windows/Antigravity sandbox text, no base drift and no sub-dispatch section.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from pepo.bots.display import pepo_display
from pepo.contracts.models import Message

if TYPE_CHECKING:
    from .backends.hold import Hold

CLI = "pepo"

# The preamble's fixed first words and markers, also read back to name a worker in lists
# (orca: tmp/orca/src/shared/orchestration/workers/orca-dispatch-status-prompt.ts:9-15).
DISPATCH_PREAMBLE_PREFIX = "You are working inside pepo, a multi-agent terminal orchestrator."
DISPATCH_TASK_ID_MARKER = "Your task ID is:"
DISPATCH_TASK_MARKER = "=== TASK ==="

# orca: agent-status-rule.ts:2
AGENT_MAIL_ANSWER_RULE = (
    "When you answer agent mail, answer only what it asks (you can reply to the same message id "
    "again with a later result); never send acknowledgements or thanks; write plain sentences "
    "with normal spacing."
)

# orca: worker-dispatch-preamble.ts:181-185
TERMINAL_REDISPATCH_PARAGRAPH = """Do not exit the shell. More supervised work arrives here as a fresh preamble
and TASK block; follow it under its new Dispatch, using that preamble's --task-id and --dispatch-id."""

CHAT_REDISPATCH_PARAGRAPH = """More supervised work arrives in this chat as a fresh preamble and TASK
block; follow it under its new Dispatch, using that preamble's --task-id and --dispatch-id."""


def _post_done(chat: bool) -> str:
    """orca: worker-dispatch-preamble.ts:195-230 (prompt-returning agents)."""
    return f"""=== AFTER YOU SEND worker_done ===

worker_done ends your turn for this task: return to an idle prompt. Do NOT
start other work, do NOT run a sleep/poll loop, and do NOT keep calling
`{CLI} orchestration check`.

A direct instruction from the user takes precedence over this idle rule: it is
new work, so do it without the settled task or Dispatch IDs.
Never refuse a direct user request because you were a worker.

{CHAT_REDISPATCH_PARAGRAPH if chat else TERMINAL_REDISPATCH_PARAGRAPH}"""


def _sub_dispatch(chat: bool) -> str:
    """orca: worker-dispatch-preamble.ts:232-256. Left out at the deepest level, where a start would
    be refused."""
    where = "in this chat" if chat else f"in your own `{CLI} orchestration check`"
    return f"""

=== SUB-DISPATCH ===
If the task asks for helper workers, start them here. They report to you: their
questions, escalations, and worker_done arrive {where}, next to
your coordinator's mail.

```sh
  {CLI} orchestration worker-start --spec "<sub-task>" --worktree current --agent <agent>
  # Answer a helper's question by its message ID:
  {CLI} orchestration reply --id <message_id> --body "<answer>"
```

Wait until every helper has settled (worker_done, a failed start, stop, or
abandon) before reporting your own, and name any that failed. Nesting is
capped; your helpers may not be able to start helpers of their own."""


def build_dispatch_preamble(
    *,
    task_id: str,
    dispatch_id: str,
    task_spec: str,
    chat: bool = False,
    unread_mail: bool = False,
    helpers: bool = False,
) -> str:
    """The worker's first prompt: who it is, how to ask and report, then the TASK block. helpers: it
    may start workers of its own (the nesting limit). orca: worker-dispatch-preamble.ts:124-178."""
    surface = "chat" if chat else "terminal"
    if chat:
        check = "  # Messages for this task arrive next, one at a time.\n\n" if unread_mail else ""
    else:
        comment = (
            "Messages for this task are waiting; read them"
            if unread_mail
            else "When pepo says you have messages, read them"
        )
        check = f"  # {comment}:\n  {CLI} orchestration check\n\n"
    ids = f"--task-id {task_id} --dispatch-id {dispatch_id}"
    header = f"""{DISPATCH_PREAMBLE_PREFIX} You are a dispatched worker.
Your coordinator receives mail you send with no recipient.
{DISPATCH_TASK_ID_MARKER} {task_id}
Your dispatch ID is: {dispatch_id}

The coordinator cannot see this {surface}. Reach it with the `{CLI} orchestration` commands
below: ask, report a blocker, and finish with one worker_done; it needs no progress mail unless
the task asks. Use task-update --note for progress.
{AGENT_MAIL_ANSWER_RULE}
Do only this task, yourself: no subagents or helper workers unless the task asks.

=== CLI COMMANDS ===

```sh
{check}  # Ask the coordinator, then end your turn; pepo wakes you with the answer.
  # Never use a local question prompt such as AskUserQuestion; the
  # coordinator cannot see or answer it.
  {CLI} orchestration ask --question "<your question>"

  # Blocked, and the coordinator must act before you can continue:
  {CLI} orchestration send --type escalation --subject "Blocked: <reason>" --body "<details>" {ids}

  # Finish: send exactly once. --body is three sentences: what you did, what
  # you found, what is left. --outcome failed means only that you could not
  # finish (e.g. no access to the repo). Finished work is succeeded even when
  # results are bad (e.g. tests found bugs); list the problems in --body.
  # You are done when it confirms; if it fails, follow the recovery it prints.
  {CLI} orchestration send --type worker_done --subject "<short status>" --body "<3-sentence summary: what you did, what you found, what's left>" {ids} --outcome succeeded

  # Optional passive progress for long runs:
  # {CLI} orchestration task-update --note "<status>"
```

{_post_done(chat)}{_sub_dispatch(chat) if helpers else ""}"""
    return f"{header}\n\n{DISPATCH_TASK_MARKER}\n{task_spec}"


# ------------------------------------------------------------------ reading a preamble back


def is_dispatch_prompt(prompt: object) -> bool:
    """True when `prompt` is a worker preamble pepo wrote (build_dispatch_preamble).
    orca: tmp/orca/src/shared/orchestration/workers/orca-dispatch-status-prompt.ts:23-41"""
    return isinstance(prompt, str) and prompt.lstrip().startswith(DISPATCH_PREAMBLE_PREFIX)


def dispatch_task_id(prompt: object) -> str | None:
    """The task id a worker preamble names, or None.
    orca: tmp/orca/src/shared/agent-status/presentation/agent-row-primary-text.ts:93-108"""
    if not isinstance(prompt, str) or not is_dispatch_prompt(prompt):
        return None
    for line in prompt.splitlines():
        line = line.strip()
        if line.startswith(DISPATCH_TASK_ID_MARKER):
            words = line[len(DISPATCH_TASK_ID_MARKER) :].split()
            return words[0] if words else None
    return None


def dispatch_task_preview(prompt: object) -> str | None:
    """The first non-blank line of a worker preamble's TASK block, or None. Only a marker on a
    line of its own counts: a task spec may quote it.
    orca: tmp/orca/src/shared/agent-status/presentation/agent-row-primary-text.ts:110-134 and
    orca-dispatch-status-prompt.ts:112-133"""
    if not isinstance(prompt, str) or not is_dispatch_prompt(prompt):
        return None
    lines = prompt.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == DISPATCH_TASK_MARKER)
    except StopIteration:
        return None
    for line in lines[start + 1 :]:
        words = " ".join(line.split())
        if words:
            return words
    return None


# ------------------------------------------------------------------ mail formatting

BANNER_WIDTH = 60
SEPARATOR = "─" * BANNER_WIDTH


_FRAME = re.compile(r"^\s*(?:─{2,}|\[(?:Reply|Payload|To give this worker)\b|--- Orchestration)")


def _inside(words: str) -> str:
    """A sender's words cannot look like the frame pepo puts around a message: a body could else
    carry a second, invented "From: OWNER" message (orca appends it as it is)."""
    return "\n".join(f"> {ln}" if _FRAME.match(ln) else ln for ln in words.splitlines())


def format_message_banner(msg: Message) -> str:
    """One message as an agent reads it (orca: message-formatting.ts:136-210, current authority)."""
    pr = msg.priority.value if hasattr(msg.priority, "value") else str(msg.priority)
    tag = " [URGENT]" if pr == "urgent" else " [HIGH]" if pr == "high" else ""
    mtype = msg.type.value if hasattr(msg.type, "value") else str(msg.type)
    # orca prints only the handle (message-formatting.ts:159-162); its worker ids carry the
    # worktree path, pepo's are opaque, so pepo names the sender's worktree
    where = f" in worktree {msg.from_worktree_name}" if msg.from_worktree_name else ""
    lines = [
        f"──── From: {msg.from_handle.upper()} ({msg.from_handle}){where}{tag} ({mtype}) ────",
        f"Subject: {' '.join(msg.subject.split())}",
    ]
    if msg.body:
        lines.append(_inside(msg.body))
    if msg.payload:
        lines.append(f"[Payload: {json.dumps(msg.payload, ensure_ascii=False)}]")
    report = finished_report_dispatch(msg)
    if report:
        # orca: message-formatting.ts:196-204 (replyActionLine), a finished task's report offers its
        # follow-up instead of a reply its worker would never read
        # every banner names its message: after a restart that tells mail from other queued words
        lines.append(f"[Report {msg.id}. {REPORT_FOLLOW_UP} {follow_up_command(report)}]")
    else:
        lines.append(f"[Reply: {CLI} orchestration reply --id {msg.id} --body '...']")
    lines.append(SEPARATOR)
    return "\n".join(lines)


# orca: tmp/orca/src/shared/orchestration/mailbox/orchestration-report-follow-up.ts:43-78
REPORT_FOLLOW_UP = "To give this worker more work:"


def follow_up_command(dispatch_id: str) -> str:
    return f"{CLI} orchestration send --to dispatch:{dispatch_id} --subject '...' --body '...'"


def finished_report_dispatch(msg: Message) -> str | None:
    """The Dispatch a worker_done settled, or None for any other mail (a later report of a finished
    worker is stored as plain mail, so its worker is answered like anyone)."""
    if msg.type != "worker_done":
        return None
    did = (msg.payload or {}).get("dispatch_id")
    return did if isinstance(did, str) and did else None


def passive_note_next(task_id: str) -> str:
    """orca: worker-status-note.ts:142-149"""
    return (
        f"Recorded as passive progress note on task {task_id}; NOT delivered as mail and did not"
        f' wake your coordinator. Use `{CLI} orchestration task-update --note "..."` for passive'
        " updates, or send `--type question`, `--type escalation`, or `--type worker_done` when"
        " your coordinator must act."
    )


def finished_report_reply_refusal(dispatch_id: str) -> str:
    """orca: orchestration-report-follow-up.ts:84-89"""
    return (
        f"The task behind this report (Dispatch {dispatch_id}) finished, so a reply would never"
        f" reach its worker; nothing was sent. {REPORT_FOLLOW_UP} {follow_up_command(dispatch_id)}."
        " To just acknowledge the report, do nothing."
    )


def format_messages_for_injection(messages: list[Message]) -> str:
    """orca: message-formatting.ts:213-220"""
    if not messages:
        return ""
    banners = "\n\n".join(format_message_banner(m) for m in messages)
    return f"\n--- Orchestration Messages ({len(messages)}) ---\n{banners}\n---\n"


def format_message_pointer(count: int, message_ids: list[str] | None = None) -> str:
    """The one line typed into a terminal agent (orca: message-formatting.ts:227-240). Newlines
    are dropped: a newline would submit the prompt early; the caller presses Enter."""
    noun = "message" if count == 1 else "messages"
    if message_ids:
        noun += f" ({', '.join(message_ids)})"
    return f"You have {count} orchestration {noun}. Run `{CLI} orchestration check`."


_POINTER = re.compile(r"^Youhave\d+orchestrationmessages?(\([^()]*\))?\.Run`\S+`\.$")


def is_message_pointer(words: str) -> bool:
    """`words` is only a pointer line, however the prompt it sits in wraps it."""
    return bool(words) and _POINTER.match("".join(words.split())) is not None


# ------------------------------------------------------------------ mail that is not read yet


def describe_hold(recipient: str, hold: Hold) -> str | None:
    """The warning of a send whose mail waits, or None when nothing is wrong.
    orca: tmp/orca/src/main/runtime/orchestration/mailbox/delivery-hold/
    mailbox-delivery-hold.ts:136-192"""
    match hold.kind:
        case "stopping":
            return (
                f"Queued. The message waits for {recipient}'s current turn to end (10 seconds at"
                " most), then is delivered as normal mail."
            )
        case "prompt":
            return (
                f"Queued. {recipient} is at a prompt that needs a person; delivery is held while it"
                " stays open."
            )
        case "draft":
            return (
                f"Queued. {recipient}'s terminal has typed text that is not sent yet; delivery is"
                " held until it is sent or cleared."
            )
        case "blocked":
            why = f" ({hold.detail})" if hold.detail else ""
            return f"Queued. {recipient} is blocked{why}; delivery is held until that clears."
        case "starting":
            return f"Queued. {recipient} is still starting; delivery waits until it is ready."
        case "unverified":
            return (
                f"Queued. {recipient} is working and {CLI} can't see its prompt; delivery waits"
                " until it can, or until its turn ends."
            )
        case "behind-prompt":
            return (
                f"Queued behind an open prompt; {recipient} sees it after the prompt is answered."
            )
        case "unsupported":
            return (
                f"Queued. {CLI} can't notify the agent in {recipient}. The message waits until that"
                f" agent runs `{CLI} orchestration check` itself; if it needs the message sooner,"
                " tell the user."
            )
        case "gone":
            return (
                f"Queued, but {recipient} is closed, so no one reads it there. Start or continue a"
                " worker instead, or tell the user."
            )
    return None  # unread: the line already typed there brings this message too


_IMMEDIATE_REASONS = {  # orca: mailbox-delivery-hold.ts:225-240
    "busy": "it is busy with an active turn",
    "unread": "it is busy with an active turn",
    "unverified": "it is busy with an active turn",
    "starting": "it has not settled at its prompt",
    "stopping": "it is stopping its current turn",
    "prompt": "it is waiting at a prompt that needs a person",
    "draft": "its terminal has unsent typed text",
    "behind-prompt": "it is waiting behind an open prompt",
    "gone": "it is not attached to a live session or terminal",
    "unsupported": f"{CLI} cannot verify that its agent is idle and taking input",
}


def describe_immediate_refusal(recipient: str, hold: Hold) -> str:
    """orca: mailbox-delivery-hold.ts:242-260"""
    if hold.kind == "blocked":
        why = f"it is blocked ({hold.detail or 'a startup dialog'})"
    else:
        why = _IMMEDIATE_REASONS[hold.kind]
    return (
        f"Immediate delivery to {recipient} was refused because {why}. Use default queued delivery,"
        " --interrupt, or wait until it is idle. No message was sent."
    )


# orca: tmp/orca/src/main/runtime/orchestration/workers/reports/unread-worker-mail-bounce.ts:16-20,
# 112-118
BOUNCE_SUBJECTS = {
    "ended": "Mail did not reach the ended worker",
    "held": "Queued mail has not reached the worker",
    "closed": "Mail did not reach a closed agent",  # pepo: a coordinator's terminal
}


def describe_bounce(
    kind: str, who: str, dispatch_id: str | None, count: int, latest: str, reason: str
) -> str:
    noun = "message" if count == 1 else "messages"
    label = f'{count} queued {noun} (latest: "{latest}")'
    if kind == "held":
        return (
            f"{label} for {who} {'is' if count == 1 else 'are'} still unread: {reason} Check or stop"
            f" the worker (`{CLI} orchestration worker-stop --dispatch {dispatch_id}`), or wait if"
            " recovery is expected."
        )
    kept = (
        f"The mail is kept for your next send to dispatch:{dispatch_id}."
        if dispatch_id
        else f"Read it with `{CLI} orchestration inbox --terminal {who}`."
    )
    return f"{who} ended before reading {label}. {kept}"


def mail_display(m: Message) -> dict[str, Any]:
    """What the chat screen shows for a mail banner (contracts v2.6): the words, not the
    "──── From:" / "[Payload: ...]" / "[Reply: ...]" lines the agent reads."""
    return pepo_display("mail", m.subject, m.body or m.subject)


# orca: worker-turn-stop-wording.ts:11-22 (the reasons pepo can observe)
WORKER_STOP_SUBJECTS = {
    "finished": "Worker stopped without reporting",
    "errored": "Worker stopped on an error without reporting",
    "exited": "Worker exited without reporting",
    "lost": "Worker lost without reporting",
    "needs-input": "Worker is waiting on a prompt",
    "start-failed": "Worker couldn't start",
    "never-ready": "Worker never became ready",
    "start-unconfirmed": "Worker's brief may not have been submitted",
}

LAST_OUTPUT_MAX_CHARS = 2_000


def _what_stopped(reason: str, task_id: str, cause: str | None) -> str:
    if reason == "exited":
        why = cause or "process ended"
        return f"The worker exited ({why}) without sending worker_done for task {task_id}."
    if reason == "lost":
        why = cause or "cause unknown"
        return f"The worker is gone ({why}) without sending worker_done for task {task_id}."
    if reason == "start-failed":
        return f"The worker couldn't start task {task_id}: {cause or 'its start failed'}"
    if reason == "needs-input":
        return (
            "The worker is stopped at a prompt that needs a person (approval or a question) while"
            f" running task {task_id}."
        )
    if reason == "never-ready":
        return f"The worker never became ready for task {task_id}: {cause or 'no sign of it'}."
    if reason == "start-unconfirmed":
        return (
            f"pepo restarted while it gave the worker task {task_id}, so the brief may not have been"
            " submitted: it may still be waiting in its prompt."
        )
    how = "on an error " if reason == "errored" else ""
    return f"The worker ended its turn {how}without sending worker_done for task {task_id}."


def describe_stop(
    reason: str,
    *,
    task_id: str,
    dispatch_id: str,
    last_output: str | None,
    cause: str | None = None,
    settled: str | None = None,
    restarts_on_mail: bool = False,
    has_output: bool = True,
) -> str:
    """Body of the automatic escalation. orca: worker-turn-stop-wording.ts:150-326 describeStop and
    describeNextStep, the parts whose facts pepo has. settled: the Dispatch's status now;
    restarts_on_mail: a chat whose turn was cut, which a message starts again."""
    lines = [_what_stopped(reason, task_id, cause)]
    send = (
        f"`{CLI} orchestration send --to dispatch:{dispatch_id} --subject '<topic>'"
        " --body '<guidance>'`"
    )
    # named also when the Task is ready again: the retry keeps its failure count
    start = f"{CLI} orchestration worker-start --task {task_id} --retry-of {dispatch_id}"
    stop = f"`{CLI} orchestration worker-stop --dispatch {dispatch_id}`"
    if settled == "circuit_broken":
        lines.append(
            "Its Dispatch is closed as failed, and its task has failed too many times to be"
            " retried automatically. Tell the user."
        )
    elif settled == "failed":
        lines.append(
            f"Its Dispatch is closed as failed. Start it again with `{start}` and the same"
            " placement and agent, or tell the user."
        )
    elif restarts_on_mail:
        lines.append(
            "The Dispatch is still open and its chat keeps its history. A message restarts it:"
            f" {send}. Or stop the worker, then retry it or tell the user."
        )
    elif reason == "needs-input":
        lines.append(
            "A message does not answer it: a person must, where the worker runs. The Dispatch is"
            f" still open; stop the worker with {stop} and retry it if it stays stuck."
        )
    elif reason in ("never-ready", "start-unconfirmed"):
        lines.append(
            "The Dispatch is still open: if it starts or reports, it settles normally. If its screen"
            " shows a sign-in, trust or other prompt, tell the user to answer it there. If it is"
            f" stuck, stop it with {stop}, then retry it with `{start}`."
        )
    elif reason in ("exited", "lost", "start-failed"):
        lines.append(f"Stop the worker with {stop}, then retry it with `{start}` or tell the user.")
    else:
        lines.append(
            f"The Dispatch is still open. Answer it with {send}, or stop the worker with {stop} and"
            " retry it."
        )
    if reason == "finished":
        lines.append(
            "If it is idle on purpose, leave it: its later idle turns are not reported until you"
            " write to it."
        )
    output = (last_output or "").strip()
    if output:
        if len(output) > LAST_OUTPUT_MAX_CHARS:
            output = f"…{output[-LAST_OUTPUT_MAX_CHARS:]}"
        label = {
            "needs-input": "It asks",
            "never-ready": "Worker's screen",
            "start-unconfirmed": "Worker's screen",
        }.get(reason, "Last output")
        lines.append(f"{label}: {output}")
    if has_output:
        lines.append(f"Full output: `{CLI} orchestration worker-read --dispatch {dispatch_id}`")
    return "\n".join(lines)


def brief_display(title: str | None, spec: str) -> dict[str, Any]:
    """What the chat screen shows for a brief given to an open chat worker: the work, not the
    preamble."""
    return pepo_display("mail", title or "New task", spec)

"""automations.create / automations.edit params -> an Automation. Parsing lives in the daemon, so
the CLI and the TUI agree (contracts/rpc.py AutomationCreateParams).

Rules ported from orca's CLI (tmp/orca/src/cli/specs/automations.ts:63-81):
- --trigger and --on together are refused (make two automations);
- --on, --once, --runs-in and --results-to are for bot automations only;
- --results-to thread needs --runs-in new, and is the default for one only events start;
- a wait's --by is after now and within WAIT_MAX_DEADLINE_MS (tmp/orca/src/shared/
  automation-once.ts:221-233).
Who may write: the owner, or a bot's own chat for that bot (created_by "bot-chat:<id>").
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pepo.agents.launch_policy import default_agent
from pepo.contracts.automations import (
    DEFAULT_MISSED_RUN_GRACE_MINUTES,
    NAME_MAX,
    PRECHECK_MAX_TIMEOUT_S,
    PROMPT_MAX,
    WAIT_MAX_DEADLINE_MS,
    Automation,
    BotTarget,
    EventTrigger,
    Once,
    Precheck,
    ProjectTarget,
    ResultsTo,
)
from pepo.contracts.connectors import KIND_LABEL
from pepo.contracts.rpc import (
    AutomationCreateParams,
    AutomationEditParams,
    ErrorCode,
    RpcError,
)
from pepo.contracts.runtime import CallContext, DaemonContext
from pepo.settings import read_settings

from . import schedule as sch
from .store import new_automation_id
from .triggers import TriggerError, check_trigger

# tmp/orca/src/shared/connector-bot-linear-contract.ts LINEAR_ISSUE_KEY_PATTERN
LINEAR_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$")
LINEAR_URL = re.compile(r"linear\.app/[^/]+/issue/([A-Za-z][A-Za-z0-9]*-\d+)")
POST_KINDS = ("slack", "telegram", "discord")


def bad(msg: str, **data: Any) -> RpcError:
    return RpcError(ErrorCode.INVALID_PARAMS, msg, data or None)


@dataclass
class Actor:
    """Who is writing: the owner (bot None) or a bot from its own chat."""

    bot_id: str | None = None
    bot_chat_id: str | None = None

    @property
    def created_by(self) -> str:
        return f"bot-chat:{self.bot_chat_id}" if self.bot_chat_id else "owner"


def actor_of(daemon: DaemonContext, cc: CallContext) -> Actor:
    if cc.is_owner:
        return Actor()
    if cc.caller.startswith(("bot-chat:", "chat:")) and daemon.has_service("bots"):
        found = daemon.service("bots").bot_of_caller(cc.caller)
        if found is not None:
            bot, bc = found
            return Actor(bot_id=bot.id, bot_chat_id=bc.id)
    raise RpcError(
        ErrorCode.REFUSED,
        "only the owner or a bot's own chat can change automations",
        {"code": "not_owner", "caller": cc.caller},
    )


def check_actor_may_edit(actor: Actor, a: Automation) -> None:
    if actor.bot_id is None:
        return
    if a.bot is None or a.bot.bot_id != actor.bot_id:
        raise RpcError(
            ErrorCode.REFUSED,
            "a bot changes only its own automations",
            {"code": "not_owner", "automation": a.id},
        )


def _bots(daemon: DaemonContext) -> Any:
    if not daemon.has_service("bots"):
        raise RpcError(ErrorCode.UNAVAILABLE, "bots are not running")
    return daemon.service("bots")


def resolve_bot_id(daemon: DaemonContext, ref: str | None, actor: Actor) -> str:
    if ref in (None, "", "self"):
        if actor.bot_id:
            return actor.bot_id
        raise bad("which bot? pass --bot <name>")
    bot = _bots(daemon).get_bot(ref)
    if actor.bot_id and bot.id != actor.bot_id:
        raise RpcError(
            ErrorCode.REFUSED,
            "a bot acts only as itself; it cannot make automations for another bot",
            {"code": "not_owner"},
        )
    return str(bot.id)


def _bot_chat(daemon: DaemonContext, bot_id: str, ref: str) -> str:
    r = daemon.store.conn.execute(
        "SELECT id, bot_id, closed_at FROM bot_chats WHERE id=? OR chat_session_id=?", (ref, ref)
    ).fetchone()
    if r is None or r["bot_id"] != bot_id:
        raise RpcError(ErrorCode.NOT_FOUND, f"no chat {ref} for that bot")
    if r["closed_at"] is not None:
        raise RpcError(ErrorCode.REFUSED, "that chat is closed", {"code": "chat_closed"})
    return str(r["id"])


def resolve_project(daemon: DaemonContext, ref: str) -> dict[str, Any]:
    r = daemon.store.conn.execute(
        "SELECT * FROM projects WHERE id=? OR name=? OR path=? ORDER BY created_at LIMIT 1",
        (ref, ref, ref.rstrip("/")),
    ).fetchone()
    if r is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"no project {ref}")
    return dict(r)


def resolve_worktree(daemon: DaemonContext, project_id: str, ref: str) -> str:
    r = daemon.store.conn.execute(
        "SELECT id, archived_at FROM worktrees WHERE project_id=? AND (id=? OR name=? OR path=?)",
        (project_id, ref, ref, ref.rstrip("/")),
    ).fetchone()
    if r is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"no worktree {ref} in that project")
    if r["archived_at"] is not None:
        raise RpcError(ErrorCode.REFUSED, "that worktree is archived")
    return str(r["id"])


def _hub(daemon: DaemonContext) -> Any | None:
    return daemon.service("connectors") if daemon.has_service("connectors") else None


def parse_results_to(daemon: DaemonContext, bot_id: str, value: str) -> ResultsTo:
    """chat | thread | none | channel:<connector id>:<channel id> | channel:<channel id> (the
    bot's only Slack/Telegram/Discord connector) | linear:<ENG-123 or issue link>."""
    v = value.strip()
    low = v.lower()
    if low in ("chat", "thread", "none"):
        return ResultsTo(kind=low)  # type: ignore[arg-type]
    hub = _hub(daemon)
    if low.startswith("channel:"):
        rest = v.split(":", 1)[1]
        conn_id, _, ref = rest.partition(":")
        if not ref:
            conn_id, ref = "", rest
            if hub is None:
                raise bad("connectors are not running; name the connector: channel:<id>:<channel>")
            mine = [c for c in hub.list(bot_id) if c.kind in POST_KINDS]
            if len(mine) != 1:
                raise bad(
                    "say which connector: --results-to channel:<connector id>:<channel id> "
                    "(see `pepo connectors list`)"
                )
            conn_id = mine[0].id
        if not ref:
            raise bad("--results-to channel:<connector id>:<channel id>")
        label = ref
        if hub is not None:
            try:
                conf = hub.get(conn_id)
            except Exception:
                raise RpcError(ErrorCode.NOT_FOUND, f"no connector {conn_id}") from None
            if conf.bot_id != bot_id:
                raise RpcError(ErrorCode.REFUSED, "that connector belongs to another bot")
            label = f"{ref} ({KIND_LABEL.get(conf.kind, conf.kind)})"
        return ResultsTo(kind="channel", connector=conn_id, ref=ref, label=label)
    if low.startswith("linear:"):
        ref = v.split(":", 1)[1].strip()
        m = LINEAR_URL.search(ref)
        key = (m.group(1) if m else ref).upper()
        if not LINEAR_KEY.match(key):
            raise bad("--results-to linear:<issue> takes a key like ENG-123 or an issue link")
        return ResultsTo(kind="linear_issue", ref=key, label=key)
    raise bad(
        "--results-to takes chat, thread, none, channel:<connector id>:<channel id> or "
        "linear:<ENG-123>"
    )


def _check_react(react: bool | None, runs_in: str, results: ResultsTo) -> None:
    """--let-bot-react only means something for results to the Home Chat from a run in its own
    chat (# tmp/orca/src/main/bots/bot-run-result-note.ts:31-36); --no-let-bot-react is always
    fine."""
    if react and (runs_in != "new" or results.kind != "chat"):
        raise bad("--let-bot-react goes with --runs-in new and --results-to chat")


def results_text(a: Automation) -> str | None:
    """What `show` prints as "results to:" (orca: create and show print it)."""
    if a.bot is None:
        return None
    rt = a.bot.results_to
    if rt.kind == "chat":
        if a.bot.runs_in == "chat":
            return "results to: its chat"
        # tmp/orca/src/renderer/src/i18n/locales/en.json:29282 (letBotReactHelp) and
        # tmp/orca/src/shared/bots/bot-automation-result-note.ts:39 (notRead), in pepo's words
        if a.bot.let_bot_react:
            return "results to: the bot's Home Chat (each result starts a turn so the bot can act)"
        return (
            "results to: the bot's Home Chat (as a note; the bot reads it with your next message)"
        )
    if rt.kind == "thread":
        return "results to: the thread the event came from"
    if rt.kind == "none":
        return "results to: nowhere (the run's chat only)"
    return f"results to: {rt.label or rt.ref}"


def _text(name: str, value: str, cap: int) -> str:
    v = value.strip()
    if not v:
        raise bad(f"{name} is empty")
    if len(v) > cap:
        raise bad(f"{name} is longer than {cap} characters")
    return v


def _zone(tz: str | None) -> str:
    name = tz or sch.local_zone_name()
    try:
        sch.zone(name)
    except sch.ScheduleError as e:
        raise bad(str(e)) from None
    return name


def _triggers(on: list[EventTrigger]) -> list[EventTrigger]:
    seen: set[str] = set()
    out = []
    for i, tr in enumerate(on):
        try:
            check_trigger(tr)
        except TriggerError as e:
            raise bad(str(e)) from None
        if not tr.id or tr.id in seen:
            tr = tr.model_copy(update={"id": f"trg_{i}_{len(seen)}"})
        seen.add(tr.id)
        out.append(tr)
    return out


def _precheck(command: str | None, timeout: int | None, old: Precheck | None) -> Precheck | None:
    if command is None and timeout is None:
        return old
    if command == "":
        return None
    cmd = command if command is not None else (old.command if old else None)
    if cmd is None:
        raise bad("--precheck-timeout needs a --precheck command")
    t = timeout if timeout is not None else (old.timeout_s if old else None)
    if t is not None and not 1 <= t <= PRECHECK_MAX_TIMEOUT_S:
        raise bad(f"--precheck-timeout takes 1-{PRECHECK_MAX_TIMEOUT_S} seconds")
    return Precheck(command=cmd) if t is None else Precheck(command=cmd, timeout_s=t)


def _once_by(by: int, created_at: int, now: int) -> Once:
    if by <= now or by <= created_at:
        raise bad("A wait needs a --by time after now.")
    if by > created_at + WAIT_MAX_DEADLINE_MS:
        raise bad("--by must be within 360 days.")
    return Once(by=by)


def _schedule(
    trigger: str, time: str | None, day: int | None, tz: str, now: int
) -> tuple[str | None, str | None]:
    try:
        kind, expr = sch.parse_trigger(trigger, time=time, day=day, timezone=tz, now=now)
    except sch.ScheduleError as e:
        raise bad(str(e)) from None
    return (expr, None) if kind == "rrule" else (None, expr)


def _check_time_flags(trigger: str | None, time: str | None, day: int | None) -> None:
    if (time or day is not None) and not (trigger and trigger.strip().lower() in sch.PRESETS):
        raise bad("--time and --day go with a preset --trigger (hourly, daily, weekdays, weekly)")


def next_run(a: Automation, now: int) -> int | None:
    s = sch.schedule_of(rrule=a.rrule, cron=a.cron, dtstart=a.dtstart, timezone=a.timezone)
    if not a.enabled or s is None:
        return None
    return s.next_after(now)


def build_create(
    daemon: DaemonContext, actor: Actor, p: AutomationCreateParams, now: int
) -> Automation:
    name = _text("--name", p.name, NAME_MAX)
    prompt = _text("--prompt", p.prompt, PROMPT_MAX)
    bot_ref = p.bot or ("self" if actor.bot_id and not p.project else None)
    if bool(bot_ref) == bool(p.project):
        raise bad("Pass exactly one of --bot or --project.")
    tz = _zone(p.timezone)
    dtstart = sch.floor_minute(now)
    _check_time_flags(p.trigger, p.time, p.day)
    is_wait = p.once or p.once_by is not None
    rrule = cron = None
    if p.trigger:
        if p.on:
            raise bad("--trigger and --on cannot be combined; make two automations.")
        if is_wait:
            raise bad("A wait (--once) runs on its event or at --by, not on a --trigger.")
        rrule, cron = _schedule(p.trigger, p.time, p.day, tz, now)
    elif not p.on and p.once_by is None:
        raise bad("Give a --trigger, --on events, or --once --by <time>.")
    grace = p.missed_run_grace_minutes
    if grace is not None and grace < 0:
        raise bad("--missed-run-grace-minutes is 0 or more")
    bot_t = proj_t = None
    once = None
    on: list[EventTrigger] = []
    if bot_ref:
        bot_id = resolve_bot_id(daemon, bot_ref, actor)
        chat_id = _bot_chat(daemon, bot_id, p.chat) if p.chat else None
        runs_in = p.runs_in or ("chat" if chat_id else "new")
        if runs_in == "new" and chat_id:
            raise bad("--chat goes with --runs-in chat")
        if runs_in == "chat" and chat_id is None and actor.bot_chat_id and actor.bot_id == bot_id:
            chat_id = actor.bot_chat_id  # a chat that makes one keeps its results (orca: CLI note)
        on = _triggers(p.on)
        default = "thread" if on and not (rrule or cron) and runs_in == "new" else "chat"
        results = parse_results_to(daemon, bot_id, p.results_to or default)
        if results.kind == "thread" and runs_in != "new":
            raise bad("--results-to thread needs --runs-in new")
        if is_wait:
            once = _once_by(p.once_by, now, now) if p.once_by is not None else Once()
        _check_react(p.let_bot_react, runs_in, results)
        bot_t = BotTarget(
            bot_id=bot_id,
            runs_in=runs_in,
            chat_id=chat_id,
            results_to=results,
            let_bot_react=bool(p.let_bot_react),
        )
    else:
        assert p.project is not None
        for flag, val in (
            ("--runs-in", p.runs_in),
            ("--chat", p.chat),
            ("--results-to", p.results_to),
        ):
            if val:
                raise bad(f"{flag} is for bot automations")
        if p.let_bot_react is not None:
            raise bad("--let-bot-react is for bot automations")
        if p.on or is_wait:
            raise bad("--on and --once are for bot automations")
        if actor.bot_id:
            raise RpcError(ErrorCode.REFUSED, "a bot cannot make project automations")
        proj = resolve_project(daemon, p.project)
        mode = "existing" if p.worktree else p.workspace_mode
        wt = resolve_worktree(daemon, proj["id"], p.worktree) if p.worktree else None
        if mode == "existing" and wt is None:
            raise bad("--workspace-mode existing needs --workspace <worktree>")
        proj_t = ProjectTarget(
            project_id=proj["id"],
            # not named: Settings > Agents "Default agent" (Auto, or Blank Terminal = Auto here)
            agent=p.agent
            if "agent" in p.model_fields_set
            else default_agent(read_settings(daemon.paths)),
            mode=p.mode,
            workspace_mode=mode,
            worktree_id=wt,
            base_branch=p.base_branch,
            model=p.model,
        )
    a = Automation(
        id=new_automation_id(),
        name=name,
        prompt=prompt,
        bot=bot_t,
        project=proj_t,
        rrule=rrule,
        cron=cron,
        dtstart=dtstart,
        timezone=tz,
        once=once,
        on=on,
        precheck=_precheck(p.precheck or None, p.precheck_timeout_s, None),
        enabled=p.enabled,
        missed_run_grace_minutes=DEFAULT_MISSED_RUN_GRACE_MINUTES if grace is None else grace,
        created_by=actor.created_by,
        created_at=now,
        updated_at=now,
    )
    return a.model_copy(update={"next_run_at": next_run(a, now)})


def apply_edit(
    daemon: DaemonContext, a: Automation, p: AutomationEditParams, now: int
) -> Automation:
    upd: dict[str, Any] = {}
    reschedule = False
    if p.name is not None:
        upd["name"] = _text("--name", p.name, NAME_MAX)
    if p.prompt is not None:
        upd["prompt"] = _text("--prompt", p.prompt, PROMPT_MAX)
    tz = a.timezone
    if p.timezone is not None:
        tz = _zone(p.timezone)
        upd["timezone"] = tz
        reschedule = True
    _check_time_flags(p.trigger, p.time, p.day)
    rrule, cron = a.rrule, a.cron
    if p.trigger is not None:
        if p.trigger.strip().lower() in ("", "none"):
            rrule = cron = None
        else:
            if a.once is not None:
                raise bad("A wait (--once) runs on its event or at --by, not on a --trigger.")
            rrule, cron = _schedule(p.trigger, p.time, p.day, tz, now)
            upd["dtstart"] = sch.floor_minute(now)
        upd["rrule"], upd["cron"] = rrule, cron
        reschedule = True
    on = a.on
    if p.on is not None:
        if a.bot is None and p.on:
            raise bad("--on is for bot automations")
        on = _triggers(p.on)
        upd["on"] = on
    if (rrule or cron) and on:
        raise bad("--trigger and --on cannot be combined; make two automations.")
    if not (rrule or cron) and not on and a.once is None:
        raise bad("Then it would never run: keep a --trigger or --on events.")
    if p.once_by is not None:
        if a.once is None:
            raise bad("--by is for a wait (--once)")
        upd["once"] = _once_by(p.once_by, a.created_at, now)
    if p.precheck is not None or p.precheck_timeout_s is not None:
        upd["precheck"] = _precheck(p.precheck, p.precheck_timeout_s, a.precheck)
    if p.enabled is not None and p.enabled != a.enabled:
        upd["enabled"] = p.enabled
        reschedule = True
    if p.missed_run_grace_minutes is not None:
        if p.missed_run_grace_minutes < 0:
            raise bad("--missed-run-grace-minutes is 0 or more")
        upd["missed_run_grace_minutes"] = p.missed_run_grace_minutes
    if (
        p.runs_in is not None
        or p.chat is not None
        or p.results_to is not None
        or p.let_bot_react is not None
    ):
        if a.bot is None:
            raise bad("--runs-in, --chat, --results-to and --let-bot-react are for bot automations")
        bt = a.bot
        chat_id = _bot_chat(daemon, bt.bot_id, p.chat) if p.chat else bt.chat_id
        runs_in = p.runs_in or ("chat" if p.chat else bt.runs_in)
        if runs_in == "new":
            chat_id = None
        results = (
            parse_results_to(daemon, bt.bot_id, p.results_to) if p.results_to else bt.results_to
        )
        if results.kind == "thread" and runs_in != "new":
            raise bad("--results-to thread needs --runs-in new")
        _check_react(p.let_bot_react, runs_in, results)
        react = bt.let_bot_react if p.let_bot_react is None else p.let_bot_react
        upd["bot"] = bt.model_copy(
            update={
                "runs_in": runs_in,
                "chat_id": chat_id,
                "results_to": results,
                "let_bot_react": react,
            }
        )
    out = a.model_copy(update=upd)
    if reschedule:
        out = out.model_copy(update={"next_run_at": next_run(out, now)})
    return out

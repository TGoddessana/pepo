"""Event rules (`on`): what starts a bot automation, and whether one ConnectorEvent matches.

orca matched rules in Orca Cloud (tmp/orca/src/shared/automation-event-triggers.ts:89-137 for the
rule shape); pepo hears the services itself, so the daemon matches here. A rule narrows by:
  in     places: Slack/Discord channel ids, Telegram chat ids, GitHub "owner/name", Linear team keys
  text_contains  case-insensitive, on the event's text
  label  github/linear `labeled` only, any case
  from   people, "<kind>:<id>" (a bare id means the rule's own source)

`--on` takes orca's form, `"slack.mentioned in=C0123,C0456 contains=deploy from=U07"`
(tmp/orca/src/cli/specs/automations.ts:77), or the short form `slack:mentioned[:C0123,C0456]`.
"""

from __future__ import annotations

import secrets
import shlex
from typing import Any

from pepo.contracts.automations import EVENT_KINDS, EventTrigger
from pepo.contracts.connectors import ConnectorEvent

LABEL_EVENTS = frozenset({"labeled"})


class TriggerError(ValueError):
    pass


def options_text() -> str:
    return "; ".join(f"{src}: {', '.join(evs)}" for src, evs in EVENT_KINDS.items())


def check_kind(source: str, event: str) -> None:
    if source not in EVENT_KINDS:
        raise TriggerError(f"Unknown event source {source!r}; use one of {', '.join(EVENT_KINDS)}.")
    if event not in EVENT_KINDS[source]:
        raise TriggerError(
            f"{source} has no event {event!r}; it has {', '.join(EVENT_KINDS[source])}."
        )


def _people(source: str, value: str) -> list[str]:
    out = []
    for p in (x.strip() for x in value.split(",")):
        if not p:
            continue
        p = p.lstrip("@")
        out.append(p if ":" in p else f"{source}:{p}")
    return out


def parse_on(spec: str) -> EventTrigger:
    """One `--on` value -> an EventTrigger with a fresh id."""
    try:
        words = shlex.split(spec)
    except ValueError as e:
        raise TriggerError(f"Cannot read --on {spec!r}: {e}") from None
    if not words:
        raise TriggerError("Empty --on. Use source.event, e.g. slack.mentioned.")
    head, rest = words[0], words[1:]
    places: list[str] | None = None
    if "." in head.split(":", 1)[0]:
        source, _, event = head.partition(".")
    else:
        parts = head.split(":", 2)
        if len(parts) < 2:
            raise TriggerError(f"Use source.event or source:event[:in], not {head!r}.")
        source, event = parts[0], parts[1]
        if len(parts) == 3 and parts[2]:
            places = [x for x in parts[2].split(",") if x]
    source, event = source.strip().lower(), event.strip().lower()
    check_kind(source, event)
    data: dict[str, Any] = {"id": f"trg_{secrets.token_hex(6)}", "source": source, "event": event}
    if places:
        data["in"] = places
    for w in rest:
        key, sep, value = w.partition("=")
        if not sep:
            raise TriggerError(f"--on filter {w!r} must be key=value (in, contains, label, from).")
        key = key.strip().lower()
        if key == "in":
            data["in"] = [x for x in value.split(",") if x]
        elif key == "contains":
            data["text_contains"] = value
        elif key == "label":
            if event not in LABEL_EVENTS:
                raise TriggerError("label= only fits a labeled event.")
            data["label"] = value
        elif key == "from":
            data["from"] = _people(source, value)
        else:
            raise TriggerError(f"Unknown --on filter {key!r}; use in, contains, label or from.")
    return EventTrigger.model_validate(data)


def check_trigger(tr: EventTrigger) -> None:
    check_kind(tr.source, tr.event)
    if tr.label and tr.event not in LABEL_EVENTS:
        raise TriggerError("label only fits a labeled event.")


def describe_trigger(tr: EventTrigger) -> str:
    out = f"{tr.source}.{tr.event}"
    if tr.in_:
        out += " in=" + ",".join(tr.in_)
    if tr.text_contains:
        out += f" contains={shlex.quote(tr.text_contains)}"
    if tr.label:
        out += f" label={tr.label}"
    if tr.from_:
        out += " from=" + ",".join(tr.from_)
    return out


def _places(ev: ConnectorEvent) -> set[str]:
    out: set[str] = set()
    pl = ev.place
    if pl is not None:
        out.update(x for x in (pl.channel, pl.workspace, pl.thread, pl.label) if x)
        if ev.source == "linear" and pl.label and "-" in pl.label:
            out.add(pl.label.split("-", 1)[0])  # "ENG-123" -> team key ENG
    for k in ("team_key", "repo", "channel", "chat_id", "guild_id"):
        v = ev.data.get(k)
        if isinstance(v, str | int):
            out.add(str(v))
    return {x.casefold() for x in out}


def matches(tr: EventTrigger, ev: ConnectorEvent) -> bool:
    if tr.source != ev.source or tr.event != ev.event:
        return False
    if tr.in_ and not ({x.casefold() for x in tr.in_} & _places(ev)):
        return False
    if tr.text_contains and tr.text_contains.casefold() not in (ev.text or "").casefold():
        return False
    if tr.label and (ev.label or "").casefold() != tr.label.casefold():
        return False
    if tr.from_:
        if ev.person is None:
            return False
        who = {ev.person.asker.casefold(), f"{ev.source}:{ev.person.id}".casefold()}
        if not any(p.casefold() in who for p in tr.from_):
            return False
    return True


def event_key(ev: ConnectorEvent | dict[str, Any]) -> str:
    """One key per source event, so a repeat (a resend, a poll overlap) starts nothing new."""
    e = ev if isinstance(ev, ConnectorEvent) else ConnectorEvent.model_validate(ev)
    if e.data.get("key"):
        return str(e.data["key"])
    ident = e.data.get("id") or e.data.get("message_id") or e.data.get("ts") or e.at
    where = e.place.key if e.place else ""
    return f"{e.connector_id}|{e.source}|{e.event}|{where}|{ident}"

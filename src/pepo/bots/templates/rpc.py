"""bot.template.list / bot.template.get (v2.3, lane N). Loaded through pepo.bots.rpc. Reads for
anyone connected; bot.create with `template` is in core_rpc."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, rpc_method

from . import Template, get_template, list_templates, template_soul


def as_record(t: Template, *, soul: bool = False) -> rpc.BotTemplate:
    return rpc.BotTemplate(
        id=t.id,
        name=t.name,
        category=t.category,
        description=t.description,
        soul=template_soul(t.name, t) if soul else None,
        # v2.6 "Comes with" (orca: BotTemplateComesWith.tsx:87-100, a schedule row is its time
        # and what it does, an event row its trigger)
        watches=t.watches or None,
        does=t.does or None,
        reports=t.reports or None,
        first_chat=t.first_chat or None,
        connectors=list(t.connectors),
        schedules=[f"{s.when}: {s.what}" for s in t.schedules],
        events=[e.name for e in t.events],
        example=list(t.example),
    )


@rpc_method("bot.template.list")
async def template_list(cc: CallContext, p: rpc.Empty) -> Any:
    return rpc.BotTemplateList(templates=[as_record(t) for t in list_templates()])


@rpc_method("bot.template.get")
async def template_get(cc: CallContext, p: rpc.BotTemplateRef) -> Any:
    t = get_template(p.id)
    if t is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"no template {p.id!r}", {"template": p.id})
    return as_record(t, soul=True)

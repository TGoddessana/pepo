"""skills.* handlers (lane I). The same library the CLI uses locally, with the daemon's paths."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, rpc_method

from . import library


@rpc_method("skills.list")
async def skills_list(cc: CallContext, p: rpc.Empty) -> Any:
    return rpc.SkillList(skills=library.list_skills(cc.daemon.paths))


@rpc_method("skills.get")
async def skills_get(cc: CallContext, p: rpc.SkillRef) -> Any:
    return rpc.SkillBody(name=p.name, body=library.guide(p.name))


@rpc_method("skills.install")
async def skills_install(cc: CallContext, p: rpc.SkillInstallParams) -> Any:
    if not cc.is_person:
        # it writes into the user's own agent folders (docs/08 section 8, item 3)
        raise RpcError(ErrorCode.REFUSED, "only a person in pepo's app can install skills")
    return rpc.SkillInstalled(
        installed=library.install(cc.daemon.paths, p.names, p.agents, p.replace)
    )

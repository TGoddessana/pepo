"""mcp.* handlers, service('mcp') (contracts v2.13, docs/11 section 5).

Changing the list is the owner's call: an MCP server is a program the agents will run, so an
agent pepo launched may read the list and may not add to it.
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts import r2_data as r2
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .service import McpService


async def setup(daemon: DaemonContext) -> None:
    svc = McpService(daemon)
    daemon.register_service("mcp", svc)
    # like orca's startMcpAgentFileSync: bring the agents' files in line once at start, when
    # pepo has servers of its own (a pepo with an empty list writes nothing anywhere)
    if svc.has_servers():
        svc.start_sync()


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("mcp"):
        daemon.service("mcp").shutdown()


def _svc(cc: CallContext) -> McpService:
    try:
        return cc.daemon.service("mcp")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "mcp service not running") from None


def _owner(cc: CallContext) -> McpService:
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "only the owner can change MCP servers")
    return _svc(cc)


@rpc_method("mcp.list")
async def mcp_list(cc: CallContext, p: c.McpListParams) -> Any:
    return await _svc(cc).state(p.project_id)


@rpc_method("mcp.sync")
async def mcp_sync(cc: CallContext, p: c.McpListParams) -> Any:
    return await _owner(cc).state(p.project_id, sync=True)


@rpc_method("mcp.add")
async def mcp_add(cc: CallContext, p: c.McpAddParams) -> Any:
    return await _owner(cc).add(p)


@rpc_method("mcp.update")
async def mcp_update(cc: CallContext, p: c.McpUpdateParams) -> Any:
    return await _owner(cc).update(p)


@rpc_method("mcp.remove")
async def mcp_remove(cc: CallContext, p: c.McpRef) -> Any:
    return await _owner(cc).remove(p)


@rpc_method("mcp.import")
async def mcp_import(cc: CallContext, p: c.McpImportParams) -> Any:
    return await _owner(cc).import_(p)


@rpc_method("mcp.connect")
async def mcp_connect(cc: CallContext, p: r2.McpConnectParams) -> Any:
    # asked by the bridge an agent runs (`pepo mcp connect`), so not the owner alone. The
    # answer holds the server's secrets: it goes to that one caller on pepo's own socket (0600,
    # the same user), exactly what the agent's own config file would have held without a bridge.
    return await _svc(cc).connection(p)


@rpc_method("mcp.catalog")
async def mcp_catalog(cc: CallContext, p: c.Nothing) -> Any:
    return _svc(cc).catalog()


@rpc_method("mcp.sign-in")
async def mcp_sign_in(cc: CallContext, p: c.McpRef) -> Any:
    return await _owner(cc).sign_in(p.id)


@rpc_method("mcp.sign-in-cancel")
async def mcp_sign_in_cancel(cc: CallContext, p: c.McpRef) -> Any:
    return await _owner(cc).sign_in_cancel(p.id)


@rpc_method("mcp.sign-out")
async def mcp_sign_out(cc: CallContext, p: c.McpRef) -> Any:
    return await _owner(cc).sign_out(p.id)

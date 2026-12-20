"""Scene 16 on a real daemon: the CLI dies after it sent worker-start, then retries the request."""

from __future__ import annotations

import asyncio
import json

from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon

from .test_e2e import fast_fake, rows, setup_project, wait_for  # noqa: F401


async def test_a_lost_connection_starts_one_worker(tmp_path, fast_fake):  # noqa: F811
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            wt = await setup_project(client, tmp_path)
            params = {
                "spec": "hello",
                "agent": "fake",
                "project_id": wt["project_id"],
                "worktree_name": "lobster",
                "request_id": "req_lost",
            }
            _, writer = await asyncio.open_unix_connection(str(sock))
            call = {"jsonrpc": "2.0", "id": 1, "method": "orchestration.worker-start"}
            writer.write(json.dumps({**call, "params": params}).encode() + b"\n")
            await writer.drain()
            await wait_for(
                lambda: rows(daemon, "SELECT * FROM mutation_receipts"), what="the request"
            )
            writer.transport.abort()  # no answer read

            res = await client.call("orchestration.worker-start", params)
            (d,) = rows(daemon, "SELECT * FROM dispatch_contexts")
            assert res["dispatch"]["id"] == d["id"] and res["worktree_id"]
            assert len(rows(daemon, "SELECT * FROM agent_sessions")) == 1
            again = await client.call("orchestration.worker-start", params)
            assert again["agent_session_id"] == res["agent_session_id"]
            shown = await client.call("orchestration.request-show", {"request_id": "req_lost"})
            assert shown["state"] == "completed"
        finally:
            await client.close()

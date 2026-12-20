"""Async attach client: one connection per attached terminal (rpc.py, terminal.attach).

    conn = await AttachConnection.open(terminal_id, cols=120, rows=36)
    while (f := await conn.read_frame()) is not None:
        kind, payload = f          # FRAME_DATA output bytes, FRAME_EXIT {"exit_code"}
    await conn.send_input(b"ls\\r"); await conn.resize(100, 30); await conn.detach()

Used by the pyte widget (lane D). `pepo attach` (lane C) may use it or the blocking FrameDecoder.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from pepo.contracts.frames import (
    FRAME_DATA,
    FRAME_EXIT,
    encode,
    encode_history_request,
    encode_resize,
    read_frame,
)
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import RpcError

from .client import LIMIT, DaemonNotRunning, _hello_params


class AttachConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, result: Any):
        self.reader = reader
        self.writer = writer
        self.result = result
        self.closed = False

    @classmethod
    async def open(
        cls,
        terminal_id: str,
        *,
        cols: int,
        rows: int,
        redraw: str = "auto",
        readonly: bool = False,
        socket_path: Path | None = None,
        client: str = "attach",
    ) -> AttachConnection:
        path = socket_path or PepoPaths.from_env().socket
        try:
            reader, writer = await asyncio.open_unix_connection(str(path), limit=LIMIT)
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise DaemonNotRunning(str(path)) from e

        async def rpc(req_id: int, method: str, params: dict[str, Any]) -> Any:
            req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            writer.write(json.dumps(req).encode() + b"\n")
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    raise DaemonNotRunning("connection closed")
                msg = json.loads(line)
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    e = msg["error"]
                    raise RpcError(e["code"], e["message"], e.get("data"))
                return msg.get("result")

        await rpc(1, "system.hello", _hello_params(client))
        result = await rpc(
            2,
            "terminal.attach",
            {
                "terminal_id": terminal_id,
                "cols": cols,
                "rows": rows,
                "redraw": redraw,
                "readonly": readonly,
            },
        )
        return cls(reader, writer, result)

    async def read_frame(self) -> tuple[bytes, bytes] | None:
        if self.closed:
            return None
        return await read_frame(self.reader)

    async def send_input(self, data: bytes) -> None:
        await self._send(encode(FRAME_DATA, data))

    async def resize(self, cols: int, rows: int) -> None:
        await self._send(encode_resize(cols, rows))

    async def request_history(self, before: int | None, limit: int) -> None:
        """Ask for scrollback lines; the answer arrives as a FRAME_HISTORY frame."""
        await self._send(encode_history_request(before, limit))

    async def detach(self) -> None:
        if self.closed:
            return
        try:
            await self._send(encode(FRAME_EXIT))
        except (ConnectionError, RuntimeError):
            pass
        self.closed = True
        self.writer.close()

    async def _send(self, frame: bytes) -> None:
        if self.closed:
            return
        self.writer.write(frame)
        await self.writer.drain()

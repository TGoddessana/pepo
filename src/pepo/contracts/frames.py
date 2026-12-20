"""Binary frames used after terminal.attach (see rpc.py module docstring).

frame = 1 byte type + 4 byte big-endian length + payload. Shared by the daemon (lane C), the
`pepo attach` client (lane C) and the pyte widget (lane D). Stdlib only (no pydantic), so fast
clients such as `pepo attach` can import it.
"""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # asyncio costs ~10 MB at import; `pepo attach` never needs it
    import asyncio

FRAME_DATA = b"d"
FRAME_RESIZE = b"r"
FRAME_EXIT = b"x"
# Scrollback (lines that left the top of the main screen), asked for on the attach stream so the
# answer is ordered with the output: every line counted before the answer reached the client
# before it. client -> daemon: JSON {"before": seq | null, "limit": n}; daemon -> client: JSON
# {"start", "lines", "first", "total", "limit", "clears"}. See rpc.py, terminal.attach.
FRAME_HISTORY = b"h"
HISTORY_PAGE_MAX = 2000  # lines per answer at most

HEADER = struct.Struct(">cI")
MAX_FRAME = 16 * 1024 * 1024

__all__ = [
    "FRAME_DATA",
    "FRAME_EXIT",
    "FRAME_HISTORY",
    "FRAME_RESIZE",
    "HISTORY_PAGE_MAX",
    "HEADER",
    "encode",
    "encode_history_request",
    "encode_resize",
    "read_frame",
    "FrameDecoder",
]


def encode(kind: bytes, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, len(payload)) + payload


def encode_resize(cols: int, rows: int) -> bytes:
    return encode(FRAME_RESIZE, json.dumps({"cols": cols, "rows": rows}).encode())


def encode_history_request(before: int | None, limit: int) -> bytes:
    return encode(FRAME_HISTORY, json.dumps({"before": before, "limit": limit}).encode())


async def read_frame(reader: asyncio.StreamReader) -> tuple[bytes, bytes] | None:
    """Next (kind, payload), or None at EOF."""
    import asyncio

    try:
        head = await reader.readexactly(HEADER.size)
    except asyncio.IncompleteReadError:
        return None
    kind, n = HEADER.unpack(head)
    if n > MAX_FRAME:
        raise ValueError(f"frame too large: {n}")
    try:
        payload = await reader.readexactly(n) if n else b""
    except asyncio.IncompleteReadError:
        return None
    return kind, payload


class FrameDecoder:
    """Incremental decoder for blocking/selector code: feed bytes, get complete frames."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[bytes, bytes]]:
        self._buf += data
        out: list[tuple[bytes, bytes]] = []
        while len(self._buf) >= HEADER.size:
            kind, n = HEADER.unpack_from(self._buf)
            if n > MAX_FRAME:
                raise ValueError(f"frame too large: {n}")
            if len(self._buf) < HEADER.size + n:
                break
            payload = bytes(self._buf[HEADER.size : HEADER.size + n])
            del self._buf[: HEADER.size + n]
            out.append((kind, payload))
        return out


def resize_payload(payload: bytes) -> tuple[int, int]:
    d: dict[str, Any] = json.loads(payload)
    return int(d["cols"]), int(d["rows"])

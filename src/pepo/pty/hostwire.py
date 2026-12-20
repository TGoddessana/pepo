"""Wire format between the daemon and `pepo ptyhost` (pepo.pty.host). Stdlib only: the host imports
this and nothing heavy, so it stays a few MB.

This is a private protocol between two pepo processes, not a client contract (contracts/frames.py
is the client one). Shape follows orca's thin PTY host (tmp/orca/native/orca-terminal-host/
README.md:36-44, "pty-bridge-v1"): a length-prefixed frame with a kind byte, JSON for commands and
events, raw bytes for PTY data.

frame = u32 BE payload length + u8 kind + payload

daemon -> host
  CMD_JSON   {"id": n|null, "op": ..., ...}        (id null: no reply wanted)
  CMD_WRITE  u8 tid length + tid + bytes for the PTY
host -> daemon
  EVT_JSON   reply {"id": n, "ok": true, ...} | {"id": n, "error": "..."}
             event {"event": "exit", "tid": ..., "code": int|null}
  EVT_DATA   u8 tid length + tid + bytes from the PTY

ops: hello, resume, spawn, resize, signal, forget, list, shutdown (see pepo.pty.host).
`hello` and `shutdown` keep their shape across HOST_PROTOCOL bumps so a newer daemon can always
retire an older host.
"""

from __future__ import annotations

import json
import struct

TYPE_CHECKING = False  # not `from typing import ...`: typing costs memory in the host

if TYPE_CHECKING:  # the host imports this module: keep typing and pathlib out of it
    from pathlib import Path
    from typing import Any

HOST_PROTOCOL = 1

CMD_JSON = 0x01
CMD_WRITE = 0x02
EVT_JSON = 0x81
EVT_DATA = 0x82

HEADER = struct.Struct(">IB")
MAX_FRAME = 16 * 1024 * 1024


def encode(kind: int, payload: bytes) -> bytes:
    return HEADER.pack(len(payload), kind) + payload


def encode_json(kind: int, obj: dict[str, Any]) -> bytes:
    return encode(kind, json.dumps(obj, separators=(",", ":")).encode())


def encode_data(kind: int, tid: str, data: bytes) -> bytes:
    t = tid.encode()
    return encode(kind, bytes([len(t)]) + t + data)


def split_data(payload: bytes) -> tuple[str, bytes]:
    n = payload[0]
    return payload[1 : 1 + n].decode(), payload[1 + n :]


def parse(buf: bytearray) -> list[tuple[int, bytes]]:
    """Take every complete frame off the front of `buf` (in place)."""
    out: list[tuple[int, bytes]] = []
    pos = 0
    while len(buf) - pos >= HEADER.size:
        n, kind = HEADER.unpack_from(buf, pos)
        if n > MAX_FRAME:
            raise ValueError(f"host frame too large: {n}")
        end = pos + HEADER.size + n
        if len(buf) < end:
            break
        out.append((kind, bytes(buf[pos + HEADER.size : end])))
        pos = end
    if pos:
        del buf[:pos]
    return out


def host_socket(daemon_socket: Path) -> Path:
    """The host's socket sits next to the daemon's (short temp dirs in tests, ~/.pepo/run else),
    so one PEPO_SOCKET means one daemon and one host."""
    return daemon_socket.with_name(f"{daemon_socket.stem}-ptyhost.sock")


def host_lockfile(daemon_socket: Path) -> Path:
    return daemon_socket.with_name(f"{daemon_socket.stem}-ptyhost.pid")


def sync_call(sock_path: Path, op: str, timeout: float = 5.0, **params: Any) -> dict[str, Any]:
    """One request on a fresh connection, without claiming the controller (CLI: list, shutdown).
    Raises OSError when no host answers."""
    import socket

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        s.sendall(encode_json(CMD_JSON, {"id": 1, "op": op, **params}))
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                raise ConnectionError("pty host closed the connection")
            buf += chunk
            for kind, payload in parse(buf):
                if kind != EVT_JSON:
                    continue
                msg = json.loads(payload)
                if msg.get("id") == 1:
                    return msg
    finally:
        s.close()

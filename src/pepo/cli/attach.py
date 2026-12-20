"""`pepo attach <terminal_id>`: put this tty in raw mode and stream a daemon terminal into it.

The app runs it full screen for `Ctrl+] a` (mouse, images, OSC 52 reach the real terminal), and it
works from any terminal on its own. Startup must be fast: stdlib only, no pydantic. `python -m pepo.cli.attach <id>` skips the `pepo` entry point (which imports every CLI
group) and starts in ~30 ms.

- stdin is forwarded raw; SIGWINCH sends a resize frame,
- Ctrl+] detaches, in all three encodings (raw 0x1d, CSI-u `ESC[93;5u`, modifyOtherKeys
  `ESC[27;5;93~`; P0 S1 bug 7),
- on exit, SIGHUP or SIGTERM (closed window, tmux kill-pane) the tty is restored and the pane's
  terminal modes are reset (S1 bug 8),
- when the terminal exits, prints one line and exits with the child's exit code.
"""

from __future__ import annotations

import argparse
import sys

# pepo.contracts.frames is stdlib only (contracts 1.4), so importing it keeps startup fast
from pepo.contracts.frames import FRAME_DATA, FRAME_EXIT, FRAME_RESIZE  # noqa: F401

DETACH_KEYS = (b"\x1d", b"\x1b[93;5u", b"\x1b[27;5;93~")
# Turn off what an agent may have turned on in this pane: SGR, mouse, focus, paste, app cursor,
# modifyOtherKeys, kitty keyboard stack, alt screen, scroll region; show the cursor.
RESET_MODES = (
    b"\x1b[0m\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l\x1b[?1004l"
    b"\x1b[?2004l\x1b[?2031l\x1b[?1l\x1b[?7h\x1b[>4m\x1b[<99u\x1b[?1049l\x1b[r\x1b[?25h"
)
CLEAR = b"\x1b[H\x1b[2J"


def _socket_path() -> str:
    # mirrors pepo.contracts.paths.PepoPaths.socket without importing pepo.contracts
    import os

    if os.environ.get("PEPO_SOCKET"):
        return os.environ["PEPO_SOCKET"]
    home = os.environ.get("PEPO_HOME") or os.path.join(os.path.expanduser("~"), ".pepo")
    return os.path.join(os.path.expanduser(home), "run", "pepo.sock")


def _frame(kind: bytes, payload: bytes = b"") -> bytes:
    import struct

    return kind + struct.pack(">I", len(payload)) + payload


def _find_detach(data: bytes) -> int:
    idx = [i for i in (data.find(k) for k in DETACH_KEYS) if i != -1]
    return min(idx) if idx else -1


def run_attach(terminal_id: str, *, readonly: bool = False, redraw: str = "auto") -> int:
    import json
    import os
    import selectors
    import signal
    import socket
    import struct
    import termios
    import tty

    fd_in = sys.stdin.fileno()
    fd_out = sys.stdout.fileno()
    try:
        size = os.get_terminal_size(fd_out)
        cols, rows = size.columns, size.lines
    except OSError:
        cols, rows = 80, 24

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(_socket_path())
    except OSError:
        print(
            "pepo: the daemon is not running. Start it with `pepo daemon start`.", file=sys.stderr
        )
        return 3
    hello: dict = {"client": "attach"}
    if os.environ.get("PEPO_CALLER"):
        hello["caller"] = os.environ["PEPO_CALLER"]
        hello["token"] = os.environ.get("PEPO_CALLER_TOKEN")
    params = {
        "terminal_id": terminal_id,
        "cols": cols,
        "rows": rows,
        "redraw": redraw,
        "readonly": readonly,
    }
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "system.hello", "params": hello},
        {"jsonrpc": "2.0", "id": 2, "method": "terminal.attach", "params": params},
    ]
    sock.sendall(b"".join(json.dumps(r).encode() + b"\n" for r in reqs))
    buf = b""
    while True:
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                print("pepo: the daemon closed the connection", file=sys.stderr)
                return 1
            buf += chunk
        line, _, buf = buf.partition(b"\n")
        msg = json.loads(line)
        if msg.get("id") != 2:
            continue
        if "error" in msg:
            print(f"pepo: {msg['error'].get('message')}", file=sys.stderr)
            return 2
        break

    out = os.fdopen(os.dup(fd_out), "wb", buffering=0)

    def write_out(b: bytes) -> None:
        view = memoryview(b)
        while view:
            try:
                n = out.write(view)
            except BlockingIOError:
                continue
            view = view[n or 0 :]

    is_tty = os.isatty(fd_in)
    saved = termios.tcgetattr(fd_in) if is_tty else None
    rpipe, wpipe = os.pipe()
    os.set_blocking(wpipe, False)
    pending: list[int] = []

    def on_signal(signum: int, _frame) -> None:
        pending.append(signum)
        try:
            os.write(wpipe, b"!")
        except OSError:
            pass

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGWINCH, signal.SIGHUP, signal.SIGTERM)}
    if is_tty:
        tty.setraw(fd_in)
    if redraw in ("winch", "none"):
        write_out(b"\x1b[0m" + CLEAR)  # no snapshot coming: start from a blank pane

    sel = selectors.DefaultSelector()
    sel.register(sock, selectors.EVENT_READ, "sock")
    sel.register(fd_in, selectors.EVENT_READ, "stdin")
    sel.register(rpipe, selectors.EVENT_READ, "sig")

    notice = f"[detached from {terminal_id}]"
    code = 0
    clear = True
    head = struct.Struct(">cI")

    def send(frame: bytes) -> None:
        try:
            sock.sendall(frame)
        except OSError:
            pass

    try:
        done = False
        while not done:
            for key, _ in sel.select():
                if key.data == "sig":
                    os.read(rpipe, 64)
                    while pending:
                        s = pending.pop(0)
                        if s == signal.SIGWINCH:
                            try:
                                sz = os.get_terminal_size(fd_out)
                            except OSError:
                                continue
                            payload = json.dumps({"cols": sz.columns, "rows": sz.lines}).encode()
                            send(_frame(FRAME_RESIZE, payload))
                        else:  # SIGHUP / SIGTERM: detach cleanly
                            send(_frame(FRAME_EXIT))
                            done = True
                elif key.data == "stdin":
                    try:
                        data = os.read(fd_in, 4096)
                    except OSError:
                        data = b""
                    if not data:
                        send(_frame(FRAME_EXIT))
                        done = True
                        break
                    i = _find_detach(data)
                    if i != -1:
                        if i and not readonly:
                            send(_frame(FRAME_DATA, data[:i]))
                        send(_frame(FRAME_EXIT))
                        done = True
                        break
                    if not readonly:
                        send(_frame(FRAME_DATA, data))
                else:
                    chunk = sock.recv(256 * 1024)
                    if not chunk:
                        notice, code, done = "[pepo: the daemon closed the connection]", 1, True
                        break
                    buf += chunk
                    while len(buf) >= head.size:
                        kind, n = head.unpack_from(buf)
                        if len(buf) < head.size + n:
                            break
                        payload = buf[head.size : head.size + n]
                        buf = buf[head.size + n :]
                        if kind == FRAME_DATA:
                            write_out(payload)
                        elif kind == FRAME_EXIT:
                            try:
                                ec = json.loads(payload).get("exit_code")
                            except ValueError:
                                ec = None
                            code = ec if isinstance(ec, int) else 1
                            notice = f"[terminal {terminal_id} exited with code {ec}]"
                            clear = False
                            done = True
                            break
    finally:
        sel.close()
        sock.close()
        if saved is not None:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, saved)
        write_out(RESET_MODES + (CLEAR if clear else b"\r\n") + notice.encode() + b"\r\n")
        for s, h in old.items():
            signal.signal(s, h)
        os.close(rpipe)
        os.close(wpipe)
    return code


def _cmd(args: argparse.Namespace) -> int:
    return run_attach(args.terminal_id, readonly=args.readonly, redraw=args.redraw)


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("terminal_id")
    p.add_argument("--readonly", action="store_true", help="watch only; input is not sent")
    p.add_argument(
        "--redraw",
        default="auto",
        choices=["auto", "snapshot", "winch", "none"],
        help="how the screen is restored on attach (default: snapshot + resize nudge)",
    )


def register(subparsers) -> None:
    p = subparsers.add_parser(
        "attach", help="attach this terminal to a daemon terminal (Ctrl+] detaches)"
    )
    add_arguments(p)
    p.set_defaults(func=_cmd)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pepo attach")
    add_arguments(ap)
    return _cmd(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())

"""`pepo mcp connect <server>`: the bridge an agent runs to reach a server pepo holds.

orca hands most agents its servers this way (`orca mcp connect`, tmp/orca/src/main/mcp-servers/
agent-files/mcp-connect-bridge.ts:27-55): the agent's own config names only the bridge command,
and what the server needs (its command and environment, or its address, headers and the token
of pepo's own sign-in) stays with pepo. The bridge asks the daemon for the connection each time
it starts (McpServerConnection, tmp/orca/src/shared/mcp-servers/mcp-servers.ts:137-145):

- off (the server is off for this agent or this workspace, or it is gone): the bridge is a
  server with no tools, so the agent starts cleanly and simply has nothing from it
  (mcp-no-tools-server.ts);
- a command: the bridge becomes that command (exec), with the environment pepo keeps;
- an address: each JSON-RPC message from the agent's stdin is POSTed to it (MCP "Streamable
  HTTP": a JSON answer, or an event stream of answers), with the session id the server gave. A
  401 asks the daemon once for a fresh token before it is reported to the agent. Once the
  agent has finished the handshake the bridge also opens the server's standalone event stream
  (a GET with `Accept: text/event-stream`) and passes on what the server sends by itself:
  list-changed notices, progress, and requests of its own. A server without one answers 405
  and the bridge leaves it at that. orca gets the same from the MCP SDK's Streamable HTTP
  transport (mcp-http-bridge.ts:95-104).

A redirect is followed only on the server's own origin (pepo.httpguard): the headers hold the
person's keys and pepo's token, and urllib would hand them to whatever host a redirect names
(the fetch() under orca's transport drops Authorization when a redirect leaves the origin).

The connection carries secrets, so nothing of it is logged or printed: stdout belongs to the
protocol, and stderr gets one plain line when the bridge cannot go on.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any, BinaryIO

from pepo import httpguard

PROTOCOL = "2025-06-18"
TIMEOUT_S = 300
# the standalone event stream: how long the handshake waits to learn whether the server has one,
# and how often a stream that ended is opened again before the bridge gives it up
LISTEN_OPEN_WAIT_S = 2.0
LISTEN_RETRY_S = 1.0
LISTEN_MAX_FAILURES = 5


def _write(out: BinaryIO, message: Any) -> None:
    out.write(json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
    out.flush()


def _messages(stdin: BinaryIO) -> Iterator[Any]:
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue


def serve_no_tools(stdin: BinaryIO, stdout: BinaryIO, name: str = "pepo") -> int:
    """An MCP server with nothing in it (orca serveNoTools)."""
    for message in _messages(stdin):
        if not isinstance(message, dict) or "id" not in message:
            continue  # a notification
        method = message.get("method")
        if method == "initialize":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            result: Any = {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": name, "version": "0"},
            }
        elif method == "tools/list":
            result = {"tools": []}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        elif method == "ping":
            result = {}
        else:
            _write(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": "Method not found"},
                },
            )
            continue
        _write(stdout, {"jsonrpc": "2.0", "id": message["id"], "result": result})
    return 0


def _sse(body: BinaryIO) -> Iterator[Any]:
    """The JSON of each `data:` event of an event stream."""
    data: list[str] = []
    for raw in body:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            text = "\n".join(data)
            data = []
            try:
                yield json.loads(text)
            except ValueError:
                continue
    if data:
        try:
            yield json.loads("\n".join(data))
        except ValueError:
            pass


def _is_initialized(message: Any) -> bool:
    return isinstance(message, dict) and message.get("method") == "notifications/initialized"


class HttpBridge:
    """stdio on one side, one HTTP MCP server on the other."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        reconnect: Callable[[], dict[str, Any]] | None = None,
        label: str = "this server",
    ):
        self.url = url
        self.headers = dict(headers)
        self.reconnect = reconnect
        self.label = label
        self.session: str | None = None
        self.version: str | None = None
        self._moved_away = False  # the last redirect that was not followed named another host
        self._out_lock = threading.Lock()  # the answers and the server's own messages share stdout
        self._listener: threading.Thread | None = None
        self._listen_sock: Any = None
        self._closed = threading.Event()

    def _emit(self, out: BinaryIO, message: Any) -> None:
        with self._out_lock:
            if not self._closed.is_set():
                _write(out, message)

    # -- the server's standalone event stream

    def _open_stream(self, last_id: str | None) -> Any:
        headers = {"Accept": "text/event-stream", **self.headers}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        if last_id:
            headers["Last-Event-ID"] = last_id
        req = urllib.request.Request(self.url, headers=headers, method="GET")
        return httpguard.same_origin().open(req, timeout=TIMEOUT_S)

    def _listen(self, out: BinaryIO, opened: threading.Event) -> None:
        last_id: str | None = None
        failures = 0
        while not self._closed.is_set() and failures < LISTEN_MAX_FAILURES:
            try:
                res = self._open_stream(last_id)
            except urllib.error.HTTPError:
                break  # 405: this server has no such stream (or it refuses: nothing to listen to)
            except (urllib.error.URLError, TimeoutError, OSError):
                failures += 1
                opened.set()
                self._closed.wait(LISTEN_RETRY_S)
                continue
            kind = (res.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in kind:
                res.close()
                break
            raw = getattr(getattr(res, "fp", None), "raw", None)
            self._listen_sock = getattr(raw, "_sock", None)
            opened.set()
            got = False
            data: list[str] = []
            try:
                for line_bytes in res:
                    line = line_bytes.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("id:"):
                        last_id = line[3:].strip() or last_id
                    elif line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                    elif not line and data:
                        text, data = "\n".join(data), []
                        try:
                            message = json.loads(text)
                        except ValueError:
                            continue
                        got = True
                        self._emit(out, message)
            except (TimeoutError, OSError, ValueError):
                pass  # an idle stream timed out or the bridge is closing: open it again or stop
            finally:
                self._listen_sock = None
            failures = 0 if got else failures + 1
            self._closed.wait(LISTEN_RETRY_S)
        opened.set()

    def _start_listening(self, out: BinaryIO) -> None:
        if self._listener is not None or self._closed.is_set():
            return
        opened = threading.Event()
        self._listener = threading.Thread(
            target=self._listen, args=(out, opened), name="pepo-mcp-events", daemon=True
        )
        self._listener.start()
        # a server without the stream says so at once; one that has it never holds up the agent
        opened.wait(LISTEN_OPEN_WAIT_S)

    def _post(self, message: Any) -> tuple[int, Any, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        req = urllib.request.Request(
            self.url, data=json.dumps(message).encode(), headers=headers, method="POST"
        )
        try:
            res = httpguard.same_origin().open(req, timeout=TIMEOUT_S)
        except urllib.error.HTTPError as e:
            if 300 <= e.code < 400:
                # a redirect that was not followed: say whether it names another host
                where = urllib.parse.urljoin(self.url, (e.headers or {}).get("Location") or "")
                try:
                    self._moved_away = httpguard.origin(where) != httpguard.origin(self.url)
                except ValueError:
                    self._moved_away = True
            return e.code, None, ""
        session = res.headers.get("Mcp-Session-Id")
        if session:
            self.session = session
        return res.status, res, (res.headers.get("Content-Type") or "").lower()

    def _fail(self, out: BinaryIO, message: Any, text: str) -> None:
        for one in message if isinstance(message, list) else [message]:
            if isinstance(one, dict) and "id" in one and "method" in one:
                error = {"code": -32001, "message": text}
                self._emit(out, {"jsonrpc": "2.0", "id": one["id"], "error": error})

    def forward(self, message: Any, out: BinaryIO) -> None:
        try:
            status, res, kind = self._post(message)
            if status == 401 and self.reconnect is not None:
                fresh = self.reconnect()  # pepo refreshes its token when it can
                if fresh.get("on") and fresh.get("url"):
                    self.headers = dict(fresh.get("headers") or {})
                    status, res, kind = self._post(message)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self._fail(out, message, f"{self.label} could not be reached ({type(e).__name__}).")
            return
        if status == 401:
            self._fail(
                out, message, f"{self.label} wants a sign-in. Sign in with: pepo mcp signin <name>"
            )
            return
        if res is None and 300 <= status < 400:
            if self._moved_away:
                why = (
                    f"{self.label} redirects to another host (HTTP {status}). pepo does not send"
                    " its headers or sign-in there: change the server's address in pepo."
                )
            else:
                why = f"{self.label} answered with a redirect pepo cannot follow (HTTP {status})."
            self._fail(out, message, why)
            return
        if res is None or status >= 400:
            self._fail(out, message, f"{self.label} answered HTTP {status}.")
            return
        with res:
            if status == 202:
                if _is_initialized(message):
                    self._start_listening(out)
                return
            if "text/event-stream" in kind:
                for event in _sse(res):
                    self._seen(event)
                    self._emit(out, event)
            else:
                body = res.read()
                if not body.strip():
                    return
                try:
                    answer = json.loads(body)
                except ValueError:
                    self._fail(out, message, f"{self.label} sent an answer pepo cannot read.")
                    return
                self._seen(answer)
                self._emit(out, answer)
        if _is_initialized(message):
            self._start_listening(out)  # a server that answers a notification with 200

    def _seen(self, answer: Any) -> None:
        result = answer.get("result") if isinstance(answer, dict) else None
        if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
            self.version = result["protocolVersion"]

    def close(self) -> None:
        self._closed.set()
        sock = self._listen_sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # wakes the reader; it sees the end and stops
            except OSError:
                pass
        if self._listener is not None:
            self._listener.join(timeout=2)
        if not self.session:
            return
        req = urllib.request.Request(
            self.url, headers={**self.headers, "Mcp-Session-Id": self.session}, method="DELETE"
        )
        try:
            httpguard.same_origin().open(req, timeout=5).close()
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    def run(self, stdin: BinaryIO, stdout: BinaryIO) -> int:
        try:
            for message in _messages(stdin):
                self.forward(message, stdout)
        finally:
            self.close()
        return 0


def run(
    connect: Callable[[], dict[str, Any]],
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    execvpe: Callable[..., Any] = os.execvpe,
) -> int:
    """Bridge until the agent closes stdin. `connect()` asks the daemon (mcp.connect)."""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    try:
        connection = connect()
    except Exception as e:
        # no daemon, or a server that is gone: the agent still starts, with nothing from pepo
        detail = str(getattr(e, "message", None) or type(e).__name__)
        print(f"pepo mcp connect: {detail}", file=sys.stderr)
        return serve_no_tools(stdin, stdout)
    if not connection.get("on"):
        return serve_no_tools(stdin, stdout)
    if connection.get("command"):
        env = {**os.environ, **(connection.get("env") or {})}
        argv = [connection["command"], *(connection.get("args") or [])]
        try:
            execvpe(argv[0], argv, env)
        except OSError as e:
            print(f"pepo mcp connect: {argv[0]}: {e.strerror or e}", file=sys.stderr)
            return 127
        return 0  # only a test's stand-in for exec returns
    bridge = HttpBridge(
        connection["url"],
        connection.get("headers") or {},
        reconnect=connect,
        label=str(connection.get("name") or "this server"),
    )
    return bridge.run(stdin, stdout)

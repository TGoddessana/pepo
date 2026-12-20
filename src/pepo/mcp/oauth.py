"""pepo's own sign-in to an MCP server (OAuth), so one sign-in serves every agent.

orca signs in to a server itself when the server asks for it and hands the agents its token
through the bridge (tmp/orca/src/main/mcp-servers/mcp-host-list-sign-in.ts, McpServerSignInDialog;
the connection "carries a token ... so it's never logged", src/shared/mcp-servers/mcp-servers.ts:
137-145). pepo does the same with the steps of the MCP authorization spec:

1. Find the authorization server: the address's protected-resource metadata
   (/.well-known/oauth-protected-resource, or the one a 401's WWW-Authenticate names), then that
   server's metadata (/.well-known/oauth-authorization-server, else openid-configuration).
2. Register pepo as a public client (dynamic client registration) with a loopback redirect.
3. The person opens the authorization address in a browser (the terminal app prints it and
   opens it when it can). PKCE (S256) and a state value guard the answer.
4. A listener on 127.0.0.1 takes the one redirect, and the code is exchanged for tokens.
5. The tokens are kept in pepo's token store (the macOS keychain, or PEPO_HOME/secrets/
   tokens.json with mode 0600: pepo.connectors.tokens), under the server's id. They are
   refreshed when they expire, and removed on sign-out or when the server is removed.

Nothing here logs a token, a code or a verifier; errors name the step that failed and the HTTP
status only.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from pepo import httpguard

TIMEOUT_S = 15
SIGN_IN_WAIT_S = 300  # how long the loopback listener waits for the browser
EXPIRY_SKEW_S = 60
KEY = "oauth"  # the one value kept per server in the token store


class SignInError(Exception):
    """Why a sign-in could not go on, in words for the person. Never holds a secret."""


def store_id(server_id: str) -> str:
    return f"mcp-{server_id}"


def _request(
    url: str,
    *,
    data: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], Any]:
    """(status, JSON body or {}, response headers). POST when `data` (JSON) or `form` is given."""
    body = None
    head = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        body = json.dumps(data).encode()
        head["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        head["Content-Type"] = "application/x-www-form-urlencoded"
    if not httpguard.is_web_url(url):
        # an address out of a server's metadata: never file:, ftp: or a bare path
        raise SignInError("This server's sign-in names an address pepo will not open.")
    req = urllib.request.Request(url, data=body, headers=head)
    try:
        with httpguard.same_origin().open(req, timeout=TIMEOUT_S) as res:
            raw, status, got = res.read(1 << 20), res.status, res.headers
    except urllib.error.HTTPError as e:
        raw, status, got = e.read(1 << 16) if e.fp else b"", e.code, e.headers
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SignInError(f"{urllib.parse.urlsplit(url).netloc} could not be reached") from e
    try:
        parsed = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}, got


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass
class Endpoints:
    authorization: str
    token: str
    registration: str | None = None
    scopes: list[str] = field(default_factory=list)
    resource: str | None = None


def discover(url: str) -> Endpoints:
    """The authorization server of an MCP address (steps 1 of the module text)."""
    origin = _origin(url)
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    candidates = []
    # a 401 names the metadata directly: WWW-Authenticate: Bearer resource_metadata="..."
    try:
        status, _body, headers = _request(url, data={"jsonrpc": "2.0", "id": 0, "method": "ping"})
        challenge = headers.get("WWW-Authenticate") or "" if status == 401 else ""
        named = re.search(r'resource_metadata="([^"]+)"', challenge)
        if named:
            candidates.append(named.group(1))
    except SignInError:
        raise
    candidates += [
        f"{origin}/.well-known/oauth-protected-resource{path}",
        f"{origin}/.well-known/oauth-protected-resource",
    ]
    issuer, scopes, resource = origin, [], None
    for candidate in dict.fromkeys(candidates):
        status, meta, _h = _request(candidate)
        servers = meta.get("authorization_servers")
        if status == 200 and isinstance(servers, list) and servers:
            issuer = str(servers[0]).rstrip("/")
            scopes = [s for s in meta.get("scopes_supported") or [] if isinstance(s, str)]
            resource = meta.get("resource") if isinstance(meta.get("resource"), str) else None
            break
    issuer_path = urllib.parse.urlsplit(issuer).path.rstrip("/")
    issuer_origin = _origin(issuer)
    for candidate in (
        f"{issuer_origin}/.well-known/oauth-authorization-server{issuer_path}",
        f"{issuer_origin}/.well-known/openid-configuration{issuer_path}",
        f"{issuer}/.well-known/openid-configuration",
    ):
        status, meta, _h = _request(candidate)
        if status == 200 and meta.get("authorization_endpoint") and meta.get("token_endpoint"):
            methods = meta.get("code_challenge_methods_supported")
            if isinstance(methods, list) and "S256" not in methods:
                raise SignInError("This server's sign-in does not support PKCE (S256).")
            return Endpoints(
                authorization=str(meta["authorization_endpoint"]),
                token=str(meta["token_endpoint"]),
                registration=meta.get("registration_endpoint"),
                scopes=scopes
                or [s for s in meta.get("scopes_supported") or [] if isinstance(s, str)],
                resource=resource,
            )
    raise SignInError("This address does not describe a sign-in pepo can use (no OAuth metadata).")


def register(endpoints: Endpoints, redirect_uri: str) -> tuple[str, str | None]:
    """(client id, client secret or None) of a public client registered for this redirect."""
    if not endpoints.registration:
        raise SignInError("This server's sign-in does not let pepo register itself.")
    status, body, _h = _request(
        endpoints.registration,
        data={
            "client_name": "pepo",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    if status not in (200, 201) or not isinstance(body.get("client_id"), str):
        raise SignInError(f"The server did not register pepo for sign-in (HTTP {status}).")
    secret = body.get("client_secret")
    return body["client_id"], secret if isinstance(secret, str) and secret else None


def _tokens(body: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise SignInError("The server gave no access token.")
    expires = body.get("expires_in")
    out = {
        "access_token": access,
        "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
        "expires_at": int(time.time() + float(expires))
        if isinstance(expires, (int, float))
        else None,
    }
    return out


class Pending:
    """One sign-in under way: the address to open, and the listener waiting for its answer."""

    def __init__(self, url: str, endpoints: Endpoints):
        self.server_url = url
        self.endpoints = endpoints
        self.verifier = secrets.token_urlsafe(48)
        self.state = secrets.token_urlsafe(24)
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.done = threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if not self.path.startswith("/callback"):
                    self.send_error(404)
                    return
                ok = outer._answer(query)
                page = "You can close this tab and go back to pepo." if ok else "Sign-in failed."
                body = f"<!doctype html><title>pepo</title><p>{page}</p>".encode()
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: Any) -> None:  # the query holds the code: never logged
                pass

        if not httpguard.is_web_url(endpoints.authorization):
            raise SignInError("This server's sign-in names an address pepo will not open.")
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self.httpd.server_port}/callback"
        try:
            self.client_id, self.client_secret = register(endpoints, self.redirect_uri)
        except BaseException:
            self.httpd.server_close()  # a refused registration must not leave the port open
            raise
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "state": self.state,
            "resource": endpoints.resource or url,
        }
        if endpoints.scopes:
            params["scope"] = " ".join(endpoints.scopes)
        joiner = "&" if "?" in endpoints.authorization else "?"
        self.authorize_url = endpoints.authorization + joiner + urllib.parse.urlencode(params)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        self.httpd.timeout = 0.2
        deadline = time.monotonic() + SIGN_IN_WAIT_S
        while not self.done.is_set() and time.monotonic() < deadline:
            self.httpd.handle_request()
        if not self.done.is_set():
            self.error = "The sign-in was not finished in the browser in time."
            self.done.set()
        self.httpd.server_close()

    def _answer(self, query: dict[str, list[str]]) -> bool:
        if self.done.is_set():
            return False
        if (query.get("state") or [""])[0] != self.state:
            return False  # not the answer to this sign-in: keep waiting for the real one
        code = (query.get("code") or [""])[0]
        if not code:
            self.error = "The sign-in was refused in the browser."
            self.done.set()
            return False
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": self.verifier,
            "resource": self.endpoints.resource or self.server_url,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret
        try:
            status, body, _h = _request(self.endpoints.token, form=form)
            if status != 200:
                raise SignInError(f"The server did not accept the sign-in (HTTP {status}).")
            self.result = {
                **_tokens(body),
                "token_endpoint": self.endpoints.token,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
        except SignInError as e:
            self.error = str(e)
        self.done.set()
        return self.result is not None

    def cancel(self) -> None:
        if not self.done.is_set():
            self.error = "The sign-in was cancelled."
            self.done.set()


def refresh(saved: dict[str, Any], resource: str) -> dict[str, Any]:
    """New tokens from the refresh token; raises SignInError when the server wants a new sign-in."""
    token = saved.get("refresh_token")
    if not isinstance(token, str) or not token:
        raise SignInError("The sign-in expired.")
    form = {
        "grant_type": "refresh_token",
        "refresh_token": token,
        "client_id": str(saved.get("client_id") or ""),
        "resource": resource,
    }
    if saved.get("client_secret"):
        form["client_secret"] = str(saved["client_secret"])
    status, body, _h = _request(str(saved.get("token_endpoint") or ""), form=form)
    if status != 200:
        raise SignInError("The sign-in expired.")
    return {**saved, **_tokens(body, saved)}


def expired(saved: dict[str, Any], now: float | None = None) -> bool:
    at = saved.get("expires_at")
    return isinstance(at, (int, float)) and at - EXPIRY_SKEW_S <= (now or time.time())


def load(store: Any, server_id: str) -> dict[str, Any] | None:
    raw = store.get(store_id(server_id), KEY)
    if not raw:
        return None
    try:
        saved = json.loads(raw)
    except ValueError:
        return None
    return saved if isinstance(saved, dict) and saved.get("access_token") else None


def save(store: Any, server_id: str, tokens: dict[str, Any]) -> None:
    store.set(store_id(server_id), KEY, json.dumps(tokens, separators=(",", ":")))


def forget(store: Any, server_id: str) -> None:
    try:
        store.delete(store_id(server_id), KEY)
    except Exception:  # nothing was kept
        pass

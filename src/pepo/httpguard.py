"""urllib openers for requests that carry a secret (a sign-in token, a person's API key header).

urllib follows a redirect with every header of the first request, `Authorization` included, to
whatever host the answer names. The fetch() orca uses drops `Authorization` when a redirect
leaves the origin, so a port from orca to urllib must not follow such a redirect at all:

- `no_redirect()`: a 3xx is the answer (raised as HTTPError). For a fixed API address that has
  no reason to redirect: usage polling (orca asks with `redirect: 'error'` where it sets it at
  all, tmp/orca/src/main/rate-limits/providers/zcode/zcode-usage-fetcher.ts:142).
- `same_origin()`: a redirect is followed only to the same scheme, host and port. For a server
  the person named, which may move a path but must not hand pepo's headers to another host.
  A 307 or 308 repeats the request as it was (method and body), as fetch() does.

http and https only: metadata a server sends must not make pepo open `file:` or `ftp:`.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ALLOWED_SCHEMES = ("http", "https")


def origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or {"http": 80, "https": 443}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port


def is_web_url(url: Any) -> bool:
    """An absolute http or https address with a host."""
    if not isinstance(url, str):
        return False
    try:
        scheme, host, _port = origin(url.strip())
    except ValueError:
        return False
    return scheme in ALLOWED_SCHEMES and bool(host)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None  # urllib then raises the 3xx as an HTTPError


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        try:
            same = origin(newurl) == origin(req.full_url)
        except ValueError:
            same = False
        if not same:
            return None
        if code in (307, 308) and req.get_method() not in ("GET", "HEAD"):
            # "the same request again, there" (a server that moves /mcp to /mcp/ answers a POST
            # with 307). fetch() sends it again as it was; urllib refuses, so it is built here.
            # Same origin only, so the headers go where they already went.
            return urllib.request.Request(
                newurl,
                data=req.data,
                headers=dict(req.header_items()),
                origin_req_host=req.origin_req_host,
                unverifiable=True,
                method=req.get_method(),
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(handler: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    # only the web handlers: no file:, ftp: or data: opener is installed at all
    opener = urllib.request.OpenerDirector()
    for one in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        handler,
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(one)
    return opener


_NO_REDIRECT = _opener(_NoRedirect())
_SAME_ORIGIN = _opener(_SameOriginRedirect())


def no_redirect() -> urllib.request.OpenerDirector:
    return _NO_REDIRECT


def same_origin() -> urllib.request.OpenerDirector:
    return _SAME_ORIGIN

"""Linear's GraphQL API over aiohttp. The API key goes only in the Authorization header (a personal
key is sent bare, no "Bearer"); it never reaches a log line, an exception or a status.

Errors become PollError (pepo.connectors.github.polling) with codes the poll loop understands.
Linear answers a rate limit with HTTP 400 or 429 and extensions.code "RATELIMITED", and bad keys
with "AUTHENTICATION_ERROR" (guessed from Linear's public docs, not seen live).
"""

from __future__ import annotations

import contextlib
from typing import Any

import aiohttp

from pepo.connectors.github.polling import PollError
from pepo.contracts.connectors import redact

TIMEOUT_S = 30.0

VIEWER = """query Viewer {
  viewer { id name displayName organization { id name urlKey } }
}"""

_ISSUE_FIELDS = """
      id identifier title description url createdAt updatedAt
      creator { id name displayName }
      team { id key }
      state { name type }
      labels { nodes { name } }
      history(first: 20) {
        nodes {
          createdAt
          actor { id name displayName }
          fromState { name }
          toState { name }
          toAssignee { id name displayName }
          addedLabels { name }
        }
      }"""

UPDATED_ISSUES = (
    """query UpdatedIssues($filter: IssueFilter, $after: String) {
  issues(first: 50, after: $after, filter: $filter, orderBy: updatedAt) {
    nodes {"""
    + _ISSUE_FIELDS
    + """
    }
    pageInfo { hasNextPage endCursor }
  }
}"""
)

LABELED_ISSUES = UPDATED_ISSUES.replace("query UpdatedIssues", "query LabeledIssues")

NEW_COMMENTS = """query NewComments($filter: CommentFilter, $after: String) {
  comments(first: 50, after: $after, filter: $filter, orderBy: updatedAt) {
    nodes {
      id body url createdAt updatedAt
      user { id name displayName }
      issue { id identifier title url team { key } }
    }
    pageInfo { hasNextPage endCursor }
  }
}"""

COMMENT_CREATE = """mutation CommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) { success comment { id url } }
}"""


def _code_of(errors: list[dict[str, Any]], status: int) -> str:
    codes = " ".join(
        str((e.get("extensions") or {}).get("code") or "") + " " + str(e.get("message") or "")
        for e in errors
    ).lower()
    if status == 429 or "ratelimit" in codes or "rate limit" in codes:
        return "rate_limited"
    if status == 401 or "authentication" in codes or "not authenticated" in codes:
        return "needs_token"
    if status == 403 or "forbidden" in codes:
        return "forbidden"
    if "not found" in codes or "entity_not_found" in codes:
        return "not_found"
    if "input" in codes or "invalid" in codes or "validation" in codes:
        return "validation"
    return "unknown"


_FRIENDLY = {
    "needs_token": "Linear refused the API key",
    "rate_limited": "Linear rate limit hit",
    "forbidden": "Linear refused access",
    "not_found": "not found on Linear",
    "validation": "Linear rejected the request",
}


class LinearClient:
    def __init__(self, url: str, api_key: str):
        self.url = url
        self._key = api_key
        self._session: aiohttp.ClientSession | None = None

    def __repr__(self) -> str:  # never show the key
        return f"LinearClient({self.url!r})"

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def query(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S))
        op = query.split("(", 1)[0].split("{", 1)[0].split()[-1]
        payload = {"query": query, "variables": variables or {}, "operationName": op}
        headers = {"Authorization": self._key, "Content-Type": "application/json"}
        try:
            async with self._session.post(self.url, json=payload, headers=headers) as res:
                status = res.status
                retry_after = None
                with contextlib.suppress(TypeError, ValueError):
                    retry_after = float(res.headers.get("Retry-After") or "") or None
                try:
                    body = await res.json(content_type=None)
                except ValueError:
                    body = None
        except (aiohttp.ClientError, TimeoutError) as e:
            raise PollError("network", f"cannot reach Linear: {type(e).__name__}") from None
        if not isinstance(body, dict):
            code = _code_of([], status) if status >= 400 else "unknown"
            raise PollError(code, f"Linear answered HTTP {status} without JSON")
        errors = body.get("errors") or []
        if errors or status >= 400:
            code = _code_of(errors, status)
            first = redact(str((errors[0] if errors else {}).get("message") or f"HTTP {status}"))
            first = first.replace(self._key, "***") if self._key else first
            msg = f"{_FRIENDLY[code]}: {first[:300]}" if code in _FRIENDLY else first[:300]
            raise PollError(code, f"{op}: {msg}", retry_after=retry_after)
        return body.get("data") or {}

"""A small Slack Web API client over aiohttp (no slack_sdk dependency).

Requests: POST https://slack.com/api/<method> with "Authorization: Bearer <token>". Writes send a
JSON body; reads send form fields (some read methods, e.g. users.info, do not take JSON). A reply
is {"ok": true, ...} or {"ok": false, "error": "<code>"}; HTTP 429 carries Retry-After.

Errors never carry the token: messages name only the method and Slack's error code, and pass
through contracts.connectors.redact anyway.
"""

from __future__ import annotations

from typing import Any

import aiohttp

from pepo.contracts.connectors import ConnectorPostError, redact

REQUEST_TIMEOUT_S = 30

# Slack error codes a retry cannot fix: the post is dropped (OutboxEntry docs). Everything else
# (ratelimited, internal_error, fatal_error, service_unavailable, request_timeout, network
# failures, HTTP 5xx) is retried with the outbox's backoff.
NON_RETRYABLE = frozenset(
    {
        "channel_not_found",
        "not_in_channel",
        "is_archived",
        "invalid_auth",
        "not_authed",
        "account_inactive",
        "token_revoked",
        "token_expired",
        "no_permission",
        "missing_scope",
        "not_allowed_token_type",
        "msg_too_long",
        "no_text",
        "invalid_blocks",
        "user_not_in_channel",
        "user_not_found",
        "restricted_action",
        "cannot_dm_bot",
        "ekm_access_denied",
        "team_access_not_granted",
        "invalid_arguments",
        "thread_not_found",
    }
)
AUTH_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "account_inactive",
        "token_revoked",
        "token_expired",
        "not_allowed_token_type",
        "missing_scope",
    }
)


class SlackError(ConnectorPostError):
    def __init__(self, method: str, code: str, *, retry_after: float | None = None):
        self.method = method
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"slack {method}: {code}", retryable=code not in NON_RETRYABLE)

    @property
    def is_auth(self) -> bool:
        return self.code in AUTH_ERRORS


class SlackApi:
    def __init__(self, base: str, session: aiohttp.ClientSession):
        self.base = base.rstrip("/")
        self.session = session

    async def call(
        self,
        method: str,
        token: str,
        *,
        json: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"}
        kw: dict[str, Any] = {}
        if json is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            kw["json"] = json
        elif form is not None:
            kw["data"] = {k: str(v) for k, v in form.items() if v is not None}
        try:
            async with self.session.post(
                f"{self.base}/{method}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
                **kw,
            ) as resp:
                if resp.status == 429:
                    ra = resp.headers.get("Retry-After")
                    raise SlackError(method, "ratelimited", retry_after=float(ra) if ra else None)
                if resp.status >= 400:
                    raise SlackError(method, f"http_{resp.status}")
                try:
                    data = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    raise SlackError(method, "bad_response") from None
        except SlackError:
            raise
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise ConnectorPostError(
                redact(f"slack {method}: {type(e).__name__}"), retryable=True
            ) from None
        if not isinstance(data, dict):
            raise SlackError(method, "bad_response")
        if not data.get("ok"):
            raise SlackError(method, str(data.get("error") or "unknown_error"))
        return data

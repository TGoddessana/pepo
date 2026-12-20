"""`gh api` as a subprocess: the owner's own GitHub CLI sign-in, no token in pepo.

The binary is env PEPO_GH_BIN (default "gh"), read on every call so tests can point it at
tools/fake-gh. Output is JSON on stdout; `--paginate` prints one JSON value per page, which
parse_json_stream() joins.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from typing import Any

from pepo.contracts.connectors import ENV_GH_BIN, redact

from .polling import PollError

GH_TIMEOUT_S = 60.0


def gh_binary() -> str:
    return os.environ.get(ENV_GH_BIN) or "gh"


def classify(text: str) -> str:
    """gh's stderr -> PollError code. Rate limits first (they also carry HTTP 403), then auth,
    permission, missing things, validation, network.
    tmp/orca/src/main/github/api/gh-error-classification.ts:4-31 and
    tmp/orca/src/main/github/pull-requests/refresh/pr-refresh-error-classification.ts:16-31
    (secondary limits may say abuse or Retry-After without "rate limit")."""
    s = text.lower()
    http403 = "http 403" in s
    http429 = "http 429" in s or "429 too many requests" in s
    if (
        http429
        or "rate limit" in s
        or "abuse detection" in s
        or "you have triggered an abuse" in s
        or ((http403 or http429) and "retry-after" in s)
    ):
        return "rate_limited"
    if (
        "http 401" in s
        or "bad credentials" in s
        or "gh auth login" in s
        or "not logged into" in s
        or "authentication required" in s
    ):
        return "needs_token"
    if http403 or "resource not accessible" in s:
        return "forbidden"
    if "http 404" in s or "could not resolve to a repository" in s:
        return "not_found"
    if "http 422" in s or "validation failed" in s:
        return "validation"
    if any(
        w in s
        for w in (
            "timeout",
            "timed out",
            "could not resolve host",
            "no such host",
            "error connecting",
            "connection refused",
            "network is unreachable",
        )
    ):
        return "network"
    return "unknown"


_FRIENDLY = {
    "needs_token": "gh is not signed in: run `gh auth login`",
    "rate_limited": "GitHub rate limit hit",
    "forbidden": "GitHub refused access",
    "not_found": "not found on GitHub",
    "validation": "GitHub rejected the request",
    "network": "cannot reach GitHub",
}


def parse_json_stream(out: str) -> Any:
    """One JSON value, or several back to back (--paginate): lists are joined."""
    out = out.strip()
    if not out:
        return None
    dec = json.JSONDecoder()
    values: list[Any] = []
    i = 0
    while i < len(out):
        while i < len(out) and out[i].isspace():
            i += 1
        if i >= len(out):
            break
        val, i = dec.raw_decode(out, i)
        values.append(val)
    if len(values) == 1:
        return values[0]
    if all(isinstance(v, list) for v in values):
        return [x for v in values for x in v]
    return values


class GhRunner:
    """Runs `gh api ...`. Every failure becomes a PollError with redacted text."""

    def __init__(self, timeout_s: float = GH_TIMEOUT_S):
        self.timeout_s = timeout_s

    async def api(
        self,
        endpoint: str,
        *,
        method: str = "GET",
        fields: dict[str, str] | None = None,
        paginate: bool = False,
    ) -> Any:
        args = ["api", "-X", method, endpoint, "-H", "Accept: application/vnd.github+json"]
        for k, v in (fields or {}).items():
            args += ["-f", f"{k}={v}"]
        if paginate:
            args.append("--paginate")
        env = dict(os.environ)
        env.update({"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"})
        binary = gh_binary()
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            raise PollError(
                "missing", "GitHub CLI (gh) not found: install it or set PEPO_GH_BIN"
            ) from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise PollError("network", f"gh api {method} timed out") from None
        except BaseException:
            # Cancelled (connector stop, daemon shutdown): do not leave gh running on its own.
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(BaseException):
                    await asyncio.shield(proc.wait())
            raise
        stdout = out.decode(errors="replace")
        if proc.returncode != 0:
            text = err.decode(errors="replace").strip() or stdout.strip()
            code = classify(text + "\n" + stdout)
            first = redact(text.splitlines()[0] if text else f"exit {proc.returncode}")[:300]
            friendly = _FRIENDLY.get(code)
            raise PollError(code, f"{friendly}: {first}" if friendly else first)
        try:
            return parse_json_stream(stdout)
        except ValueError:
            raise PollError("unknown", "gh printed something that is not JSON") from None

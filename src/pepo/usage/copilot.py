"""GitHub Copilot plan usage (contracts v2.15, docs/11-p5-accounts.html section 10).

orca reads Copilot's AI credits without touching any token
(tmp/orca/src/main/rate-limits/providers/copilot/copilot-fetcher.ts:118-290):

1. who Copilot CLI is signed in as: the non-secret user entry of its config.json
   (copilot-cli-config.ts:144-170);
2. `gh api /copilot_internal/user`, run by the GitHub CLI with its own sign-in, when gh is signed
   in as the same person (copilot-fetcher.ts:57-79);
3. else Copilot CLI's own cached copy of that answer, when it is fresh
   (copilot-user-cache.json, copilot-cli-config.ts:173-219).

pepo does the same. Nothing here reads, keeps or prints a credential: gh sends its own, and the
two files hold a login name and quota numbers.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pepo.contracts.ids import now_ms
from pepo.usage.records import parse_time

MONTH_MIN = 43_200
GH_TIMEOUT_S = 8  # copilot-fetcher.ts:21
MAX_CACHE_AGE_MS = 7 * 24 * 60 * 60 * 1000  # copilot-cli-config.ts:13
# copilot-usage-buckets.ts:2-4: AI credits are the primary meter, the other two are details
BUCKETS = (("premium_interactions", "AIC"), ("chat", "Chat"), ("completions", "Completions"))
NO_LOGIN = (
    "No GitHub Copilot CLI sign-in found on this computer. Run `copilot login` in a terminal."
)
HINT = (
    "Copilot CLI login found, but AI credits could not be read yet. Run a Copilot CLI command or"
    " sign in to the same account with `gh auth login`."
)


@dataclass
class Result:
    windows: list[dict[str, Any]]
    plan: str | None = None
    error: str | None = None
    kind: str = "ok"  # the kinds of pepo.usage.polling.Reading


def normalize_host(raw: str | None) -> str:
    """copilot-cli-config.ts:53-64."""
    text = (raw or "").strip()
    if not text:
        return "github.com"
    try:
        host = urlsplit(text if "://" in text else f"https://{text}").hostname
    except ValueError:
        return "github.com"
    return (host or "github.com").lower()


def _jsonc(path: Path) -> Any:
    """A JSON file that may carry // comments and trailing commas (Copilot writes JSONC)."""
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            return None
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        pass
    plain = re.sub(r"^\s*//.*$", "", raw, flags=re.M)
    plain = re.sub(r",(\s*[}\]])", r"\1", plain)
    try:
        return json.loads(plain)
    except ValueError:
        return None


def config_paths(home: Path, env: Mapping[str, str], platform: str = sys.platform) -> list[Path]:
    """copilot-cli-config.ts:66-81."""
    own = (env.get("COPILOT_HOME") or "").strip()
    if own and os.path.isabs(own):
        return [Path(own) / "config.json"]
    out = [home / ".copilot" / "config.json"]
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    if platform.startswith("linux") and xdg and os.path.isabs(xdg):
        out.append(Path(xdg) / "copilot" / "config.json")
    return out


def cache_paths(home: Path, env: Mapping[str, str], platform: str = sys.platform) -> list[Path]:
    """copilot-cli-config.ts:83-102."""
    out: list[Path] = []
    own = (env.get("COPILOT_HOME") or "").strip()
    if own and os.path.isabs(own):
        out.append(Path(own) / "copilot-user-cache.json")
    if platform == "darwin":
        out.append(home / "Library" / "Caches" / "copilot" / "copilot-user-cache.json")
    else:
        xdg = (env.get("XDG_CACHE_HOME") or "").strip()
        root = Path(xdg) if xdg and os.path.isabs(xdg) else home / ".cache"
        out.append(root / "copilot" / "copilot-user-cache.json")
    return out


def _user(entry: Any) -> tuple[str, str] | None:
    if not isinstance(entry, dict):
        return None
    login = entry.get("login")
    if not isinstance(login, str) or not login.strip():
        return None
    host = entry.get("host")
    return login.strip(), normalize_host(host if isinstance(host, str) else None)


def cli_login(paths: list[Path]) -> tuple[str, str] | None:
    """(login, host) from Copilot CLI's config.json: lastLoggedInUser, else the first of
    loggedInUsers (copilot-cli-config.ts:144-170)."""
    for path in paths:
        config = _jsonc(path)
        if not isinstance(config, dict):
            continue
        for candidate in (
            config.get("lastLoggedInUser"),
            *(config.get("loggedInUsers") or [])[:1],
            *(config.get("logged_in_users") or [])[:1],
        ):
            user = _user(candidate)
            if user:
                return user
    return None


def _host_matches(response: dict[str, Any], expected: str) -> bool:
    """copilot-cli-config.ts:110-125 (cacheEntryMatchesHost)."""
    endpoints = response.get("endpoints") if isinstance(response.get("endpoints"), dict) else {}
    api = endpoints.get("api")
    if not isinstance(api, str) or not api.strip():
        return True
    host = normalize_host(api)
    if expected == "github.com":
        return any(host == d or host.endswith("." + d) for d in ("githubcopilot.com", "github.com"))
    return host == expected or host.endswith("." + expected)


def reset_at(response: dict[str, Any]) -> int | None:
    raw = response.get("quota_reset_date_utc") or response.get("quota_reset_date")
    return parse_time(raw) if isinstance(raw, str) and raw.strip() else None


def cli_cache(
    paths: list[Path], login: str | None, host: str | None, now: int
) -> tuple[dict[str, Any], int] | None:
    """Copilot CLI's newest fresh copy of /copilot_internal/user for this login and host:
    (the answer, when it was read). Older than a week, or past its reset, is not used
    (copilot-cli-config.ts:173-219)."""
    want = login.strip().lower() if login else None
    newest: tuple[dict[str, Any], int] | None = None
    seen: set[str] = set()
    for path in paths:
        data = _jsonc(path)
        entries = data.get("copilotUserCache") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            response = entry.get("response") if isinstance(entry, dict) else None
            if not isinstance(response, dict):
                continue
            who = response.get("login")
            who = who.strip().lower() if isinstance(who, str) else ""
            if not who or (want is not None and who != want):
                continue
            if host is not None and not _host_matches(response, host):
                continue
            seen.add(who)
            at = parse_time(entry.get("retrievedAt")) if entry.get("retrievedAt") else None
            if at is None or now - at > MAX_CACHE_AGE_MS:
                continue
            reset = reset_at(response)
            if reset is not None and reset <= now:
                continue
            if newest is None or at >= newest[1]:
                newest = (response, at)
        if newest:
            break
    if want is None and len(seen) > 1:
        return None
    return newest


def plan_of(response: dict[str, Any] | None) -> str | None:
    """formatCopilotPlanType (copilot-usage-mapping.ts:50-83)."""
    if not isinstance(response, dict):
        return None
    if response.get("access_type_sku") == "free_limited_copilot":
        return "Free"
    raw = response.get("copilot_plan")
    if not isinstance(raw, str) or not raw.strip():
        return None
    names = {
        "individual_max": "Max",
        "copilot_max": "Max",
        "individual_pro": "Pro",
        "individual": "Pro",
        "copilot_pro": "Pro",
        "individual_pro_plus": "Pro+",
        "copilot_pro_plus": "Pro+",
        "individual_free": "Free",
        "free": "Free",
        "business": "Business",
        "copilot_for_business": "Business",
        "enterprise": "Enterprise",
        "copilot_for_enterprise": "Enterprise",
    }
    return names.get(raw.strip().lower(), raw.strip())


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def used_percent(snapshot: Any) -> float | None:
    """usedPercentFromSnapshot (copilot-usage-mapping.ts:94-121)."""
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("unlimited") is True:
        return 0.0
    entitlement = _num(snapshot.get("entitlement"))
    if entitlement == 0:
        return None
    left = _num(snapshot.get("percent_remaining"))
    if left is not None:
        return round(max(0.0, min(100.0, 100 - left)), 1)
    remaining = _num(snapshot.get("remaining"))
    if entitlement is not None and entitlement > 0 and remaining is not None:
        return round(max(0.0, min(100.0, (entitlement - remaining) / entitlement * 100)), 1)
    return None


def reading(response: dict[str, Any]) -> Result:
    """mapCopilotUserToRateLimits (copilot-usage-mapping.ts:141-189): one monthly window per
    meter Copilot reports."""
    snapshots = response.get("quota_snapshots")
    snapshots = snapshots if isinstance(snapshots, dict) else {}
    reset = reset_at(response)
    windows = []
    for key, name in BUCKETS:
        used = used_percent(snapshots.get(key))
        if used is not None:
            windows.append(
                {
                    "name": name,
                    "used_percent": used,
                    "window_minutes": MONTH_MIN,
                    "resets_at": reset,
                }
            )
    plan = plan_of(response)
    if not windows:
        return Result(
            [], plan, "Copilot returned no quota allowance for this account.", "unavailable"
        )
    return Result(windows, plan)


def _gh_kind(message: str) -> str:
    """classifyGhFailure (copilot-fetcher.ts:35-55), in pepo.usage.polling's kinds."""
    lower = message.lower()
    if re.search(r"\b(?:http\s*)?429\b", lower) or "rate limit" in lower:
        return "rate-limited"
    if re.search(r"\b(?:http\s*)?401\b", lower) or "not logged" in lower or "auth login" in lower:
        return "no-login"
    if re.search(r"\b(?:http\s*)?(?:403|404)\b", lower):
        return "unavailable"
    return "failed"


def gh_user(host: str, binary: str) -> tuple[dict[str, Any] | None, str]:
    """`gh api /copilot_internal/user` with gh's own sign-in: (the answer, "") or (None, kind)."""
    env = dict(os.environ)
    env["GH_PROMPT_DISABLED"] = "1"
    argv = [binary, "api", "/copilot_internal/user"]
    if host != "github.com":
        argv += ["--hostname", host]
    try:
        done = subprocess.run(  # noqa: S603 (the person's own gh)
            argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S, env=env, check=False
        )
    except FileNotFoundError:
        return None, "no-login"  # no gh: Copilot's own cached copy is what is left
    except (OSError, subprocess.SubprocessError):
        return None, "failed"
    if done.returncode != 0:
        return None, _gh_kind(done.stderr or done.stdout or "")
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return None, "failed"
    if not isinstance(data, dict) or not isinstance(data.get("login"), str):
        return None, "failed"
    return data, ""


def resolve(
    home: Path,
    env: Mapping[str, str],
    *,
    gh: Callable[[str], tuple[dict[str, Any] | None, str]] | None = None,
    now: int | None = None,
) -> Result:
    """resolveCopilotUsage (copilot-fetcher.ts:118-290). `gh(host)` is None where asking the
    GitHub CLI is not allowed (a sandbox home): then only Copilot's cached copy is read."""
    now = now if now is not None else now_ms()
    login = cli_login(config_paths(home, env))
    host = login[1] if login else "github.com"
    cached = cli_cache(
        cache_paths(home, env), login[0] if login else None, host if login else None, now
    )
    cached_login = cached[0].get("login") if cached else None
    expected = login[0] if login else cached_login if isinstance(cached_login, str) else None
    if not expected:
        return Result([], None, NO_LOGIN, "no-login")
    answer, kind = gh(host) if gh is not None else (None, "no-login")
    if answer is not None:
        if str(answer.get("login", "")).lower() == expected.lower():
            return reading(answer)
        if cached is None:
            # gh is someone else: their numbers are not this Copilot's (copilot-fetcher.ts:216-240)
            return Result(
                [],
                None,
                f"GitHub CLI is signed in as @{answer['login']}, while Copilot CLI uses"
                f" @{expected}.",
                "unavailable",
            )
    if cached is not None:
        return reading(cached[0])
    return Result([], None, HINT, kind if kind in ("rate-limited", "failed") else "unavailable")

"""Usage polling: asking a provider how much of the plan an account has used, with that
account's own sign-in. This is orca's default way to know an account's usage before any agent
has run on it (tmp/orca/src/main/rate-limits/): the status bar and the Accounts page show it,
and automatic account switching reads it.

Decisions (docs/11, "사용량 물어보기"), orca's unless said:
- Claude: GET https://api.anthropic.com/api/oauth/usage with the Claude Code sign-in
  (providers/claude/claude-oauth-usage-request.ts:24,75-91,191-229). Behind orca's switch
  "Claude usage polling", on by default (claudeOAuthUsageEnabled: true,
  src/shared/settings/default-global-settings.ts:275). Off means "live terminal readings only".
- Codex: GET https://chatgpt.com/backend-api/wham/usage with the ChatGPT sign-in in auth.json
  (providers/codex/codex-backend-usage-client.ts:24,71-150). No switch in orca, none here.
- Grok: GET https://cli-chat-proxy.grok.com/v1/billing?format=credits with the Grok CLI sign-in
  (providers/grok/grok-fetcher.ts:29-35,143-155). orca's "Grok usage" pane.
- An agent that is switched off in Settings > Agents is not asked about (orca's
  provider-usage-policy.ts): that is how the Codex, Grok and Copilot requests are stopped.
- Every account is asked: the selected one and the ones nothing has run on yet.
- Every 15 minutes; an account is not asked again within 5 minutes unless the person presses
  Refresh; a failure waits 30 seconds and doubles up to 15 minutes; 429 waits for Retry-After
  (service/service-types.ts:122-129).
- The credential is read right before the request (pepo.usage.credentials) and is never kept.
- A reading an agent reported itself (the status line) is newer evidence and is kept when it is
  newer than the poll.

The request URLs can be replaced by PEPO_CLAUDE_USAGE_URL, PEPO_CODEX_USAGE_URL and
PEPO_GROK_BILLING_URL; tests point them at a stand-in server. In a sandbox home
(PEPO_AGENT_HOME) nothing is asked unless such a URL is set.

GitHub Copilot is the fourth provider and the one pepo reads no sign-in for: the GitHub CLI asks
with its own (`gh api /copilot_internal/user`), and Copilot CLI's cached copy of that answer is
the fallback (pepo.usage.copilot). In a sandbox home it is asked only with PEPO_COPILOT_USAGE_GH
set, through PEPO_GH_BIN.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pepo import httpguard
from pepo.accounts import homes
from pepo.contracts.ids import now_ms
from pepo.settings import read_settings

from . import copilot
from . import credentials as creds
from .records import codex_windows, parse_time

log = logging.getLogger("pepo.usage")

CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_URL = "https://chatgpt.com/backend-api/wham/usage"
GROK_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
URL_ENV = {
    "claude": "PEPO_CLAUDE_USAGE_URL",
    "codex": "PEPO_CODEX_USAGE_URL",
    "grok": "PEPO_GROK_BILLING_URL",
    # any value: in a sandbox home the GitHub CLI (PEPO_GH_BIN) may be asked for Copilot usage
    "copilot": "PEPO_COPILOT_USAGE_GH",
}
# Copilot is not asked over HTTP by pepo: the GitHub CLI asks with its own sign-in
# (pepo.usage.copilot). Its "URL" only says whether asking is allowed here.
COPILOT_VIA_GH = "gh:/copilot_internal/user"
DEFAULT_URL = {
    "claude": CLAUDE_URL,
    "codex": CODEX_URL,
    "grok": GROK_URL,
    "copilot": COPILOT_VIA_GH,
}
TIMEOUT_S = 10
# service/service-types.ts:122-129
POLL_MS = 15 * 60 * 1000
MIN_REFETCH_MS = 5 * 60 * 1000
FAILURE_REFETCH_MS = 30 * 1000
MAX_FAILURE_REFETCH_MS = POLL_MS
MAX_FAILURE_STREAK = 8
STARTUP_DELAY_S = 1.0
POLLED = ("claude", "codex", "grok", "copilot")
NAMES = {"claude": "Claude", "codex": "Codex", "grok": "Grok", "copilot": "GitHub Copilot"}
# the catalog agent whose On / Off switch (settings disabled_agents) also stops its usage requests
AGENT_OF = {"codex": "codex", "grok": "grok", "copilot": "copilot"}
WEEK_MIN, MONTH_MIN = 10_080, 43_200


@dataclass
class Reading:
    """What one request gave. `windows` are RateLimitWindow fields; `error` is words for the
    person and never holds anything from the request."""

    windows: list[dict[str, Any]] = field(default_factory=list)
    plan: str | None = None
    error: str | None = None
    kind: str = "ok"  # ok | no-login | stale-token | rate-limited | failed | unavailable
    retry_at: int | None = None


@dataclass
class Response:
    status: int
    body: bytes = b""
    retry_after: str | None = None


def url_for(provider: str) -> str | None:
    """Where to ask; None when asking is not allowed here (a sandbox home with no stand-in)."""
    override = (os.environ.get(URL_ENV[provider]) or "").strip()
    if override:
        return override
    return None if creds.sandboxed() else DEFAULT_URL[provider]


def http_get(url: str, headers: dict[str, str], timeout: float = TIMEOUT_S) -> Response:
    """One GET. The caller holds the secret in `headers`; nothing of it is logged here, and an
    error carries the status only. A redirect is not followed: urllib would send the sign-in on
    to the host the answer names (pepo.httpguard), so a 3xx is a failed request."""
    if not httpguard.is_web_url(url):
        raise ConnectionError("BadAddress")
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with httpguard.no_redirect().open(req, timeout=timeout) as res:
            return Response(res.status, res.read(1 << 20), res.headers.get("retry-after"))
    except urllib.error.HTTPError as e:
        return Response(e.code, b"", e.headers.get("retry-after") if e.headers else None)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", None)
        raise ConnectionError(type(reason or e).__name__) from None


def _json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _retry_at(header: str | None, now: int) -> int | None:
    try:
        seconds = float(header) if header else math.nan
    except ValueError:
        return None
    return now + int(seconds * 1000) if seconds == seconds and seconds >= 0 else None


def _failed(provider: str, res: Response, now: int) -> Reading:
    name = NAMES[provider]
    if res.status == 401:
        return Reading(
            error=f"{name} sign-in expired. Run {provider} once, or sign in again.",
            kind="stale-token",
        )
    if res.status == 429:
        return Reading(
            error=f"{name} usage is temporarily rate limited.",
            kind="rate-limited",
            retry_at=_retry_at(res.retry_after, now),
        )
    return Reading(error=f"{name} usage request failed (HTTP {res.status}).", kind="failed")


# ------------------------------------------------------------------ Claude


def _claude_window(raw: Any, name: str, minutes: int) -> dict[str, Any] | None:
    """mapClaudeUsageWindow (providers/claude/claude-usage-window.ts:61-81)."""
    if not isinstance(raw, dict):
        return None
    used = raw.get("utilization")
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        used = raw.get("used_percentage")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or used != used:
        return None
    reset = raw.get("resets_at")
    if isinstance(reset, str) and reset.strip().replace(".", "", 1).isdigit():
        reset = float(reset)
    return {
        "name": name,
        "used_percent": max(0.0, min(100.0, float(used))),
        "window_minutes": minutes,
        "resets_at": parse_time(reset),
    }


def claude_reading(data: dict[str, Any], plan: str | None = None) -> Reading:
    """fetchClaudeOAuthUsage's mapping (claude-oauth-usage-request.ts:38-56,213-228): the 5 hour
    and 7 day windows, and the weekly window of one model when the plan has one."""
    windows = [
        w
        for w in (
            _claude_window(data.get("five_hour"), "session", 300),
            _claude_window(data.get("seven_day"), "weekly", WEEK_MIN),
        )
        if w
    ]
    scoped = None
    for limit in data.get("limits") if isinstance(data.get("limits"), list) else []:
        if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
            continue
        scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
        model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
        label = str(model.get("display_name") or "").strip()
        if label:
            scoped = _claude_window(
                {"used_percentage": limit.get("percent"), "resets_at": limit.get("resets_at")},
                f"weekly {label}",
                WEEK_MIN,
            )
            if scoped:
                windows.append(scoped)
    if scoped is None:
        for key in ("fable_weekly", "fable_seven_day", "seven_day_fable"):
            found = _claude_window(data.get(key), "weekly Fable", WEEK_MIN)
            if found:
                windows.append(found)
                break
    extra = claude_extra_usage(data)
    if extra is not None and extra["percent"] is not None and (extra["limit"] or 0) > 0:
        if not any(w["name"] in ("session", "weekly") for w in windows):
            # an Enterprise seat has no 5 hour or 7 day window: its monthly spend cap is the
            # limit that binds (mapClaudeSpendLimitWindow, claude-usage-credits.ts:60-88)
            windows.append(
                {
                    "name": "monthly",
                    "used_percent": extra["percent"],
                    "window_minutes": MONTH_MIN,
                    "resets_at": None,
                }
            )
        elif extra["enabled"]:
            # extra usage switched on next to the plan: how much of its monthly cap is spent
            # (orca shows it as a balance beside the windows; it is not a limit that stops work)
            windows.append(
                {
                    "name": EXTRA_USAGE,
                    "used_percent": extra["percent"],
                    "window_minutes": MONTH_MIN,
                    "resets_at": None,
                }
            )
    if not windows:
        return Reading(plan=plan, error="Claude reported no plan usage.", kind="unavailable")
    return Reading(windows=windows, plan=plan)


EXTRA_USAGE = "extra usage"  # a window that informs and never counts as "the plan is spent"


def _money_major(money: Any) -> float | None:
    """moneyToMajor (claude-usage-credits.ts:40-52): minor units by the reported exponent."""
    if isinstance(money, bool):
        return None
    if isinstance(money, (int, float)):
        return float(money) if money == money and abs(money) != float("inf") else None
    if not isinstance(money, dict):
        return None
    minor = money.get("amount_minor")
    if isinstance(minor, bool) or not isinstance(minor, (int, float)) or minor != minor:
        return None
    exponent = money.get("exponent", 2)
    if exponent is None:
        exponent = 2
    if isinstance(exponent, bool) or not isinstance(exponent, int) or not 0 <= exponent <= 6:
        return None
    return float(minor) / 10**exponent


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def claude_extra_usage(data: dict[str, Any]) -> dict[str, Any] | None:
    """mapClaudeExtraUsage (claude-usage-credits.ts:54-59,90-161): the `spend` object, else the
    older `extra_usage`. {spent, limit, percent, enabled}; amounts first, because `utilization`
    has been seen as a fraction as well as a percentage."""
    spend = data.get("spend")
    if isinstance(spend, dict):
        spent = _money_major(spend.get("used"))
        cap = spend.get("cap") if isinstance(spend.get("cap"), dict) else {}
        limit = _money_major(spend.get("limit"))
        if limit is None:
            limit = _money_major(cap.get("money"))
        if limit is not None or _money_major(spend.get("balance")) is not None:
            percent = _number(spend.get("percent"))
            if percent is not None:
                percent = _clamp(percent)
            elif limit is not None and limit > 0 and spent is not None:
                percent = _clamp(spent / limit * 100)
            return {
                "spent": spent,
                "limit": limit,
                "percent": percent,
                "enabled": spend.get("enabled") is True,
            }
    extra = data.get("extra_usage")
    if not isinstance(extra, dict):
        return None
    places = extra.get("decimal_places")
    limit = _money_major({"amount_minor": extra.get("monthly_limit"), "exponent": places})
    if limit is None:
        return None
    spent = _money_major({"amount_minor": extra.get("used_credits"), "exponent": places})
    if limit > 0 and spent is not None:
        percent: float | None = _clamp(spent / limit * 100)
    else:
        used = _number(extra.get("utilization"))
        percent = _clamp(used) if used is not None else None
    return {
        "spent": spent,
        "limit": limit,
        "percent": percent,
        "enabled": extra.get("is_enabled") is True,
    }


def fetch_claude(login: creds.ClaudeLogin, url: str, get: Any = http_get) -> Reading:
    if not login.token:
        return Reading(error="No Claude sign-in found for this account.", kind="no-login")
    now = now_ms()
    res = get(
        url,
        {
            "Authorization": f"Bearer {login.token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.1.0",
        },
    )
    if res.status != 200:
        return _failed("claude", res, now)
    return claude_reading(_json(res.body), login.plan)


# ------------------------------------------------------------------ Codex


def codex_reading(data: dict[str, Any], at: int) -> Reading:
    """requestCodexBackendUsage's mapping (codex-backend-usage-client.ts:108-149): the primary
    and secondary windows by their length, and the plan."""
    plan = data.get("plan_type")
    if not isinstance(plan, str):
        return Reading(error="Codex reported no plan usage.", kind="unavailable")
    limit = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else {}
    shaped: dict[str, Any] = {"plan_type": plan}
    for slot, key in (("primary", "primary_window"), ("secondary", "secondary_window")):
        raw = limit.get(key)
        if not isinstance(raw, dict):
            continue
        seconds = raw.get("limit_window_seconds")
        minutes = (
            math.ceil(seconds / 60)
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0
            else None
        )
        shaped[slot] = {
            "used_percent": raw.get("used_percent"),
            "window_minutes": minutes,
            "resets_at": raw.get("reset_at"),
        }
    windows, _plan = codex_windows(shaped, at)
    if not windows:
        return Reading(plan=plan, error="Codex reported no plan usage.", kind="unavailable")
    return Reading(windows=windows, plan=plan)


def fetch_codex(login: creds.CodexLogin | None, url: str, get: Any = http_get) -> Reading:
    if login is None:
        return Reading(error="No ChatGPT sign-in found for this Codex account.", kind="no-login")
    headers = {
        "Authorization": f"Bearer {login.token}",
        "User-Agent": "pepo",
        "OpenAI-Beta": "codex-1",
        "originator": "pepo",
    }
    if login.account_id:
        headers["ChatGPT-Account-Id"] = login.account_id
    now = now_ms()
    res = get(url, headers)
    if res.status != 200:
        return _failed("codex", res, now)
    return codex_reading(_json(res.body), now)


# ------------------------------------------------------------------ Grok


def _money(value: Any) -> float | None:
    raw = value.get("val") if isinstance(value, dict) else None
    try:
        num = float(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if isinstance(num, bool) or not isinstance(num, (int, float)) or num != num:
        return None
    return float(num)


def grok_reading(data: dict[str, Any]) -> Reading:
    """The billing answer as a weekly credits window, or a monthly budget when the plan reports
    one (grok-fetcher.ts:87-141,262-284). A free plan omits the percentage while metering
    something else; that is unknown usage and never shown as 0%."""
    config = data.get("config") if isinstance(data.get("config"), dict) else data
    if not isinstance(config, dict) or not config:
        return Reading(error="Grok billing response did not include config", kind="unavailable")
    tier = config.get("subscriptionTier")
    plan = tier.strip() if isinstance(tier, str) and tier.strip() else None
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}
    end = period.get("end") or config.get("billingPeriodEnd")
    resets_at = parse_time(end) if isinstance(end, str) else None
    percent = config.get("creditUsagePercent")
    if isinstance(percent, (int, float)) and not isinstance(percent, bool) and percent == percent:
        return Reading(
            windows=[
                {
                    "name": "weekly",
                    "used_percent": max(0.0, min(100.0, float(percent))),
                    "window_minutes": WEEK_MIN,
                    "resets_at": resets_at,
                }
            ],
            plan=plan,
        )
    limit, used = _money(config.get("monthlyLimit")), _money(config.get("used"))
    if limit is not None and used is not None and limit > 0:
        return Reading(
            windows=[
                {
                    "name": "monthly",
                    "used_percent": max(0.0, min(100.0, used / limit * 100)),
                    "window_minutes": MONTH_MIN,
                    "resets_at": resets_at,
                }
            ],
            plan=plan,
        )
    return Reading(
        plan=plan,
        error="Grok did not report a usage percentage for this account",
        kind="unavailable",
    )


def fetch_grok(login: creds.GrokLogin | None, url: str, get: Any = http_get) -> Reading:
    if login is None:
        return Reading(error="No Grok sign-in found on this computer.", kind="no-login")
    if login.cursor_issued:
        return Reading(
            error="Grok usage is not available for a sign-in made through Cursor.",
            kind="unavailable",
        )
    if not login.fresh():
        return Reading(
            error="Grok sign-in expired. Run grok once; sign in if it asks.", kind="stale-token"
        )
    headers = {
        "Authorization": f"Bearer {login.token}",
        "X-XAI-Token-Auth": "xai-grok-cli",
        "Accept": "application/json",
    }
    if login.user_id:
        headers["x-userid"] = login.user_id
    now = now_ms()
    res = get(url, headers)
    if res.status in (401, 403):
        return _failed("grok", Response(401), now)
    if res.status != 200:
        return _failed("grok", res, now)
    return grok_reading(_json(res.body))


# ------------------------------------------------------------------ the poller


@dataclass
class Target:
    provider: str
    account_id: str | None  # None: the person's own sign-in (System default)
    home: Path


@dataclass
class Attempt:
    at: int = 0
    failures: int = 0
    next_at: int = 0
    error: str | None = None
    kind: str = "ok"


class LimitsPoller:
    """Owned by UsageService. `save(provider, account_id, windows, plan, at)` stores a reading."""

    def __init__(self, daemon: Any, save: Any, reader: creds.Credentials | None = None):
        self.daemon = daemon
        self.save = save
        self.reader: creds.Credentials = reader or creds.SystemCredentials()
        self.get = http_get
        self.attempts: dict[tuple[str, str], Attempt] = {}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[Any] | None = None

    # -------------------------------------------------------------- what to ask

    def enabled(self, provider: str) -> bool:
        """Whether this provider may be asked at all. orca decides it from the agent's own
        switch (resolveProviderUsagePolicy, tmp/orca/src/main/providers/accounts/
        provider-usage-policy.ts:24-66: `isTuiAgentEnabled(...) ? 'enabled' : 'disabled'`) and,
        for Claude, also from "Claude usage polling". pepo's form of that switch is Settings >
        Agents > On / Off (settings disabled_agents): an agent that is off is not asked about.
        orca also keeps asking for an agent that is off while its status bar item shows managed
        accounts; pepo has no such item to untick, so here Off is the one way to stop the
        requests of Codex, Grok and Copilot."""
        settings = read_settings(self.daemon.paths)
        off = set(settings.disabled_agents or [])
        if provider == "claude":
            if not settings.claude_oauth_usage_enabled:
                return False
            # a team's lead is Claude Code: either agent being on keeps Claude asked
            return not {"claude", "claude-agent-teams"} <= off
        return AGENT_OF.get(provider, provider) not in off

    def targets(self, provider: str | None = None) -> list[Target]:
        paths = self.daemon.paths
        out: list[Target] = []
        for name in POLLED if provider in (None, "all") else (provider,):
            if name not in POLLED:
                continue
            if name == "grok":
                home = Path((homes.agent_env().get("GROK_HOME") or "").strip() or "")
                if not home.is_absolute():
                    home = paths.agent_home / ".grok"
                if (home / "auth.json").is_file():
                    out.append(Target("grok", None, home))
                continue
            if name == "copilot":
                env = homes.agent_env()
                if copilot.cli_login(copilot.config_paths(paths.agent_home, env)) or any(
                    p.is_file() for p in copilot.cache_paths(paths.agent_home, env)
                ):
                    out.append(Target("copilot", None, paths.agent_home))
                continue
            out.append(Target(name, None, homes.default_home(paths, name)))
            if self.daemon.has_service("accounts"):
                conn = self.daemon.store.conn
                for row in conn.execute(
                    "SELECT id, home FROM accounts WHERE provider=? ORDER BY created_at, id",
                    (name,),
                ):
                    if os.path.isdir(row["home"]):
                        out.append(Target(name, row["id"], Path(row["home"])))
        return out

    def due(self, target: Target, now: int, force: bool) -> bool:
        attempt = self.attempts.get((target.provider, target.account_id or ""))
        if attempt is None:
            return True
        if attempt.kind == "rate-limited" and attempt.next_at > now:
            return False  # the provider said when to come back; Refresh does not override it
        if force:
            return True
        return now >= attempt.next_at

    # -------------------------------------------------------------- asking

    def _ask(self, target: Target, url: str) -> Reading:
        """Worker thread: read the sign-in, send the one request, forget the sign-in."""
        if target.provider == "claude":
            login = self.reader.claude(target.home, own=target.account_id is None)
            return fetch_claude(login, url, self.get)
        if target.provider == "codex":
            return fetch_codex(self.reader.codex(target.home), url, self.get)
        if target.provider == "copilot":
            # no sign-in is read: gh asks with its own, else Copilot's cached copy is used
            got = copilot.resolve(target.home, homes.agent_env(), gh=self.copilot_gh)
            return Reading(windows=got.windows, plan=got.plan, error=got.error, kind=got.kind)
        return fetch_grok(self.reader.grok(target.home), url, self.get)

    @staticmethod
    def copilot_gh(host: str) -> tuple[dict[str, Any] | None, str]:
        from pepo.connectors.github.gh import gh_binary

        return copilot.gh_user(host, gh_binary())

    def _record(self, target: Target, reading: Reading, now: int) -> None:
        key = (target.provider, target.account_id or "")
        attempt = self.attempts.setdefault(key, Attempt())
        attempt.at, attempt.kind, attempt.error = now, reading.kind, reading.error
        if reading.kind == "ok":
            attempt.failures = 0
            attempt.next_at = now + MIN_REFETCH_MS
        elif reading.kind in ("no-login", "unavailable"):
            attempt.failures = 0
            attempt.next_at = now + POLL_MS  # nothing to retry sooner
        else:
            attempt.failures = min(attempt.failures + 1, MAX_FAILURE_STREAK)
            wait = min(FAILURE_REFETCH_MS * 2 ** (attempt.failures - 1), MAX_FAILURE_REFETCH_MS)
            attempt.next_at = max(now + wait, reading.retry_at or 0)

    async def poll(self, provider: str | None = None, *, force: bool = False) -> int:
        """Ask every due account; returns how many gave a reading."""
        got = 0
        async with self._lock:
            for target in self.targets(provider):
                if not self.enabled(target.provider):
                    continue
                url = url_for(target.provider)
                now = now_ms()
                if url is None or not self.due(target, now, force):
                    continue
                try:
                    reading = await asyncio.to_thread(self._ask, target, url)
                except ConnectionError as e:
                    name = NAMES[target.provider]
                    reading = Reading(error=f"{name} usage request failed ({e}).", kind="failed")
                except Exception:
                    # never the exception text: it could quote a header
                    log.warning("usage poll of %s failed unexpectedly", target.provider)
                    reading = Reading(error="The usage request failed.", kind="failed")
                now = now_ms()
                self._record(target, reading, now)
                if reading.kind == "ok":
                    got += 1
                    self.save(
                        target.provider, target.account_id, reading.windows, reading.plan, now
                    )
                elif reading.plan:
                    self.save(target.provider, target.account_id, [], reading.plan, now)
        return got

    def status(self, provider: str, account_id: str | None) -> Attempt | None:
        return self.attempts.get((provider, account_id or ""))

    # -------------------------------------------------------------- the clock

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def _loop(self) -> None:
        await asyncio.sleep(STARTUP_DELAY_S)
        while True:
            started = time.monotonic()
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("usage polling round failed")
            # a failing account is tried again sooner than the regular round
            soonest = min((a.next_at for a in self.attempts.values() if a.failures), default=0)
            wait_ms = POLL_MS
            if soonest:
                wait_ms = max(FAILURE_REFETCH_MS, min(POLL_MS, soonest - now_ms()))
            await asyncio.sleep(max(1.0, wait_ms / 1000 - (time.monotonic() - started)))

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

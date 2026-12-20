"""Round 2 of Stats & Usage: the Muse pane, orca's price tables in full, and usage polling.

Usage polling is verified against stand-ins only: a local HTTP server that answers as the
providers do, and sign-ins that are either a FakeCredentials entry or a file the test wrote under
PEPO_AGENT_HOME. No real credential is read and no real provider is asked.
"""

from __future__ import annotations

import http.server
import json
import logging
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.settings import read_settings, update_settings
from pepo.usage import credentials as creds
from pepo.usage import polling, pricing

from . import agent_fixtures as af
from . import fixtures as fx

NOW = int(time.time() * 1000)
SECRET = "sk-test-NEVER-SHOWN-0001"  # a made-up token; the tests check it appears nowhere


async def daemon(tmp_path, *enabled: str) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    if enabled:
        update_settings(d.paths, {"usage_enabled": {name: True for name in enabled}})
    await d.setup_modules("accounts", "usage")
    return d


class Provider:
    """A stand-in for the three usage endpoints. `answers[path]` is (status, body, headers)."""

    def __init__(self) -> None:
        self.answers: dict[str, tuple[int, dict, dict]] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                status, body, headers = outer.answers.get(self.path.split("?")[0], (404, {}, {}))
                raw = json.dumps(body).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def provider(monkeypatch):
    p = Provider()
    monkeypatch.setenv("PEPO_CLAUDE_USAGE_URL", p.base + "/api/oauth/usage")
    monkeypatch.setenv("PEPO_CODEX_USAGE_URL", p.base + "/backend-api/wham/usage")
    monkeypatch.setenv("PEPO_GROK_BILLING_URL", p.base + "/v1/billing?format=credits")
    yield p
    p.close()


def claude_login_file(home: Path, token: str = SECRET, *, expires_in_s: int = 3600) -> None:
    """<config dir>/.credentials.json as Claude Code writes it on Linux; made-up values."""
    home.mkdir(parents=True, exist_ok=True)
    (home / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": token,
                    "refreshToken": "rt-test-NEVER-SHOWN",
                    "expiresAt": int((time.time() + expires_in_s) * 1000),
                    "subscriptionType": "max",
                    "rateLimitTier": "default_claude_max_20x",
                }
            }
        )
    )


# ---------------------------------------------------------------- price tables


def test_price_tables_hold_every_model_orca_19f0a42_prices():
    """The tables were ported in round 1; this pins them to orca's files so "in full" stays true.
    Skipped where the orca clone is not checked out (CI)."""
    # the read-only orca clone lives at <main checkout>/tmp/orca (git-ignored); a lane's worktree
    # sits below the main checkout, so look upward for it
    here = Path(__file__).resolve()
    root = next(
        (
            p / "tmp" / "orca" / "src" / "main"
            for p in here.parents
            if (p / "tmp" / "orca").is_dir()
        ),
        here.parent / "no-orca",
    )
    claude_ts = root / "claude-usage" / "claude-model-pricing.ts"
    if not claude_ts.is_file():
        pytest.skip("no orca clone at tmp/orca")
    keys = set(re.findall(r"^\s+'?(claude-[a-z0-9-]+)'?:", claude_ts.read_text(), re.M))
    assert keys == set(pricing.CLAUDE_PRICING) and len(keys) == 25
    codex_ts = (root / "codex-usage" / "codex-model-pricing.ts").read_text()
    keys = set(re.findall(r"^\s+'?([a-z0-9][a-z0-9.\-]+)'?:\s*\{", codex_ts, re.M))
    assert keys == set(pricing.CODEX_PRICING) and len(keys) == 26
    # one-line entries carry their five rates; each must be the number orca has
    for name, a, b, c_, d, e in re.findall(
        r"'(claude-[a-z0-9-]+)': \{ input: ([\d.]+), output: ([\d.]+), cacheRead: ([\d.]+),"
        r" cacheWrite: ([\d.]+), cacheWrite1h: ([\d.]+) \}",
        claude_ts.read_text(),
    ):
        r = pricing.CLAUDE_PRICING[name]
        assert (r.input, r.output, r.cache_read, r.cache_write, r.cache_write_1h) == tuple(
            float(x) for x in (a, b, c_, d, e)
        ), name


def test_an_unknown_model_is_unpriced_never_guessed():
    assert pricing.claude_model_key("claude-opus-12") is None
    assert (
        pricing.claude_cost("claude-opus-12", input_=10**6, output=0, cache_read=0, cache_write=0)
        is None
    )
    assert pricing.codex_model_key("gpt-9-ultra") is None


# ---------------------------------------------------------------- Muse usage


async def test_muse_usage_is_counted_and_stays_unpriced(tmp_path):
    d = await daemon(tmp_path, "muse")
    want = af.muse(d.paths.agent_home)
    base = d.paths.agent_home / ".local" / "share" / "muse" / "sessions" / "2026" / "11" / "29"
    # a subagent's log counts toward its top-level session
    sub = base / want["session_id"] / "subagent" / "child-1" / "session.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(
        json.dumps(
            {
                "payload_type": "runtime.session",
                "recorded_at": af.T0 * 1000 + 5_000_000,
                "payload": {
                    "event": {
                        "kind": "model_completed",
                        "model": "muse-mini",
                        "usage": {"input_tokens": 100, "output_tokens": 10, "cached_tokens": 40},
                    }
                },
            }
        )
        + "\n"
    )
    await d.invoke("usage.refresh", {"provider": "muse", "force": True})
    snap = await d.invoke("usage.summary", {"provider": "muse", "range": "all", "scope": "all"})
    total = snap.summary
    assert (total.sessions, total.turns) == (1, 2)
    assert total.input_tokens + total.cache_read_tokens == 150 and total.output_tokens == 24
    assert total.cache_read_tokens == 40
    assert total.estimated_cost_usd is None and total.has_unpriced_models
    assert {m.key for m in snap.models} == {"muse:muse-1", "muse:muse-mini"}
    # scanning again adds nothing
    await d.invoke("usage.refresh", {"provider": "muse"})
    again = await d.invoke("usage.summary", {"provider": "muse", "range": "all", "scope": "all"})
    assert again.summary.turns == 2
    states = {s.provider: s for s in (await d.invoke("usage.refresh", {})).scan}
    assert set(states) == {"claude", "codex", "opencode", "muse"} and not states["claude"].enabled


# ---------------------------------------------------------------- usage polling


def test_readings_are_mapped_as_orca_maps_them():
    r = polling.claude_reading(
        {
            "five_hour": {"utilization": 37.5, "resets_at": "2026-12-20T15:00:00Z"},
            "seven_day": {"used_percentage": 120, "resets_at": 1_797_000_000},
            "limits": [
                {"kind": "weekly_scoped", "percent": 81, "resets_at": 1_797_000_000,
                 "scope": {"model": {"display_name": "Fable"}}}
            ],
        },
        "max_20x",
    )  # fmt: skip
    assert [(w["name"], w["used_percent"], w["window_minutes"]) for w in r.windows] == [
        ("session", 37.5, 300),
        ("weekly", 100.0, 10080),
        ("weekly Fable", 81.0, 10080),
    ]
    assert r.windows[1]["resets_at"] == 1_797_000_000_000 and r.plan == "max_20x"
    assert polling.claude_reading({}).kind == "unavailable"
    # an Enterprise seat: no 5 hour or 7 day window, its monthly spend cap is the limit
    seat = polling.claude_reading(
        {"spend": {"used": {"amount_minor": 50_000, "exponent": 2},
                   "limit": {"amount_minor": 200_000, "exponent": 2}, "enabled": True}}
    )  # fmt: skip
    assert [(w["name"], w["used_percent"], w["window_minutes"]) for w in seat.windows] == [
        ("monthly", 25.0, 43200)
    ]
    # extra usage switched on beside the plan (the older `extra_usage` shape, in minor units):
    # shown, and never what makes an account count as spent
    extra = polling.claude_reading(
        {
            "five_hour": {"utilization": 10},
            "extra_usage": {"is_enabled": True, "monthly_limit": 5000, "used_credits": 5000,
                            "utilization": 0.9, "decimal_places": 2},
        }
    )  # fmt: skip
    assert [(w["name"], w["used_percent"]) for w in extra.windows] == [
        ("session", 10.0),
        ("extra usage", 100.0),
    ]
    from pepo.accounts.auto_switch import spent_until

    assert spent_until(extra.windows, 1_797_000_000_000) is None
    off = {
        "five_hour": {"utilization": 10},
        "extra_usage": {"is_enabled": False, "monthly_limit": 5000},
    }
    assert [w["name"] for w in polling.claude_reading(off).windows] == ["session"]
    assert polling.claude_extra_usage({"spend": {"balance": 12.5}}) == {
        "spent": None, "limit": None, "percent": None, "enabled": False,
    }  # fmt: skip
    assert (
        polling.claude_extra_usage({"spend": {"used": {"amount_minor": 1, "exponent": 9}}}) is None
    )
    r = polling.codex_reading(
        {
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 61,
                    "limit_window_seconds": 18000,
                    "reset_at": 1_797_000_100,
                },
                "secondary_window": {
                    "used_percent": 12,
                    "limit_window_seconds": 604800,
                    "reset_at": 1_797_500_000,
                },
            },
        },
        NOW,
    )
    assert [(w["name"], w["used_percent"], w["window_minutes"]) for w in r.windows] == [
        ("session", 61.0, 300),
        ("weekly", 12.0, 10080),
    ]
    assert r.plan == "plus" and polling.codex_reading({"rate_limit": {}}, NOW).kind == "unavailable"
    r = polling.grok_reading(
        {"config": {"creditUsagePercent": 42, "subscriptionTier": "SuperGrok",
                    "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "end": "2026-12-27T00:00:00Z"}}}
    )  # fmt: skip
    assert [(w["name"], w["used_percent"]) for w in r.windows] == [("weekly", 42.0)]
    r = polling.grok_reading({"monthlyLimit": {"val": "50"}, "used": {"val": 12.5}})
    assert [(w["name"], w["used_percent"], w["window_minutes"]) for w in r.windows] == [
        ("monthly", 25.0, 43200)
    ]
    # a free plan reports no percentage: unknown, never 0%
    assert polling.grok_reading({"config": {"subscriptionTier": "free"}}).kind == "unavailable"


def test_sign_in_files_are_read_as_orca_reads_them(tmp_path):
    reader = creds.SystemCredentials()
    claude_login_file(tmp_path / "c")
    login = reader.claude(tmp_path / "c", own=True)
    assert (login.token, login.plan, login.source) == (SECRET, "max_20x", "credentials-file")
    assert SECRET not in repr(login)  # a login never prints its token
    assert reader.claude(tmp_path / "none", own=False).token is None
    fx.codex_auth(tmp_path / "x", "team@example.test")
    codex = reader.codex(tmp_path / "x")
    assert codex and codex.account_id == "acct-team@example.test" and "FAKE" not in repr(codex)
    (tmp_path / "k").mkdir()
    (tmp_path / "k" / "auth.json").write_text(
        json.dumps({"OPENAI_API_KEY": "sk-x", "tokens": None})
    )
    assert reader.codex(tmp_path / "k") is None  # an API-key login has no plan usage
    far = "2099-01-01T00:00:00Z"
    grok = creds.parse_grok_login(
        json.dumps(
            {
                "other": {"key": "o-1"},
                "https://auth.x.ai::client": {
                    "key": "x-1",
                    "user_id": "u1",
                    "email": "g@example.test",
                    "expires_at": far,
                },
                "cursor::session": {"key": "c-1"},
            }
        )
    )
    assert grok and (grok.token, grok.email, grok.cursor_issued) == ("x-1", "g@example.test", False)
    only_cursor = creds.parse_grok_login(json.dumps({"cursor::session": {"key": "c-1"}}))
    assert only_cursor and only_cursor.cursor_issued


async def test_polling_asks_every_account_and_shows_the_one_that_never_ran(
    tmp_path, provider, caplog
):
    caplog.set_level(logging.DEBUG)
    d = await daemon(tmp_path)
    svc = d.service("usage")
    home = d.paths.agent_home
    claude_login_file(home / ".claude", SECRET)
    fx.codex_auth(home / ".codex", "own@example.test")
    # a Claude account nothing has run on yet
    sign_in = await d.invoke("accounts.add", {"provider": "claude"})
    fx.claude_login(Path(sign_in.home), "work@example.test")
    claude_login_file(Path(sign_in.home), "sk-test-NEVER-SHOWN-0002")
    await d.invoke("accounts.finish", {"provider": "claude", "account_id": sign_in.account_id})
    provider.answers["/api/oauth/usage"] = (
        200,
        {
            "five_hour": {"utilization": 20, "resets_at": 1_897_000_000},
            "seven_day": {"utilization": 55, "resets_at": 1_897_500_000},
        },
        {},
    )
    provider.answers["/backend-api/wham/usage"] = (
        200,
        {
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 9,
                    "limit_window_seconds": 18000,
                    "reset_at": 1_897_000_100,
                }
            },
        },
        {},
    )
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke("usage.poll-limits", {}, caller="terminal:t1")
    res = await d.invoke("usage.poll-limits", {})
    by = {(x.provider, x.account_id): x for x in res.limits}
    assert set(by) == {("claude", None), ("claude", sign_in.account_id), ("codex", None)}
    work = by[("claude", sign_in.account_id)]
    assert work.source == "usage-api" and not work.active and work.plan == "max_20x"
    assert [(w.name, w.used_percent) for w in work.windows] == [("session", 20.0), ("weekly", 55.0)]
    assert by[("codex", None)].plan == "plus" and by[("codex", None)].windows[0].used_percent == 9.0
    # the requests: one per account, each with that account's own token and orca's headers
    claude_reqs = [h for path, h in provider.requests if path == "/api/oauth/usage"]
    assert sorted(h["authorization"] for h in claude_reqs) == [
        f"Bearer {SECRET}", "Bearer sk-test-NEVER-SHOWN-0002",
    ]  # fmt: skip
    assert claude_reqs[0]["anthropic-beta"] == "oauth-2025-04-20"
    codex_req = next(h for path, h in provider.requests if path.startswith("/backend-api"))
    assert (
        codex_req["chatgpt-account-id"] == "acct-own@example.test"
        and codex_req["openai-beta"] == "codex-1"
    )
    # no token in what was stored, published, returned or logged
    blob = json.dumps(res.model_dump(mode="json")) + json.dumps(d.events) + caplog.text
    blob += (d.paths.home / "usage-limit-sources.json").read_text()
    blob += "".join(str(tuple(r)) for r in d.store.conn.execute("SELECT * FROM usage_limits"))
    for secret in (SECRET, "NEVER-SHOWN", "FAKE-ACCESS-TOKEN"):
        assert secret not in blob
    # asked again at once: nothing is sent (5 minutes), unless the person presses Refresh
    sent = len(provider.requests)
    await svc.poller.poll()
    assert len(provider.requests) == sent
    await d.invoke("usage.poll-limits", {"provider": "codex"})
    assert len(provider.requests) == sent + 1
    # a reading an agent reported itself afterwards is newer and replaces the polled one
    await d.invoke(
        "usage.report-limits", {"payload": {"rate_limits": {"five_hour": {"used_percentage": 99}}}}
    )
    own = next(
        x
        for x in (await d.invoke("usage.limits", {})).limits
        if (x.provider, x.account_id) == ("claude", None)
    )
    assert own.source == "live-session" and own.windows[0].used_percent == 99.0


async def test_polling_is_behind_orcas_switch_and_reads_nothing_when_off(tmp_path, provider):
    d = await daemon(tmp_path)
    fake = creds.FakeCredentials()
    svc = d.service("usage")
    svc.poller.reader = fake
    home = d.paths.agent_home
    fake.claude_logins[str(home / ".claude")] = creds.ClaudeLogin("tok-a", plan="pro")
    provider.answers["/api/oauth/usage"] = (200, {"five_hour": {"utilization": 5}}, {})
    state = await d.invoke("usage.polling", {})
    assert state.claude_enabled is True and state.interval_ms == 15 * 60 * 1000  # orca's defaults
    assert read_settings(d.paths).claude_oauth_usage_enabled is True
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke("usage.set-polling", {"enabled": False}, caller="chat:c1")
    off = await d.invoke("usage.set-polling", {"enabled": False})
    assert off.claude_enabled is False and d.events_of("settings.changed")
    await d.invoke("usage.poll-limits", {})
    # off: the Claude sign-in is not even read; Codex has no switch (as in orca)
    assert [r for r in fake.reads if r[0] == "claude"] == []
    assert [r[0] for r in fake.reads] == ["codex"]
    assert not any(path == "/api/oauth/usage" for path, _h in provider.requests)
    await d.invoke("usage.set-polling", {"enabled": True})
    res = await d.invoke("usage.poll-limits", {"provider": "claude"})
    assert [r for r in fake.reads if r[0] == "claude"] == [("claude", str(home / ".claude"))]
    assert res.limits[0].windows[0].used_percent == 5.0 and res.limits[0].plan == "pro"


async def test_polling_failures_say_why_and_back_off(tmp_path, provider):
    d = await daemon(tmp_path)
    fake = creds.FakeCredentials()
    svc = d.service("usage")
    svc.poller.reader = fake
    home = d.paths.agent_home
    fake.claude_logins[str(home / ".claude")] = creds.ClaudeLogin(SECRET)
    fake.codex_logins[str(home / ".codex")] = creds.CodexLogin("tok-c")
    (home / ".grok").mkdir(parents=True)
    (home / ".grok" / "auth.json").write_text("{}")
    fake.grok_logins[str(home / ".grok")] = creds.GrokLogin("tok-g", expires_at=1)
    provider.answers["/api/oauth/usage"] = (401, {"error": {"message": f"bad token {SECRET}"}}, {})
    provider.answers["/backend-api/wham/usage"] = (429, {}, {"Retry-After": "120"})
    res = await d.invoke("usage.poll-limits", {})
    by = {x.provider: x for x in res.limits}
    assert "sign-in expired" in by["claude"].error and by["claude"].windows == []
    assert by["codex"].error == "Codex usage is temporarily rate limited."
    assert "Grok sign-in expired" in by["grok"].error  # an expired token is never sent
    assert not any(path.startswith("/v1/billing") for path, _h in provider.requests)
    assert SECRET not in json.dumps(res.model_dump(mode="json"))
    attempts = svc.poller.attempts
    now = int(time.time() * 1000)
    assert 25_000 < attempts[("claude", "")].next_at - now <= 31_000  # 30 seconds, then doubling
    assert 115_000 < attempts[("codex", "")].next_at - now <= 121_000  # the provider's Retry-After
    # Refresh does not override a provider's "come back later"
    sent = len(provider.requests)
    await d.invoke("usage.poll-limits", {"provider": "codex"})
    assert len(provider.requests) == sent
    # a later good answer clears the error
    provider.answers["/api/oauth/usage"] = (200, {"seven_day": {"utilization": 70}}, {})
    res = await d.invoke("usage.poll-limits", {"provider": "claude"})
    claude = next(x for x in res.limits if x.provider == "claude")
    assert claude.error is None and claude.windows[0].name == "weekly"


async def test_a_sandbox_home_asks_no_real_provider(tmp_path, monkeypatch):
    for var in polling.URL_ENV.values():
        monkeypatch.delenv(var, raising=False)
    d = await daemon(tmp_path)
    svc = d.service("usage")
    fake = creds.FakeCredentials()
    svc.poller.reader = fake
    fake.claude_logins[str(d.paths.agent_home / ".claude")] = creds.ClaudeLogin(SECRET)
    called = []
    svc.poller.get = lambda *a, **k: called.append(a)  # type: ignore[assignment]
    assert all(polling.url_for(p) is None for p in polling.POLLED)
    assert (await d.invoke("usage.polling", {})).can_ask is False
    await d.invoke("usage.poll-limits", {})
    assert called == [] and fake.reads == [] and svc.poller._task is None


async def test_grok_usage_pane_reading(tmp_path, provider):
    d = await daemon(tmp_path)
    home = d.paths.agent_home / ".grok"
    home.mkdir(parents=True)
    (home / "auth.json").write_text(
        json.dumps({"https://auth.x.ai": {"key": "xai-test-NEVER-SHOWN", "user_id": "u-9",
                                          "email": "g@example.test", "expires_at": "2099-01-01T00:00:00Z"}})
    )  # fmt: skip
    provider.answers["/v1/billing"] = (
        200,
        {
            "config": {
                "creditUsagePercent": 63.4,
                "subscriptionTier": "SuperGrok",
                "billingPeriodEnd": "2026-12-27T00:00:00Z",
            }
        },
        {},
    )
    res = await d.invoke("usage.poll-limits", {"provider": "grok"})
    grok = res.limits[0]
    assert (grok.provider, grok.plan, grok.source) == ("grok", "SuperGrok", "usage-api")
    assert [(w.name, w.used_percent) for w in grok.windows] == [("weekly", 63.4)]
    path, headers = provider.requests[-1]
    assert path == "/v1/billing?format=credits"
    assert headers["x-xai-token-auth"] == "xai-grok-cli" and headers["x-userid"] == "u-9"
    assert "NEVER-SHOWN" not in json.dumps(res.model_dump(mode="json"))


# ---------------------------------------------------------------- GitHub Copilot


COPILOT_USER = {
    "login": "Octo-Dev",
    "copilot_plan": "individual_pro_plus",
    "quota_reset_date_utc": "2099-01-01T00:00:00Z",
    "quota_snapshots": {
        "premium_interactions": {"entitlement": 1500, "remaining": 1125, "percent_remaining": 75.0},
        "chat": {"unlimited": True},
        "completions": {"entitlement": 0},
    },
}


def test_copilot_usage_is_read_without_any_token(tmp_path):
    """orca's order (copilot-fetcher.ts): who Copilot CLI is signed in as, then gh when gh is the
    same person, then Copilot's own fresh cached copy."""
    from pepo.usage import copilot

    home = tmp_path / "home"
    (home / ".copilot").mkdir(parents=True)
    now = 1_797_000_000_000
    assert copilot.resolve(home, {}, gh=lambda host: (COPILOT_USER, ""), now=now).kind == "no-login"
    # Copilot writes JSONC: a comment and a trailing comma are fine
    (home / ".copilot" / "config.json").write_text(
        '// written by copilot\n{"lastLoggedInUser": {"login": "octo-dev",'
        ' "host": "https://github.com"},}\n'
    )
    asked: list[str] = []

    def gh(host: str):
        asked.append(host)
        return COPILOT_USER, ""

    got = copilot.resolve(home, {}, gh=gh, now=now)
    assert asked == ["github.com"] and got.kind == "ok" and got.plan == "Pro+"
    assert [(w["name"], w["used_percent"], w["window_minutes"]) for w in got.windows] == [
        ("AIC", 25.0, 43200),
        ("Chat", 0.0, 43200),
    ]
    assert got.windows[0]["resets_at"] == 4_070_908_800_000
    # gh is signed in as someone else and Copilot has no cached copy: said, never mixed up
    other = copilot.resolve(
        home, {}, gh=lambda host: ({**COPILOT_USER, "login": "boss"}, ""), now=now
    )
    assert other.kind == "unavailable" and "@boss" in other.error and "@octo-dev" in other.error
    # no gh at all: Copilot's own cached answer, when it is fresh and for this login and host
    cache = home / ("Library/Caches" if sys.platform == "darwin" else ".cache") / "copilot"
    cache.mkdir(parents=True)

    def write_cache(at: str, **change) -> None:
        entry = {"retrievedAt": at, "response": {**COPILOT_USER, **change}}
        (cache / "copilot-user-cache.json").write_text(
            json.dumps({"copilotUserCache": {"k": entry}})
        )

    write_cache("2026-12-17T00:00:00Z")
    cached = copilot.resolve(home, {}, gh=lambda host: (None, "no-login"), now=now)
    assert cached.kind == "ok" and cached.windows[0]["used_percent"] == 25.0
    assert copilot.resolve(home, {}, gh=None, now=now).kind == "ok"  # a sandbox never runs gh
    write_cache("2026-11-01T00:00:00Z")  # older than a week
    stale = copilot.resolve(home, {}, gh=lambda host: (None, "failed"), now=now)
    assert stale.kind == "failed" and "gh auth login" in stale.error
    write_cache("2026-12-17T00:00:00Z", login="someone-else")
    assert copilot.resolve(home, {}, gh=None, now=now).kind == "unavailable"
    write_cache("2026-12-17T00:00:00Z", endpoints={"api": "https://api.ghe.example.test"})
    assert copilot.resolve(home, {}, gh=None, now=now).kind == "unavailable"
    assert copilot.normalize_host("https://GHE.example.test/x") == "ghe.example.test"
    assert copilot.plan_of({"access_type_sku": "free_limited_copilot"}) == "Free"
    assert copilot._gh_kind("HTTP 404: Not Found") == "unavailable"
    assert copilot._gh_kind("gh: To get started, run: gh auth login") == "no-login"


async def test_copilot_plan_usage_through_the_github_cli(tmp_path, monkeypatch):
    """usage.poll-limits with a stand-in `gh`: the answer is stored and listed like the others."""
    d = await daemon(tmp_path)
    home = d.paths.agent_home
    stub = tmp_path / "gh-stub"
    log = tmp_path / "gh-calls"
    stub.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"print(json.dumps({COPILOT_USER!r}))\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PEPO_GH_BIN", str(stub))
    # a sandbox home asks nobody, and with no Copilot sign-in there is nothing to ask about
    assert polling.url_for("copilot") is None
    monkeypatch.setenv("PEPO_COPILOT_USAGE_GH", "1")
    assert [t for t in d.service("usage").poller.targets("copilot")] == []
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "config.json").write_text(
        json.dumps({"loggedInUsers": [{"login": "octo-dev", "host": "github.com"}]})
    )
    res = await d.invoke("usage.poll-limits", {"provider": "copilot"})
    (row,) = [p for p in res.limits if p.provider == "copilot"]
    assert (row.plan, row.source, row.account_id) == ("Pro+", "usage-api", None)
    assert [(w.name, w.used_percent) for w in row.windows] == [("AIC", 25.0), ("Chat", 0.0)]
    assert log.read_text().splitlines() == ["api /copilot_internal/user"]
    state = await d.invoke("usage.polling", {})
    assert "copilot" in state.providers and state.can_ask is True


async def test_a_redirect_never_carries_the_sign_in_to_another_host(tmp_path, provider):
    """urllib follows a redirect with the Authorization header; the usage request must not."""
    other = Provider()  # another host (localhost is not 127.0.0.1 to an origin check)
    try:
        elsewhere = other.base.replace("127.0.0.1", "localhost") + "/api/oauth/usage"
        other.answers["/api/oauth/usage"] = (200, {"five_hour": {"utilization": 5}}, {})
        provider.answers["/api/oauth/usage"] = (302, {}, {"Location": elsewhere})
        res = polling.http_get(provider.base + "/api/oauth/usage", {"Authorization": "Bearer x"})
        assert res.status == 302 and other.requests == []
        d = await daemon(tmp_path)
        fake = creds.FakeCredentials()
        d.service("usage").poller.reader = fake
        fake.claude_logins[str(d.paths.agent_home / ".claude")] = creds.ClaudeLogin(SECRET)
        out = await d.invoke("usage.poll-limits", {"provider": "claude"})
        assert other.requests == []
        assert out.limits[0].error == "Claude usage request failed (HTTP 302)."
        # and only web addresses are asked: a stand-in address of another kind is refused
        with pytest.raises(ConnectionError):
            polling.http_get("file:///etc/hosts", {"Authorization": "Bearer x"})
    finally:
        other.close()


async def test_an_agent_that_is_off_is_not_asked_about(tmp_path, provider):
    """orca's provider-usage-policy.ts: the agent's own switch stops its usage requests."""
    d = await daemon(tmp_path)
    fake = creds.FakeCredentials()
    svc = d.service("usage")
    svc.poller.reader = fake
    home = d.paths.agent_home
    fake.claude_logins[str(home / ".claude")] = creds.ClaudeLogin("tok-a")
    fake.codex_logins[str(home / ".codex")] = creds.CodexLogin("tok-c")
    (home / ".grok").mkdir(parents=True)
    (home / ".grok" / "auth.json").write_text("{}")
    fake.grok_logins[str(home / ".grok")] = creds.GrokLogin("tok-g")
    update_settings(d.paths, {"disabled_agents": ["codex", "grok", "copilot", "claude"]})
    state = await d.invoke("usage.polling", {})
    # Claude Agent Teams is still on, and its lead is Claude Code
    assert state.providers == ["claude"] and state.claude_enabled is True
    await d.invoke("usage.poll-limits", {})
    assert [r[0] for r in fake.reads] == ["claude"]
    assert {path.split("?")[0] for path, _h in provider.requests} == {"/api/oauth/usage"}
    update_settings(
        d.paths, {"disabled_agents": ["codex", "grok", "copilot", "claude", "claude-agent-teams"]}
    )
    fake.reads.clear()
    provider.requests.clear()
    assert (await d.invoke("usage.polling", {})).providers == []
    await d.invoke("usage.poll-limits", {})
    assert fake.reads == [] and provider.requests == []
    update_settings(d.paths, {"disabled_agents": []})
    assert (await d.invoke("usage.polling", {})).providers == list(polling.POLLED)

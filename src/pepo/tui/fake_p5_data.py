"""Demo data for the P5 data pages (`pepo tui demo`, screenshots): made-up usage, sessions,
accounts and MCP servers behind the same calls the daemon answers. Every name, email and number
here is invented. Switches work in memory; anything that would need a real agent or a real file
(sign-in, resume, adding a server) says it is the demo.

    fake_p5_data.install(client, now_ms=DEMO_NOW)
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts.rpc import ErrorCode, RpcError

H = 3_600_000
DEMO_ONLY = "This is the demo: nothing is signed in, resumed or written here."


def _totals(
    sessions: int, turns: int, inp: int, out: int, read: int, write: int, cost: float
) -> dict[str, Any]:
    return {
        "sessions": sessions,
        "turns": turns,
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": read,
        "cache_write_tokens": write,
        "total_tokens": inp + out + read + write,
        "estimated_cost_usd": cost,
    }


def install(client: Any, *, now_ms: int) -> None:
    project = client.projects[0].name if client.projects else "acme/web"
    worktree = client.worktrees[0] if client.worktrees else None
    enabled = {"claude": True, "codex": True, "opencode": False, "muse": False}
    search = {"enabled": True, "history_days": None}
    active: dict[str, str | None] = {"claude": "acc-work", "codex": None}
    servers = [
        c.McpServer(id="mcp_docs", name="docs", transport="command", detail="npx -y docs-mcp",
                    command="npx", args=["-y", "docs-mcp"], env_keys=["DOCS_TOKEN"],
                    status={"claude": "written", "codex": "written", "cursor": "missing"}),
        c.McpServer(id="mcp_linear", name="linear", transport="http",
                    detail="https://mcp.example.test/mcp", url="https://mcp.example.test/mcp",
                    header_keys=["Authorization"], agents_off=["codex"],
                    status={"claude": "written", "codex": "off"}),
    ]  # fmt: skip
    sessions = [
        c.SessionRow(id="claude:demo-1", agent="claude", session_id="demo-1",
                     title="Fix the rounding in invoice totals", title_kind="named",
                     cwd=worktree.path if worktree else "/work/web", branch="fix-rounding",
                     model="claude-sonnet-4-5", file_path="/demo/demo-1.jsonl",
                     created_at=now_ms - 3 * H, updated_at=now_ms - 2 * H, modified_at=now_ms - 2 * H,
                     message_count=14, total_tokens=182_000, resume_command="claude --resume demo-1",
                     worktree_id=worktree.id if worktree else None, project_label=project),
        c.SessionRow(id="codex:demo-2", agent="codex", session_id="demo-2",
                     title="why does the importer crash on empty rows",
                     cwd="/work/api", model="gpt-5.1-codex", file_path="/demo/rollout-demo-2.jsonl",
                     created_at=now_ms - 26 * H, updated_at=now_ms - 25 * H, modified_at=now_ms - 25 * H,
                     message_count=6, total_tokens=41_000, resume_command="codex resume demo-2",
                     project_label="api"),
    ]  # fmt: skip
    messages = [
        c.SessionMessage(index=0, role="user", text="The invoice total is off by a cent. Find out why.", timestamp=now_ms - 3 * H),
        c.SessionMessage(index=1, role="assistant", text="Each line was rounded before the sum. I sum first and round once, and added a test with three lines of 0.335.", timestamp=now_ms - 3 * H + 60_000),
    ]  # fmt: skip

    def scan() -> list[dict[str, Any]]:
        return [
            c.UsageScanState(provider=p, enabled=on, has_data=on, files=12 if on else 0,
                             last_scan_completed_at=now_ms - 60_000 if on else None).model_dump(mode="json")
            for p, on in enabled.items()
        ]  # fmt: skip

    def usage_summary(p: dict[str, Any]) -> dict[str, Any]:
        rows = {
            "claude": _totals(18, 412, 96_000, 151_000, 4_210_000, 388_000, 6.42),
            "codex": _totals(7, 96, 1_240_000, 87_000, 610_000, 0, 2.18),
        }
        wanted = [k for k in rows if enabled[k] and p.get("provider", "all") in ("all", k)]
        total = _totals(0, 0, 0, 0, 0, 0, 0.0)
        for k in wanted:
            for key, value in rows[k].items():
                total[key] += value
        snapshot = c.UsageSnapshot(
            scan=[c.UsageScanState(**s) for s in scan()],
            summary=c.UsageSummary(provider=p.get("provider", "all"), scope=p.get("scope", "all"),
                                   range=p.get("range", "30d"), cache_reuse_rate=0.78 if wanted else None,
                                   top_model="claude-sonnet-4-5" if "claude" in wanted else "gpt-5.1-codex" if wanted else None,
                                   top_project=project if wanted else None, active_days=9 if wanted else 0, **total),
            providers=[c.UsageSummary(provider=k, **rows[k]) for k in wanted],
            models=[c.UsageBreakdownRow(key=k, label="claude-sonnet-4-5" if k == "claude" else "gpt-5.1-codex",
                                        provider=k, **rows[k]) for k in wanted],
            projects=[c.UsageBreakdownRow(key=project, label=project, **total)] if wanted else [],
            recent_sessions=[
                c.UsageSessionRow(provider=s.agent, session_id=s.session_id, last_active_at=s.updated_at or now_ms,
                                  project_label=s.project_label or "", model=s.model, turns=s.message_count // 2,
                                  total_tokens=s.total_tokens)
                for s in sessions if s.agent in wanted
            ],
        )  # fmt: skip
        return snapshot.model_dump(mode="json")

    def set_enabled(p: dict[str, Any]) -> dict[str, Any]:
        enabled[p["provider"]] = bool(p["enabled"])
        return {"scan": scan()}

    polling = {"claude_enabled": True, "interval_ms": 15 * 60_000,
               "providers": ["claude", "codex", "grok"], "can_ask": False}  # fmt: skip

    def set_polling(p: dict[str, Any]) -> dict[str, Any]:
        polling["claude_enabled"] = bool(p["enabled"])
        return dict(polling)

    def limits(_p: dict[str, Any]) -> dict[str, Any]:
        window = c.RateLimitWindow
        out = [
            c.ProviderLimits(provider="claude", account_id="acc-work", account_label="work@example.test",
                             active=active["claude"] == "acc-work", updated_at=now_ms - 60_000,
                             windows=[window(name="session", used_percent=37, window_minutes=300, resets_at=now_ms + 2 * H),
                                      window(name="weekly", used_percent=12, window_minutes=10080, resets_at=now_ms + 90 * H)]),
            c.ProviderLimits(provider="codex", account_label="System default", plan="plus",
                             active=active["codex"] is None, updated_at=now_ms - H,
                             windows=[window(name="session", used_percent=61, window_minutes=300, resets_at=now_ms + H)]),
        ]  # fmt: skip
        return c.RateLimitsState(limits=out).model_dump(mode="json")

    def status() -> dict[str, Any]:
        on = search["enabled"]
        return c.SessionIndexStatus(enabled=bool(on), history_days=search["history_days"], sessions=len(sessions),
                                    indexed_sessions=len(sessions) if on else 0, indexed_messages=20 if on else 0,
                                    last_scan_at=now_ms - 30_000, size_bytes=96 * 1024).model_dump(mode="json")  # fmt: skip

    def session_list(p: dict[str, Any]) -> dict[str, Any]:
        text = (p.get("query") or "").lower()
        rows = [
            s for s in sessions if text in s.title.lower() and p.get("agent") in (None, s.agent)
        ]
        return {
            "sessions": [s.model_dump(mode="json") for s in rows],
            "total": len(rows),
            "status": status(),
        }

    def session_search(p: dict[str, Any]) -> dict[str, Any]:
        words = p["query"].lower().split()
        hits = [
            c.SessionHit(session=s, snippet=f"… «{words[0]}» …", role="assistant", message_index=1).model_dump(mode="json")
            for s in sessions
            if search["enabled"] and words and all(w in (s.title + " rounded sum test crash").lower() for w in words)
        ]  # fmt: skip
        return {"hits": hits, "total": len(hits), "status": status()}

    def session_show(p: dict[str, Any]) -> dict[str, Any]:
        row = next((s for s in sessions if p["id"] in (s.id, s.session_id)), sessions[0])
        return c.SessionTranscript(session=row, messages=messages, total=len(messages)).model_dump(
            mode="json"
        )

    def set_search(p: dict[str, Any]) -> dict[str, Any]:
        if p.get("enabled") is not None:
            search["enabled"] = p["enabled"]
        if p.get("all_history"):
            search["history_days"] = None
        elif p.get("history_days"):
            search["history_days"] = p["history_days"]
        client.settings.session_search_enabled = bool(search["enabled"])
        client.settings.session_search_history_days = search["history_days"]
        return status()

    def accounts(_p: dict[str, Any] | None = None) -> dict[str, Any]:
        work = c.Account(
            id="acc-work",
            provider="claude",
            label="work@example.test",
            email="work@example.test",
            organization="Example Inc",
            home="/demo/accounts/claude/acc-work/home",
            created_at=now_ms - 99 * H,
        )
        return c.AccountsState(
            providers=[
                c.ProviderAccounts(provider="claude", name="Claude", accounts=[work], active_account_id=active["claude"],
                                   system_default=c.SystemDefault(home="/demo/.claude", email="me@example.test")),
                c.ProviderAccounts(provider="codex", name="Codex", active_account_id=active["codex"],
                                   system_default=c.SystemDefault(home="/demo/.codex", email="me@example.test", plan="plus")),
                c.ProviderAccounts(provider="opencode", name="OpenCode",
                                   system_default=c.SystemDefault(home="/demo/.local/share")),
                c.ProviderAccounts(provider="devin", name="Devin",
                                   system_default=c.SystemDefault(home="/demo/.local/share")),
            ],
            switch_policy=client.settings.account_switch_running_sessions,
            automatic_switching=automatic["on"],
            local_sign_ins=[
                c.LocalSignIn(provider="grok", name="Grok", signed_in=True, who="me@example.test",
                              detail="~/.grok/auth.json", usage=True),
                c.LocalSignIn(provider="copilot", name="GitHub Copilot"),
            ],
        ).model_dump(mode="json")  # fmt: skip

    automatic = {"on": False}

    def set_automatic(p: dict[str, Any]) -> dict[str, Any]:
        if p.get("enabled") is not None:
            automatic["on"] = bool(p["enabled"])
        return accounts()

    def select(p: dict[str, Any]) -> dict[str, Any]:
        active[p["provider"]] = p.get("account_id")
        label = "work@example.test" if p.get("account_id") else "System default"
        return c.AccountSwitchResult(state=c.AccountsState(**accounts()), provider=p["provider"],
                                     account_id=p.get("account_id"), account_label=label).model_dump(mode="json")  # fmt: skip

    def mcp_state(_p: dict[str, Any] | None = None) -> dict[str, Any]:
        agents = [
            c.McpAgent(id="claude", name="Claude", user_file="/demo/.claude.json", project_file=".mcp.json", format="json", present=True),
            c.McpAgent(id="codex", name="Codex", user_file="/demo/.codex/config.toml", project_file=".codex/config.toml", format="toml", present=True),
        ]  # fmt: skip
        found = [c.DiscoveredMcpServer(key="demo-found", name="browser", transport="command",
                                       detail="npx @example/browser-mcp", agents=["codex"],
                                       files=["/demo/.codex/config.toml"])]  # fmt: skip
        return c.McpState(servers=servers, discovered=found, agents=agents).model_dump(mode="json")

    def mcp_update(p: dict[str, Any]) -> dict[str, Any]:
        for s in servers:
            if s.id == p["id"] and p.get("enabled") is not None:
                s.enabled = p["enabled"]
        return mcp_state()

    def mcp_catalog() -> dict[str, Any]:
        from pepo.contracts import r2_data as r2
        from pepo.mcp import catalog

        return r2.McpCatalog(
            categories=list(catalog.CATEGORIES),
            entries=[
                r2.McpCatalogEntry(id=e.id, name=e.name, line=e.line, url=e.url, sign_in=e.sign_in,  # type: ignore[arg-type]
                                   category=e.category, header_keys=[k for k, _v in e.headers])
                for e in catalog.CATALOG
            ],
        ).model_dump(mode="json")  # fmt: skip

    def refuse(_p: dict[str, Any]) -> Any:
        raise RpcError(ErrorCode.REFUSED, DEMO_ONLY)

    client.handlers.update(
        {
            "usage.summary": usage_summary,
            "usage.refresh": lambda p: {"scan": scan()},
            "usage.set-enabled": set_enabled,
            "usage.stats": lambda p: c.StatsSummary(total_agents_spawned=42, total_agent_time_ms=19 * H,
                                                     total_prs_created=6, first_event_at=now_ms - 400 * H).model_dump(mode="json"),
            "usage.limits": limits,
            "usage.poll-limits": limits,
            "usage.polling": lambda p: dict(polling),
            "usage.set-polling": set_polling,
            "sessions.list": session_list,
            "sessions.search": session_search,
            "sessions.show": session_show,
            "sessions.status": lambda p: status(),
            "sessions.set-search": set_search,
            "sessions.reindex": lambda p: status(),
            "sessions.clear-index": lambda p: set_search({"enabled": False}),
            "sessions.resume": refuse,
            "sessions.delete": refuse,
            "sessions.subagents": lambda p: {"parent": session_show(p)["session"], "subagents": []},
            "accounts.list": accounts,
            "accounts.select": select,
            "accounts.set-automatic": set_automatic,
            "accounts.sessions": lambda p: {"sessions": []},
            "accounts.add": refuse,
            "accounts.remove": refuse,
            "accounts.rename": refuse,
            "accounts.restart-sessions": refuse,
            "mcp.list": mcp_state,
            "mcp.catalog": lambda p: mcp_catalog(),
            "mcp.sign-in": refuse,
            "mcp.sign-out": refuse,
            "mcp.sign-in-cancel": mcp_state,
            "mcp.sync": mcp_state,
            "mcp.update": mcp_update,
            "mcp.add": refuse,
            "mcp.remove": refuse,
            "mcp.import": refuse,
        }
    )  # fmt: skip

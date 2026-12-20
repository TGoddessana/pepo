"""Switching to the next account when the selected one has hit its limit: orca's "Switch
accounts automatically" (tmp/orca/src/main/providers/accounts/automatic-account-switch.ts,
next-account-resolution.ts).

orca's rules, kept:
- Off unless the person turns it on (automaticAccountSwitching, host-owned-settings.ts:50).
- Claude and Codex only (MANAGED_ACCOUNT_LANES, automatic-account-switch.ts:35-46).
- The next account is the first later one in the person's order, wrapping around
  (accountsAfterInOrder, src/shared/agent-accounts/next-account-in-order.ts:5-14), that is not
  paused, is signed in, is not cooling down, and whose fresh usage reading (30 minutes) does not
  show it spent; an account with no reading is eligible (next-account-resolution.ts:181-232).
- The account that hit its limit cools down until the limit resets, so pepo does not come back
  to it early (accountCooldowns).
- With a sign-in variable in pepo's environment (ANTHROPIC_API_KEY ...) and System default
  selected, the agent is not on a subscription at all: no switch (automatic-account-switch.ts:
  109-113, CLAUDE_NON_SUBSCRIPTION_ENV).
- Running agents follow the person's "when switching" setting, as for a switch by hand.

pepo's difference: orca switches when a session is cut off by the limit; pepo has no such cut
to hook into for every agent, so the signal is the plan usage reading itself: a window at 100%
that has not reset yet (the status line of a running agent, or usage polling).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pepo.contracts import p5_data as c
from pepo.contracts.ids import now_ms
from pepo.settings import read_settings

from . import providers

if TYPE_CHECKING:
    from .service import AccountService

log = logging.getLogger("pepo.accounts")

SWITCHED = ("claude", "codex")
SYSTEM_KEY = ""  # the cooldown key of System default
UNKNOWN_RESET_MS = 60 * 60 * 1000  # a spent window that names no reset: look again in an hour


def spent_until(windows: list[dict[str, Any]], now: int) -> int | None:
    """When the latest spent window resets; None when the account has room (orca
    spentLimitWindowsUntil, src/shared/agent-usage/rate-limits/rate-limit-spent-windows.ts:26-49).
    A window that already reset counts as room."""
    until: int | None = None
    for w in windows:
        if w.get("name") == "extra usage":
            continue  # a balance beside the plan (pepo.usage.polling.EXTRA_USAGE), not a limit
        try:
            used = float(w.get("used_percent") or 0)
        except (TypeError, ValueError):
            continue
        if used < 100:
            continue
        reset = w.get("resets_at")
        if isinstance(reset, (int, float)) and reset > 0:
            if reset <= now:
                continue
            until = max(until or 0, int(reset))
        else:
            until = max(until or 0, now + UNKNOWN_RESET_MS)
    return until


class AutoSwitch:
    def __init__(self, service: AccountService):
        self.svc = service
        self.last: c.AutomaticSwitch | None = None
        self._busy: set[str] = set()
        self._state = self._load()

    # -------------------------------------------------------------- state (no secrets)

    def _file(self) -> Path:
        return self.svc.paths.accounts / "automatic-switch.json"

    def _load(self) -> dict[str, dict[str, int]]:
        try:
            raw = json.loads(self._file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out: dict[str, dict[str, int]] = {}
        for provider, table in raw.items() if isinstance(raw, dict) else []:
            if isinstance(table, dict):
                out[str(provider)] = {
                    str(k): int(v) for k, v in table.items() if isinstance(v, (int, float))
                }
        return out

    def _save(self) -> None:
        path = self._file()
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)

    def cooldowns(self, provider: str) -> dict[str, int]:
        return dict(self._state.get(provider, {}))

    def _cool(self, provider: str, key: str, until: int) -> None:
        now = now_ms()
        table = {k: v for k, v in self._state.get(provider, {}).items() if v > now}
        table[key] = until
        self._state[provider] = table
        self._save()

    # -------------------------------------------------------------- readings

    def _readings(self, provider: str) -> dict[str, tuple[list[dict[str, Any]], int]]:
        """account key -> (windows, when read), from what service('usage') stored."""
        out: dict[str, tuple[list[dict[str, Any]], int]] = {}
        try:
            rows = self.svc.conn.execute(
                "SELECT account_key, windows, updated_at FROM usage_limits WHERE provider=?",
                (provider,),
            ).fetchall()
        except Exception:
            return out
        for row in rows:
            try:
                windows = json.loads(row["windows"])
            except ValueError:
                continue
            if isinstance(windows, list):
                out[row["account_key"]] = (windows, int(row["updated_at"]))
        return out

    def next_account(self, provider: str, now: int) -> tuple[str | None, str | None]:
        """(the account to move to, None) or (None, why there is none)."""
        from .service import FRESH_READING_MS

        current, _at = self.svc.selection(provider)
        ordered = [self.svc._account(r) for r in self.svc.ordered(provider)]
        ids = [a.id for a in ordered]
        if current in ids:
            at = ids.index(current)
            candidates = ordered[at + 1 :] + ordered[:at]
        else:
            candidates = ordered
        if not candidates:
            return None, "no-other-account"
        paused = set(read_settings(self.svc.paths).paused_accounts.get(provider, []))
        cooling = self.cooldowns(provider)
        readings = self._readings(provider)
        seen = {"paused": False, "not-signed-in": False, "cooling-down": False}
        for account in candidates:
            if account.id in paused:
                seen["paused"] = True
                continue
            if account.needs_sign_in:
                seen["not-signed-in"] = True
                continue
            if cooling.get(account.id, 0) > now:
                seen["cooling-down"] = True
                continue
            windows, read_at = readings.get(account.id, ([], 0))
            if now - read_at <= FRESH_READING_MS and spent_until(windows, now) is not None:
                seen["cooling-down"] = True
                continue
            return account.id, None
        for reason in ("cooling-down", "not-signed-in", "paused"):
            if seen[reason]:
                return None, reason
        return None, "no-other-account"

    # -------------------------------------------------------------- the trigger

    def on_reading(self, provider: str, account_id: str | None) -> None:
        """service('usage') stored a new plan usage reading for this account."""
        if provider not in SWITCHED or provider in self._busy:
            return
        svc = self.svc
        if not read_settings(svc.paths).automatic_account_switching:
            return
        current, _at = svc.selection(provider)
        if current != account_id:
            return  # only the account new agents run on matters
        now = now_ms()
        windows, _read_at = self._readings(provider).get(account_id or SYSTEM_KEY, ([], 0))
        until = spent_until(windows, now)
        if until is None:
            return
        if current is None and providers.stripped_auth_env(provider, os.environ):
            return  # the agent runs on a key from the environment, not on a subscription
        if self.cooldowns(provider).get(account_id or SYSTEM_KEY, 0) >= until:
            return  # this limit was already acted on
        self._cool(provider, account_id or SYSTEM_KEY, until)
        target, reason = self.next_account(provider, now)
        label = svc.label(provider, current) or ""
        if target is None:
            self.last = c.AutomaticSwitch(
                provider=provider, at=now, from_label=label, reason=reason
            )
            svc.daemon.publish("accounts.auto-switched", self.last)
            return
        self._busy.add(provider)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._busy.discard(provider)
            return
        task = loop.create_task(self._switch(provider, target, label, now))
        svc._tasks.add(task)
        task.add_done_callback(svc._tasks.discard)

    async def _switch(self, provider: str, target: str, from_label: str, at: int) -> None:
        svc = self.svc
        try:
            result = await svc.select(provider, target, "policy")
        except Exception as e:
            log.warning("automatic account switch failed: %s", getattr(e, "message", e))
            self.last = c.AutomaticSwitch(
                provider=provider, at=at, from_label=from_label, reason="not-signed-in"
            )
        else:
            self.last = c.AutomaticSwitch(
                provider=provider, at=at, from_label=from_label, to_label=result.account_label
            )
            log.info("switched %s account automatically", provider)
        finally:
            self._busy.discard(provider)
        svc.daemon.publish("accounts.auto-switched", self.last)

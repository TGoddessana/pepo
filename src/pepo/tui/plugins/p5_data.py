"""The P5 data pages in the TUI (docs/11): palette entries, and plan usage in the Home panel.

Palette: "Agent Session History" (the search page), "Stats & Usage", "AI Provider Accounts" and
"MCP servers" open their page; "Switch Claude account: <name>" selects an account right there,
one entry per account that is not the selected one (orca's account switcher sits in its status
bar; a terminal has the palette for that).

Sign-in: SignIns opens the agent's own login in a terminal tab and adds the account when that
terminal ends (Settings > AI Provider Accounts > Add account).

Home panel: a "PLAN USAGE" block with the 5 hour and weekly meters of the selected accounts, the
terminal twin of the usage chips in orca's status bar (tmp/orca/src/renderer/src/components/
status-bar/). It appears once an agent has reported its usage (`hidden` until then). Enter opens
Settings > Stats & Usage.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text

from pepo.tui import ext
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.usage import format as f

log = logging.getLogger("pepo.tui.p5_data")

NAMES = {"claude": "Claude", "codex": "Codex", "grok": "Grok"}


def open_sessions(app: Any, query: str = "") -> None:
    from pepo.tui.screens.sessions import SessionSearchScreen

    app.push_screen(SessionSearchScreen(app, query))


def open_section(app: Any, section: str) -> None:
    from pepo.tui.settings.screen import open_settings

    open_settings(app, section)


class AccountSwitcher:
    """Keeps the accounts for the palette (it is built without waiting) and switches on pick."""

    def __init__(self) -> None:
        self.state: dict[str, Any] | None = None
        self.loading = False

    def refresh(self, app: Any) -> None:
        if self.loading or not getattr(app, "connected", True):
            return
        self.loading = True
        app.run_worker(self._load(app), group="p5-accounts", exclusive=True)

    async def _load(self, app: Any) -> None:
        try:
            self.state = await app.client.call("accounts.list", {})
        except Exception as e:
            log.debug("accounts.list failed: %s", e)
        finally:
            self.loading = False

    def items(self, app: Any) -> list[Any]:
        from pepo.tui.widgets.palette import PaletteItem

        self.refresh(app)  # the next opening of the palette has what changed
        out = []
        for p in (self.state or {}).get("providers", []):
            choices = [(None, t("p5.system_default"))] + [
                (a["id"], a["label"]) for a in p["accounts"] if not a["needs_sign_in"]
            ]
            if len(choices) < 2:
                continue
            for account_id, label in choices:
                if account_id == p["active_account_id"]:
                    continue
                out.append(
                    PaletteItem(
                        f"accounts:{p['provider']}:{account_id or 'default'}",
                        t("accounts.palette.switch", provider=p["name"], account=label),
                        "action",
                        lambda a, pr=p["provider"], nm=p["name"], aid=account_id: self.switch(
                            a, pr, nm, aid
                        ),
                    )
                )
        return out

    def switch(self, app: Any, provider: str, name: str, account_id: str | None) -> None:
        app.run_worker(self._switch(app, provider, name, account_id), group="p5-switch")

    async def _switch(self, app: Any, provider: str, name: str, account_id: str | None) -> None:
        from pepo.tui.settings.sections.accounts import switch_lines

        try:
            res = await app.client.call(
                "accounts.select", {"provider": provider, "account_id": account_id}
            )
        except Exception as e:
            app.notify(str(getattr(e, "message", None) or e), severity="warning", timeout=10)
            return
        self.state = res["state"]
        app.notify("\n".join(switch_lines(res, name)), timeout=8)


SWITCHER = AccountSwitcher()


class SignIns:
    """Adding an account from the TUI: a terminal tab in the selected workspace runs the agent's
    own login in the account's folder; when that terminal ends, pepo finishes the sign-in (or
    removes the unfinished folder) and says which. With no workspace to host a terminal the
    command is shown for a shell instead (screens.p5_dialogs.SignInScreen)."""

    def __init__(self) -> None:
        self.pending: dict[str, tuple[str, str, str]] = {}  # terminal id -> provider, name, account

    def _listen(self, app: Any) -> None:
        if not getattr(app, "_p5_sign_in_listener", False):
            app._p5_sign_in_listener = True
            app.add_listener(["terminal.changed"], lambda topic, data: self.on_terminal(app, data))

    def _worktree(self, app: Any) -> Any | None:
        try:
            from pepo.tui.plugins.workspace import selected

            found = selected(app)
        except Exception:
            found = None
        return found or next(iter(app.state.worktrees.values()), None)

    def begin(self, app: Any, provider: str, name: str, account_id: str | None = None) -> None:
        """Start a sign-in from anywhere. It runs in the app's own worker: the page that asked
        for it closes while it is under way."""

        async def run() -> None:
            try:
                await self.start(app, provider, name, account_id)
            except Exception as e:
                app.notify(str(getattr(e, "message", None) or e), severity="warning", timeout=10)

        app.run_worker(run(), group="p5-signin")

    async def start(
        self, app: Any, provider: str, name: str, account_id: str | None = None
    ) -> None:
        from pepo.tui.screens.p5_dialogs import SignInScreen
        from pepo.tui.settings.screen import SettingsScreen

        params: dict[str, Any] = {"provider": provider}
        if account_id:
            params["account_id"] = account_id
        sign_in = await app.client.call("accounts.add", params)
        wt = self._worktree(app)
        terminal = None
        if wt is not None:
            try:
                terminal = await app.client.call(
                    "terminal.create",
                    {
                        "worktree_id": wt.id,
                        "argv": sign_in["argv"],
                        "env": sign_in["env"],
                        "title": t("accounts.signin.title", provider=name),
                    },
                )
            except Exception as e:
                log.info("terminal.create for a sign-in failed: %s", e)
        if terminal is None:
            app.push_screen(
                SignInScreen(app.client, provider, name, sign_in),
                lambda result: self._manual_done(app, result),
            )
            return
        self._listen(app)
        self.pending[terminal["id"]] = (provider, name, sign_in["account_id"])
        app.state.apply_event("terminal.changed", 0, {"terminal": terminal})
        if isinstance(app.screen, SettingsScreen):
            app.screen.dismiss(None)  # the sign-in happens in the terminal behind the page
        await app.open_terminal(terminal["id"])
        app.notify(t("accounts.signin.started", provider=name), timeout=10)

    def _manual_done(self, app: Any, result: dict[str, Any] | None) -> None:
        if result:
            self._announce(app, result["state"], result["account_id"])

    def _announce(self, app: Any, state: dict[str, Any], account_id: str) -> None:
        SWITCHER.state = state
        for p in state["providers"]:
            for a in p["accounts"]:
                if a["id"] == account_id:
                    app.notify(t("accounts.signin.added", account=a["label"]), timeout=8)

    def on_terminal(self, app: Any, data: dict[str, Any]) -> None:
        term = data.get("terminal") or {}
        if term.get("status") != "exited" or term.get("id") not in self.pending:
            return
        provider, name, account_id = self.pending.pop(term["id"])
        app.run_worker(self._finish(app, provider, name, account_id), group="p5-signin")

    async def _finish(self, app: Any, provider: str, name: str, account_id: str) -> None:
        ref = {"provider": provider, "account_id": account_id}
        try:
            state = await app.client.call("accounts.finish", ref)
        except Exception as e:
            log.info("sign-in did not finish: %s", e)
            try:
                await app.client.call("accounts.cancel", ref)
            except Exception as cancel_error:
                log.info("accounts.cancel failed: %s", cancel_error)
            app.notify(
                t("accounts.signin.not_finished", provider=name), severity="warning", timeout=10
            )
            return
        self._announce(app, state, account_id)


SIGN_INS = SignIns()


def palette_items(app: Any) -> list[Any]:
    from pepo.tui.widgets.palette import PaletteItem

    items = [
        PaletteItem("p5:sessions", t("sessions.palette"), "action", lambda a: open_sessions(a)),
        PaletteItem(
            "p5:sessions-search", t("sessions.palette.search"), "action", lambda a: open_sessions(a)
        ),  # fmt: skip
    ]
    return items + SWITCHER.items(app)


class PlanUsageSection:
    """ext.HomeSection: plan usage of the selected accounts."""

    key = "plan-usage"
    order = 30
    title_key = "usage.home.title"
    topics = ["usage.updated", "accounts.auto-switched"]

    def __init__(self) -> None:
        self.limits: list[dict[str, Any]] = []
        # the last automatic account switch (orca shows a toast; the Home panel keeps a line)
        self.switched: dict[str, Any] | None = None

    async def load(self, client: Any) -> None:
        try:
            self.limits = (await client.call("usage.limits", {}))["limits"]
        except Exception as e:  # a daemon without the usage service: an empty block
            log.debug("usage.limits failed: %s", e)
            self.limits = []

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        if topic == "accounts.auto-switched":
            self.switched = data
            return True
        if data.get("kind") == "limits" and isinstance(data.get("limits"), list):
            self.limits = data["limits"]
            return True
        return False

    def _active(self) -> list[dict[str, Any]]:
        return [p for p in self.limits if p.get("active", True) and p["windows"]]

    def count(self) -> int:
        return len(self._active())

    @property
    def hidden(self) -> bool:
        """Nothing to show until an agent has reported its plan usage: the Home panel then leaves
        the block out, as orca's status bar shows no chip without a reading."""
        return not self._active()

    def rows(self, now_ms: int, width: int) -> list[ext.HomeRow]:
        out = []
        for p in self._active():
            line = self._line(p, bars=True)
            if line.cell_len > max(width - 2, 20):  # a narrow panel: the numbers alone
                line = self._line(p, bars=False)
            out.append(ext.HomeRow(f"plan-usage:{p['provider']}", line, payload=p))
        last = self.switched
        if out and last and now_ms - int(last.get("at") or 0) < 6 * 3_600_000:
            if last.get("to_label"):
                words = t(
                    "accounts.auto.toast", previous=last["from_label"], account=last["to_label"]
                )
            else:
                reason = t(f"accounts.auto.reason.{last.get('reason') or 'no-other-account'}")
                words = t("accounts.auto.skipped", previous=last["from_label"], reason=reason)
            out.append(
                ext.HomeRow(
                    "plan-usage:switched",
                    Text(words, style=TOKENS["status-needs"], no_wrap=True),
                    disabled=True,
                )
            )
        return out

    @staticmethod
    def _line(p: dict[str, Any], bars: bool) -> Text:
        line = Text(no_wrap=True)
        line.append(f"{NAMES.get(p['provider'], p['provider'])} ", "bold")
        for w in p["windows"]:
            used = w["used_percent"]
            color = (
                TOKENS["status-failed"]
                if used >= 90
                else TOKENS["status-needs"]
                if used >= 70
                else TOKENS["status-working"]
            )
            line.append(f" {f.window_name(w['name'])} ", "dim")
            if bars:
                line.append(f.bar(used, 6) + " ", color)
            line.append(f"{used:.0f}%", color)
        who = p.get("account_label") or ""
        if bars and who and who != t("p5.system_default"):
            line.append(f"  {who}", "dim")
        return line

    async def on_select(self, ctx: ext.ViewContext, row: ext.HomeRow) -> None:
        open_section(ctx.host, "stats")

    async def on_key(self, ctx: ext.ViewContext, row: ext.HomeRow, key: str) -> bool:
        return False


def register() -> None:
    from pepo.tui.widgets.palette import register_source

    register_source("p5_data", palette_items)
    ext.register_home_section(PlanUsageSection)

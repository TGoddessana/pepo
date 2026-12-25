"""Settings > AI Provider Accounts (docs/11 section 4). orca: AccountsPane.tsx with its Claude
and Codex sections (account rows: select, rename, sign in again, remove; "System default"; "Add
account") and running-session-switch-setting.tsx ("When you switch accounts while Claude is
running in terminals": Restart idle sessions / Always restart / Never restart;
tmp/orca/src/renderer/src/components/settings/accounts/). What a switch did (restarted, still on
another account, "Restart") is orca's toast and dialog (lib/provider-accounts/
account-switch-copy.ts), shown here as lines under the provider.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.widget import MountError
from textual.widgets import Static

from pepo.tui.i18n import t
from pepo.tui.screens.p5_dialogs import AskScreen, TextScreen, error_words
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine, StackedChoiceRow
from pepo.tui.settings.rows import Group, SectionBody
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")

PROVIDERS = (("claude", "Claude"), ("codex", "Codex"), ("opencode", "OpenCode"), ("devin", "Devin"))
SWITCHED = ("claude", "codex")  # the providers automatic switching moves (as in orca)


def sign_in_lines(sign_ins: list[dict[str, Any]]) -> list[str]:
    """The sign-ins pepo only reads: who, and where it was read."""
    out = []
    for s in sign_ins:
        if s["signed_in"]:
            who = s.get("who") or t("accounts.local.signed_in")
        else:
            who = t("accounts.local.signed_out")
        line = f"{s['name']}  {who}"
        if s.get("detail") and s["signed_in"]:
            line += f"  ({s['detail']})"
        if s.get("error"):
            line += f"  {s['error']}"
        out.append(line)
    return out


def automatic_words(state: dict[str, Any]) -> str:
    last = state.get("last_automatic_switch")
    if not last:
        return ""
    if last.get("to_label"):
        return t("accounts.auto.last", previous=last["from_label"], account=last["to_label"])
    return t(
        "accounts.auto.skipped",
        previous=last["from_label"],
        reason=t(f"accounts.auto.reason.{last.get('reason') or 'no-other-account'}"),
    )


def held_lines(held: list[dict[str, Any]]) -> list[str]:
    out = []
    for s in held:
        reason = s.get("reason") or ("busy" if s["busy"] else "idle")
        out.append(f"  {t(f'accounts.reason.{reason}')}  {s['title']}")
    return out


def switch_lines(res: dict[str, Any], name: str) -> list[str]:
    """What a switch did, in orca's words (account-switch-copy.ts)."""
    account = res["account_label"]
    lines = [t("accounts.switched", provider=name, account=account)]
    n = len(res["restarted"])
    if n:
        key = "accounts.restarting.one" if n == 1 else "accounts.restarting.other"
        lines.append(t(key, provider=name, account=account, count=n))
    if res.get("moved_chats"):
        lines.append(t("accounts.chats_moved", count=res["moved_chats"], account=account))
    held = res["held"]
    if held:
        if len(held) == 1:
            lines.append(
                t("accounts.held.one", provider=name, previous=held[0]["account_label"] or "?")
            )
        else:
            lines.append(t("accounts.held.other", provider=name, count=len(held)))
        lines += held_lines(held)
    return lines


class AccountsSection(SectionBody):
    DEFAULT_CSS = """
    AccountsSection .ac-list { height: auto; }
    AccountsSection .ac-note { height: auto; margin-top: 1; color: $text-muted; }
    AccountsSection .ac-warn { height: auto; margin-top: 1; color: $status-needs; }
    """

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(ctx, t("accounts.title"), t("accounts.description"), **kw)
        self.state: dict[str, Any] | None = None
        self._off_events: Any = None
        self._draw_lock = asyncio.Lock()

    def compose_rows(self) -> ComposeResult:
        yield StackedChoiceRow(
            "account_switch_running_sessions",
            t("accounts.switch.title"),
            [
                (t("accounts.switch.ask"), "ask"),
                (t("accounts.switch.restart"), "restart"),
                (t("accounts.switch.keep"), "keep"),
            ],
            t("accounts.switch.description"),
            ctx=self.ctx,
        )
        # orca's "Switch accounts automatically" (AutomaticAccountSwitchingSetting.tsx)
        yield ActionRow(
            t("accounts.auto.title"),
            t("accounts.auto.description"),
            [("toggle", t("accounts.auto.turn_on"))],
            ctx=self.ctx,
            on_press=self.toggle_automatic,
            id="ac-auto",
        )
        yield Static("", id="ac-auto-note", classes="ac-note", markup=False)
        for provider, name in PROVIDERS:
            yield Group(name)
            yield Static("", id=f"ac-warn-{provider}", classes="ac-warn", markup=False)
            yield Vertical(id=f"ac-list-{provider}", classes="ac-list")
            yield ActionRow(
                t("accounts.add.title", provider=name),
                t("accounts.add.description", provider=name),
                [("add", t("accounts.add"))],
                ctx=self.ctx,
                on_press=lambda _n, p=provider, nm=name: self.add(p, nm),
                id=f"ac-add-{provider}",
            )
            yield ActionRow(
                t("accounts.held.title", provider=name),
                t("accounts.held.description"),
                [("restart", t("accounts.held.restart"))],
                ctx=self.ctx,
                on_press=lambda _n, p=provider, nm=name: self.restart(p, nm),
                id=f"ac-held-{provider}",
            )
            yield Static("", id=f"ac-note-{provider}", classes="ac-note", markup=False)
        yield Group(t("accounts.local.title"))
        yield InfoLine(t("accounts.local.description"), classes="s-desc")
        yield Static("", id="ac-local", classes="ac-note", markup=False)

    def on_mount(self) -> None:
        super().on_mount()
        for provider, _name in PROVIDERS:
            self.query_one(f"#ac-held-{provider}", ActionRow).display = False
        self._off_events = self.ctx.host.add_listener(
            ["accounts.changed", "accounts.auto-switched"], self._on_event
        )
        self.run_worker(self.reload, group="ac-load", exclusive=True)

    def on_unmount(self) -> None:
        super().on_unmount()
        if self._off_events:
            self._off_events()
            self._off_events = None

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if self.is_attached:
            self.run_worker(self.reload, group="ac-load", exclusive=True)

    async def toggle_automatic(self, _name: str) -> None:
        on = bool((self.state or {}).get("automatic_switching"))
        state = await self.ctx.call("accounts.set-automatic", {"enabled": not on})
        self.redraw(state)

    async def reload(self) -> None:
        try:
            state = await self.ctx.call("accounts.list")
        except Exception as e:
            log.info("accounts.list failed: %s", e)
            return
        if self.is_attached:
            await self.draw(state)

    async def draw(self, state: dict[str, Any]) -> None:
        # one at a time: a change and the event it causes both end in a redraw
        async with self._draw_lock:
            try:
                await self._draw(state)
            except (NoMatches, MountError) as e:  # an error in a worker would end the app
                log.info("the accounts page closed while it was drawn: %s", e)

    async def _draw(self, state: dict[str, Any]) -> None:
        self.state = state
        if self.is_attached and self.query("#ac-auto"):
            on = bool(state.get("automatic_switching"))
            auto = self.query_one("#ac-auto", ActionRow)
            auto.state(
                Text(
                    t("accounts.auto.on" if on else "accounts.auto.off") + "  ",
                    style=TOKENS["status-working"] if on else "dim",
                )
            )
            auto.button("toggle").set_label(
                t("accounts.auto.turn_off" if on else "accounts.auto.turn_on")
            )
            self.query_one("#ac-auto-note", Static).update(Text(automatic_words(state)))
            lines = sign_in_lines(state.get("local_sign_ins") or [])
            self.query_one("#ac-local", Static).update(Text("\n".join(lines)))
        for p in state["providers"]:
            provider, name = p["provider"], p["name"]
            if (
                not self.is_attached
                or not self.query(f"#ac-list-{provider}")
                or not self.query(f"#ac-warn-{provider}")
            ):
                continue  # the page is still being built: the next reload draws it
            warn = self.query_one(f"#ac-warn-{provider}", Static)
            words = [t("accounts.env_override", var=v, provider=name) for v in p["env_overrides"]]
            words += [
                t("accounts.env_stripped", var=v, provider=name)
                for v in p.get("stripped_env") or []
            ]
            warn.update("\n".join(words))
            warn.display = bool(words)
            paused = set(p.get("paused") or [])
            cooling = p.get("cooling_down") or {}
            active = p["active_account_id"]
            sd = p["system_default"]
            who = sd.get("email") or t("accounts.not_signed_in")
            if sd.get("plan"):
                who += f" ({sd['plan']})"
            rows = [
                self._row(provider, name, None, t("p5.system_default"),
                          t("accounts.default.description", who=who), active is None, False)
            ]  # fmt: skip
            for a in p["accounts"]:
                parts = (a.get("email") if a.get("display_name") else "",
                         a.get("organization") or "", a.get("plan") or "")  # fmt: skip
                marks = [x for x in parts if x]
                if a["id"] in paused:
                    marks.append(t("accounts.paused"))
                if a["id"] in cooling:
                    marks.append(t("accounts.cooling"))
                rows.append(
                    self._row(provider, name, a["id"], a["label"], "  ".join(marks),
                              a["id"] == active, a["needs_sign_in"], paused=a["id"] in paused)
                )  # fmt: skip
            box = self.query_one(f"#ac-list-{provider}", Vertical)
            await box.remove_children()
            await box.mount(*[row for row, _active, _needs in rows])
            for row, is_active, needs in rows:
                if needs:
                    row.state(
                        Text(t("accounts.needs_sign_in") + "  ", style=TOKENS["status-needs"])
                    )
                elif is_active:
                    row.state(Text(t("accounts.active") + "  ", style=TOKENS["status-working"]))

    def _row(
        self, provider: str, name: str, account_id: str | None, title: str, detail: str,
        active: bool, needs_sign_in: bool, paused: bool = False,
    ) -> tuple[ActionRow, bool, bool]:  # fmt: skip
        buttons: list[tuple[str, str]] = []
        if needs_sign_in:
            buttons.append(("signin", t("accounts.sign_in_again")))
        elif not active:
            buttons.append(("use", t("accounts.use")))
        if account_id is not None:
            buttons += [("rename", t("accounts.rename")), ("remove", t("p5.remove"))]
            if provider in SWITCHED:
                # automatic switching: leave this account out, or try it first
                buttons.append(("pause", t("accounts.unpause" if paused else "accounts.pause")))
                buttons.append(("first", t("accounts.first")))
        row = ActionRow(
            title,
            detail,
            buttons,
            ctx=self.ctx,
            on_press=lambda action, p=provider, nm=name, a=account_id, tt=title: self.spawn(
                self.act(action, p, nm, a, tt), lambda words, p=p: self.note(p, words)
            ),
            id=f"ac-{provider}-{(account_id or 'default')[:8]}",
        )
        return row, active, needs_sign_in

    async def spawn(self, work: Any, on_error: Any) -> None:
        """Run a listed row's action in the section's own worker and return at once. The list is
        drawn again while such an action is still under way (the daemon's event comes before its
        answer), and a row that is removed takes its own worker with it."""

        async def run() -> None:
            try:
                await work
            except Exception as e:
                if self.is_attached:
                    on_error(error_words(e))

        self.run_worker(run(), group="row-action")

    def redraw(self, state: dict[str, Any]) -> None:
        """Redraw from a row's own press handler: the rows are replaced, so the drawing runs in
        the section's worker, not in the worker of a row that is about to go."""
        self.run_worker(self.draw(state), group="ac-draw")

    def note(self, provider: str, lines: list[str] | str) -> None:
        text = lines if isinstance(lines, str) else "\n".join(lines)
        # nothing to write on when the page closed while the daemon was answering
        for line in self.query(f"#ac-note-{provider}").results(Static):
            line.update(Text(text))

    def show_held(self, provider: str, res: dict[str, Any]) -> None:
        for row in self.query(f"#ac-held-{provider}"):
            row.display = any(s["can_restart"] for s in res["held"])

    async def act(
        self, action: str, provider: str, name: str, account_id: str | None, title: str
    ) -> None:
        if action == "use":
            res = await self.ctx.call(
                "accounts.select", {"provider": provider, "account_id": account_id}
            )
            self.redraw(res["state"])
            self.note(provider, switch_lines(res, name))
            self.show_held(provider, res)
        elif action == "rename":
            self.app.push_screen(
                TextScreen(t("accounts.rename.title", account=title), t("accounts.rename.hint")),
                lambda value, p=provider, a=account_id: self._renamed(p, a, value),
            )
        elif action == "remove":
            self.app.push_screen(
                AskScreen(
                    t("accounts.remove.title", account=title),
                    t("accounts.remove.body"),
                    t("p5.remove"),
                ),
                lambda yes, p=provider, a=account_id: self._removed(p, a, yes),
            )
        elif action == "signin":
            await self.sign_in(provider, name, account_id)
        elif action in ("pause", "first") and account_id:
            entry = next(p for p in (self.state or {})["providers"] if p["provider"] == provider)
            if action == "pause":
                paused = set(entry.get("paused") or [])
                paused.symmetric_difference_update({account_id})
                params: dict[str, Any] = {"provider": provider, "paused": sorted(paused)}
            else:
                rest = [a["id"] for a in entry["accounts"] if a["id"] != account_id]
                params = {"provider": provider, "order": [account_id, *rest]}
            self.redraw(await self.ctx.call("accounts.set-automatic", params))

    def _renamed(self, provider: str, account_id: str | None, value: str | None) -> None:
        if value is not None and account_id:
            self.run_worker(
                self._call_and_draw(
                    provider,
                    "accounts.rename",
                    {"provider": provider, "account_id": account_id, "name": value},
                ),
                group="ac-change",
            )

    def _removed(self, provider: str, account_id: str | None, yes: bool | None) -> None:
        if yes and account_id:
            self.run_worker(
                self._call_and_draw(
                    provider, "accounts.remove", {"provider": provider, "account_id": account_id}
                ),
                group="ac-change",
            )

    async def _call_and_draw(self, provider: str, method: str, params: dict[str, Any]) -> None:
        try:
            await self.draw(await self.ctx.call(method, params))
            self.note(provider, "")
        except Exception as e:
            self.note(provider, error_words(e))

    async def add(self, provider: str, name: str) -> None:
        await self.sign_in(provider, name, None)

    async def sign_in(self, provider: str, name: str, account_id: str | None) -> None:
        """The sign-in runs in a terminal tab (this page closes); the list is drawn again from
        the daemon's accounts.changed when the account is in."""
        from pepo.tui.plugins.p5_data import SIGN_INS

        SIGN_INS.begin(self.app, provider, name, account_id)

    async def restart(self, provider: str, name: str) -> None:
        res = await self.ctx.call("accounts.restart-sessions", {"provider": provider})
        self.note(provider, switch_lines(res, name)[1:] or "")
        self.show_held(provider, res)


def make(ctx: SettingsContext) -> AccountsSection:
    return AccountsSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "accounts",
            "ai",
            t("accounts.title"),
            t("accounts.description"),
            order=30,
            factory=make,
            search=(
                SearchEntry(
                    t("accounts.title"),
                    t("accounts.description"),
                    ("claude", "codex", "account", "sign in", "login", "switch", "subscription"),
                ),
                SearchEntry(
                    t("accounts.switch.title"),
                    t("accounts.switch.description"),
                    ("claude", "account", "switch", "restart", "running", "session"),
                ),
            ),
        )
    )

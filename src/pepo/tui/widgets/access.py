"""The access view (center tab kind "access", target = access request id): someone outside asked a
bot and is not in its members. Shows who, where and what they asked; a = give them access (they are
added to the bot's people and the bot gets their message), d = reject.

Nobody is added without reading what it means (docs/07 scene 20; orca's confirm,
tmp/orca/src/renderer/src/components/bots/bot-access-confirm.tsx): they act as you on this computer.
When the bot runs with Full access the warning is red and names the two ways out, right here: keep
the bot to yourself (k), or switch it to asking (s, bot.update permission_mode "default"). This view
is the only place in the TUI that adds a person to a bot; a new one uses AccessWarning too.

Opened from a Needs you row of kind "access" (docs/04 section 7: "Maya asked for access"
[Review]). Data: bot.access.list (every status, so a decided request still shows its outcome) and
bot.access.changed.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

from pepo.contracts.connectors import KIND_LABEL, AccessRequest
from pepo.contracts.models import Bot
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.state import relative_time
from pepo.tui.theme import TOKENS
from pepo.tui.worker_rows import plain_line

from .key_act import KeyAct

log = logging.getLogger("pepo.tui.access")

DIM = TOKENS["section-label"]
STATUS_COLOR = {
    "pending": TOKENS["status-needs"],
    "approved": TOKENS["status-done"],
    "denied": TOKENS["status-idle"],
}


def who_line(req: AccessRequest) -> Text:
    p = req.person
    out = Text()
    out.append(plain_line(p.name) or p.id, "bold")
    out.append(f"  {p.kind}:{p.id}", DIM)
    return out


def where_text(req: AccessRequest) -> str:
    kind = KIND_LABEL.get(req.place.kind, req.place.kind)
    label = req.place.label or req.place.channel
    if req.place.is_dm:
        return t("people.access.where_dm", kind=kind)
    return t("people.access.where", place=label, kind=kind)


def asks_first(bot: Bot | None) -> bool | None:
    """True: the bot's work waits for your approval. False: it never asks (Full access). None: it
    may act without asking (unknown, or a mode that runs what is allowed and asks nothing).
    tmp/orca/src/shared/bots/bot-access-reach.ts botAccessConfirm"""
    if bot is None or bot.permission_mode == "dontAsk":
        return None
    return bot.permission_mode != "bypassPermissions"


def people_of(bot: Bot) -> str:
    return ", ".join(plain_line(m.name) or m.id for m in bot.members)


class AccessWarning(Vertical):
    """What a person you add can do through the bot, and with Full access the two ways out."""

    DEFAULT_CSS = """
    AccessWarning { height: auto; margin-top: 1; }
    AccessWarning Static { height: auto; }
    AccessWarning #aw-head { text-style: bold; }
    AccessWarning .-none { display: none; }
    AccessWarning #aw-advice { margin-top: 1; }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="aw-head", markup=False)
        yield Static(id="aw-rows", markup=False)
        yield Static(id="aw-advice", markup=False)

    def show(self, bot: Bot | None, name: str, connector: str, *, switched: bool) -> None:
        first = asks_first(bot)
        color = TOKENS["status-needs" if first else "status-failed"]
        head = Text("! ", color)
        head.append(t("bot_access.warning", computer=t("bot_access.computer")), color)
        self.query_one("#aw-head", Static).update(head)
        key = {True: "approvals", False: "no_approvals", None: "may_skip_approvals"}[first]
        rows = [
            (t("bot_access.row.computer"), ""),
            (t(f"bot_access.row.{key}"), "" if first else TOKENS["status-failed"]),
            (t(f"bot_access.row.{connector}", name=name), ""),
        ]
        out = Text()
        for words, style in rows:
            out.append(f"  {glyphs.g(glyphs.SEP)} ", DIM)
            out.append(f"{words}\n", style)
        out.append(f"  {t('bot_access.trust')}", DIM)
        self.query_one("#aw-rows", Static).update(out)
        advice = self.query_one("#aw-advice", Static)
        advice.set_class(first is True and not switched, "-none")
        text = Text()
        if switched and first:
            text.append(f"{glyphs.g(glyphs.CHECK)} ", TOKENS["status-done"])
            text.append(t("bot_access.ask.done"))
        elif first is not True:
            text.append(t("bot_access.advice").upper(), f"bold {DIM}")
            if first is False:
                text.append(f"\n{t('bot_access.full_access', name=name)}")
            text.append(f"\n k  {t('bot_access.only_me', name=name)}")
            people = people_of(bot) if bot is not None else ""
            why = (
                t("bot_access.only_me.remove", people=glyphs.clip(people, 60))
                if people
                else t("bot_access.only_me.reject")
            )
            text.append(f"  {why}", DIM)
            text.append(f"\n s  {t('bot_access.ask')}")
            text.append(f"\n    {t('bot_access.ask.detail', name=name)}", DIM)
        advice.update(text)


class AccessView(Vertical, can_focus=True):
    DEFAULT_CSS = """
    AccessView { background: $pane-main; padding: 1 2 0 2; height: 1fr; }
    AccessView > #acc-body { height: 1fr; scrollbar-size-vertical: 1; }
    AccessView .acc-title { text-style: bold; height: auto; }
    AccessView .acc-label { color: $section-label; text-style: bold; height: 1; margin-top: 1; }
    AccessView .acc-line { height: auto; }
    AccessView .acc-text { height: auto; background: $pane-panel; padding: 0 1; }
    AccessView #acc-foot { height: auto; padding: 1 0; }
    AccessView #acc-status { height: auto; }
    AccessView .acc-keys { height: 1; }
    AccessView .acc-keys.-none, AccessView .-gone { display: none; }
    """
    BINDINGS = [
        Binding("a", "approve", show=False),
        Binding("d", "deny", show=False),
        Binding("s", "switch", show=False),
        Binding("k", "only_me", show=False),
        Binding("r", "reload", show=False),
        Binding("enter", "confirm", show=False),
        Binding("escape", "cancel", show=False),
        Binding("down", "scroll(1)", show=False),
        Binding("up", "scroll(-1)", show=False),
    ]

    def __init__(self, ctx: ext.ViewContext, **kw: Any) -> None:
        super().__init__(id="access-view", **kw)
        self.ctx = ctx
        self.request_id = ctx.target
        self.req: AccessRequest | None = None
        self.bot: Bot | None = None
        self.error: str = ""
        self.busy = False
        self.switched = False  # switched to asking here
        self.confirming = False  # k was pressed, and people would lose access
        self.kept = False  # only you can ask now, done here
        self._off: Any = None

    @property
    def bot_name(self) -> str:
        return self.bot.name if self.bot is not None else (self.req.bot_id if self.req else "")

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="acc-body", can_focus=False):
            yield Static(t("people.access.loading"), classes="acc-title", id="acc-title")
            yield Static("", classes="acc-line", id="acc-who")
            yield Static("", classes="acc-line", id="acc-where")
            yield Static(t("people.access.asked").upper(), classes="acc-label", id="acc-asked")
            yield Static("", classes="acc-text", id="acc-text")
            yield AccessWarning(id="acc-warning", classes="-gone")
        with Vertical(id="acc-foot"):
            yield Static("", id="acc-status", markup=False)
            with Horizontal(id="acc-keys", classes="acc-keys"):
                yield KeyAct("a", t("bot_access.key.approve"), "approve", id="acc-approve")
                yield KeyAct("d", t("bot_access.key.deny"), "deny", id="acc-deny")
                yield KeyAct("k", t("bot_access.key.only_me"), "only_me", id="acc-only-me")
                yield KeyAct("Esc", t("bot_access.key.cancel"), "cancel", id="acc-cancel")
            with Horizontal(id="acc-keys2", classes="acc-keys"):
                yield KeyAct("s", t("bot_access.key.switch"), "switch", id="acc-switch")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(
            ["bot.access.changed", "bot.changed", ext.RECONNECTED, ext.CONNECTED], self._on_event
        )
        if self.ctx.connected:
            self.call_after_refresh(self._first_load)

    def on_unmount(self) -> None:
        if self._off:
            self._off()
            self._off = None

    async def _first_load(self) -> None:
        try:
            await self.load()
        except Exception:
            log.exception("access view failed to load")

    async def load(self) -> None:
        res = await self.ctx.client.call("bot.access.list", {"status": None})
        found = next((r for r in res.get("requests", []) if r["id"] == self.request_id), None)
        self.req = AccessRequest.model_validate(found) if found else None
        if self.req is not None:
            try:
                res = await self.ctx.client.call("bot.get", {"bot": self.req.bot_id})
                self.bot = Bot.model_validate(res["bot"])
            except Exception as e:  # what it may do is unknown then, and the warning says so
                log.info("bot.get failed: %s", e)
                self.bot = None
        self.render_request()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic in (ext.RECONNECTED, ext.CONNECTED):
            await self._first_load()
            return
        if topic == "bot.changed":
            raw = data.get("bot") or {}
            if self.req is not None and raw.get("id") == self.req.bot_id:
                self.bot = None if data.get("removed") else Bot.model_validate(raw)
                self.render_request()
            return
        req = data.get("request") or {}
        if req.get("id") == self.request_id:
            self.req = AccessRequest.model_validate(req)
            self.render_request()

    # ------------------------------------------------------------------ view

    @property
    def open(self) -> bool:
        return self.req is not None and self.req.status == "pending"

    def _can(self) -> dict[str, bool]:
        """Which actions apply now. The two ways out stay after access was given: the person is in
        then, and the bot still never asks."""
        wide = self.req is not None and self.bot is not None and asks_first(self.bot) is not True
        others = bool(self.bot and self.bot.members)
        return {
            "approve": self.open and not self.confirming,
            "deny": self.open and not self.confirming,
            "only_me": wide and (self.open or others),
            "confirm": self.confirming,
            "cancel": self.confirming,
            "switch": wide and not self.confirming,
        }

    def render_request(self) -> None:
        if not self.is_attached:
            return
        title = self.query_one("#acc-title", Static)
        req = self.req
        warning = self.query_one(AccessWarning)
        asked = self.query_one("#acc-asked", Static)
        warning.set_class(req is None or req.status == "denied", "-gone")
        asked.set_class(req is None, "-gone")
        self.query_one("#acc-text", Static).set_class(req is None, "-gone")
        can = self._can()
        for name in ("approve", "deny", "only_me", "cancel", "switch"):
            self.query_one(f"#acc-{name.replace('_', '-')}").set_class(can[name], "-shown")
        self.query_one("#acc-only-me", KeyAct).set_label(
            *(
                ("Enter", t("bot_access.key.confirm"))
                if self.confirming
                else ("k", t("bot_access.key.only_me"))
            )
        )
        self.query_one("#acc-keys").set_class(
            not (can["approve"] or can["deny"] or can["only_me"]), "-none"
        )
        self.query_one("#acc-keys2").set_class(not can["switch"], "-none")
        if req is None:
            title.update(t("people.access.gone"))
            for wid in ("#acc-who", "#acc-where", "#acc-status"):
                self.query_one(wid, Static).update("")
            return
        name = plain_line(req.person.name) or req.person.id
        title.update(Text(t("people.access.title", person=name, bot=self.bot_name)))
        self.query_one("#acc-who", Static).update(who_line(req))
        where = Text(where_text(req))
        when = relative_time(req.updated_at, self.ctx.now())
        where.append(f"  {when}", DIM)
        if req.count > 1:
            where.append("  " + t("people.access.count", n=req.count), DIM)
        self.query_one("#acc-where", Static).update(where)
        self.query_one("#acc-text", Static).update(Text(req.text))
        warning.show(self.bot, self.bot_name, req.place.kind, switched=self.switched)
        self.query_one("#acc-status", Static).update(self._status(req))

    def _status(self, req: AccessRequest) -> Text:
        out = Text()
        if self.confirming and self.bot is not None:
            people = glyphs.clip(people_of(self.bot), 80)
            words = t("bot_access.only_me.confirm", name=self.bot_name, people=people)
            out.append(words, TOKENS["status-needs"])
        elif self.kept and self.bot is not None and not self.bot.members:
            out.append(f"{glyphs.g(glyphs.CHECK)} ", TOKENS["status-done"])
            out.append(t("bot_access.only_me.done", name=self.bot_name))
        else:
            out.append(t(f"people.access.status.{req.status}"), STATUS_COLOR[req.status])
        if self.error:
            out.append(f"\n{self.error}", TOKENS["status-failed"])
        return out

    # ------------------------------------------------------------------ actions

    def on_key_act_pressed(self, event: KeyAct.Pressed) -> None:
        event.stop()
        self.focus()
        action = event.action
        if action == "only_me" and self.confirming:
            action = "confirm"
        self.run_worker(self._run(action), group="access")

    async def _run(self, action: str) -> None:
        """One thing at a time: a second press while one is on its way does nothing."""
        if self.busy or not self._can().get(action):
            return
        self.busy = True
        self.error = ""
        try:
            await getattr(self, f"_do_{action}")()
        except Exception as e:
            log.info("access %s failed: %s", action, e)
            self.error = getattr(e, "message", None) or str(e) or type(e).__name__
        finally:
            self.busy = False
        self.render_request()

    async def _decide(self, what: str) -> None:
        res = await self.ctx.client.call(f"bot.access.{what}", {"request_id": self.request_id})
        self.req = AccessRequest.model_validate(res)

    async def _do_approve(self) -> None:
        self.kept = False
        await self._decide("approve")

    async def _do_deny(self) -> None:
        await self._decide("deny")

    async def _do_switch(self) -> None:
        assert self.bot is not None
        res = await self.ctx.client.call(
            "bot.update", {"bot": self.bot.id, "permission_mode": "default"}
        )
        self.bot = Bot.model_validate(res)  # what the daemon stored, not what was asked
        self.switched = asks_first(self.bot) is True

    async def _do_only_me(self) -> None:
        assert self.bot is not None
        if self.bot.members:
            self.confirming = True  # people would lose access: Enter says yes, not k again
            return
        self.kept = True
        await self._decide("deny")

    async def _do_confirm(self) -> None:
        assert self.bot is not None
        self.confirming = False
        res = await self.ctx.client.call("bot.update", {"bot": self.bot.id, "members": []})
        self.bot = Bot.model_validate(res)
        self.kept = True
        if self.open:
            await self._decide("deny")

    async def action_approve(self) -> None:
        await self._run("approve")

    async def action_deny(self) -> None:
        await self._run("deny")

    async def action_switch(self) -> None:
        await self._run("switch")

    async def action_only_me(self) -> None:
        await self._run("only_me")

    async def _do_cancel(self) -> None:
        self.confirming = False

    async def action_confirm(self) -> None:
        await self._run("confirm")

    async def action_cancel(self) -> None:
        await self._run("cancel")

    def action_scroll(self, step: int) -> None:
        self.query_one("#acc-body", VerticalScroll).scroll_relative(y=step, animate=False)

    async def action_reload(self) -> None:
        await self._first_load()

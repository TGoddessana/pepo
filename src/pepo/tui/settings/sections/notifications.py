"""Settings > Notifications (docs/08 section 4, Interface). Words are orca's
(tmp/orca/src/renderer/src/components/settings/notifications/NotificationsPane.tsx:122-275,
notifications-search.ts, settings-navigation-interface-sections.ts:91-98).

The page writes settings.notifications; the daemon reads it for every event (pepo.notify.policy):
agent done -> "Agent task complete", needs you / permission / question -> "Agent needs input", a
bell from a background terminal -> "Terminal bell". PEPO_NO_NOTIFY wins over all of it.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from pepo.contracts.rpc import Settings
from pepo.notify import notifications_enabled, system_sounds
from pepo.tui.i18n import t
from pepo.tui.onboarding.checklist import mark_notifications_done
from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.settings import (
    SearchEntry,
    SectionSpec,
    SettingsContext,
    error_text,
    register_section,
)
from pepo.tui.settings.rows import SectionBody, SettingRow, ToggleRow
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")

FLAGS = (
    ("enabled", "enabled"),
    ("agent_task_complete", "complete"),
    ("agent_needs_input", "input"),
    ("terminal_bell", "bell"),
    ("suppress_when_focused", "suppress"),
)


async def send_notifications(ctx: SettingsContext, **changes: Any) -> None:
    """settings.notifications is replaced whole, so send what is there with the change on top."""
    current = ctx.settings.notifications.model_dump()
    await ctx.update({"notifications": {**current, **changes}})


class FlagRow(ToggleRow):
    """One switch inside settings.notifications."""

    def __init__(self, sub: str, word: str, *, ctx: SettingsContext, **kw: Any) -> None:
        self.sub = sub
        super().__init__(
            "notifications",
            t(f"notifications.{word}.title"),
            t(f"notifications.{word}.description"),
            ctx=ctx,
            **kw,
        )

    def control(self):
        return Choice(self.options, id=f"c-notifications-{self.sub}")

    def value_of(self, settings: Settings) -> str:
        return "on" if getattr(settings.notifications, self.sub) else "off"

    def show(self, settings: Settings) -> None:
        super().show(settings)
        env = self.query_one(".r-env", Static)
        shown = self.sub == "enabled" and not notifications_enabled()
        env.update(t("notifications.env_off") if shown else "")
        env.set_class(shown, "-shown")
        if self.sub != "enabled":
            self.query_one(Choice).disabled = not settings.notifications.enabled

    async def send(self, value: Any) -> None:
        try:
            await send_notifications(self.ctx, **{self.sub: value})
        except Exception as e:
            log.info("settings.update notifications.%s failed: %s", self.sub, e)
            self.say(e)
            self.ctx.take(self.ctx.settings)
            return
        self.say(None)
        if self.sub == "enabled" and value is True:
            await mark_notifications_done(self.ctx)  # setup checklist step 1


class SoundRow(SettingRow):
    """Notification sound: None / System / the macOS sound names (a list; Enter picks)."""

    DEFAULT_CSS = """
    SoundRow OptionList { height: 6; max-width: 40; border: none; background: $pane-panel;
        padding: 0; margin-top: 1; scrollbar-size-vertical: 1; }
    SoundRow OptionList:focus { border: none; }
    SoundRow OptionList > .option-list--option-highlighted { background: $pane-row-focus; }
    """

    def __init__(self, *, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(
            "notifications",
            t("notifications.sound.title"),
            t("notifications.sound.description"),
            ctx=ctx,
            **kw,
        )
        self.sounds = system_sounds()

    def compose(self) -> ComposeResult:
        yield from super().compose()
        yield OptionList(id="n-sounds")

    def on_mount(self) -> None:
        lst = self.query_one("#n-sounds", OptionList)
        lst.add_option(Option(t("notifications.sound.none"), id="none"))
        lst.add_option(Option(t("notifications.sound.system"), id="system"))
        for name in self.sounds:
            lst.add_option(Option(name, id=f"name:{name}"))

    def value_of(self, settings: Settings) -> str:
        sound = settings.notifications.sound
        return "none" if sound is None else "system" if sound == "system" else f"name:{sound}"

    def show(self, settings: Settings) -> None:
        # not super().show(): the env note belongs to the master switch
        lst = self.query_one("#n-sounds", OptionList)
        want = self.value_of(settings)
        try:
            idx = lst.get_option_index(want)
        except Exception:
            lst.add_option(Option(settings.notifications.sound or "", id=want))  # a name not here
            idx = lst.get_option_index(want)
        if lst.highlighted != idx:
            lst.highlighted = idx
        lst.disabled = not settings.notifications.enabled

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()  # the page's own list is not a menu entry

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        pick = event.option.id or "system"
        sound = None if pick == "none" else "system" if pick == "system" else pick[5:]
        try:
            await send_notifications(self.ctx, sound=sound)
        except Exception as e:
            self.say(e)
            self.ctx.take(self.ctx.settings)
            return
        self.say(None)


class NotificationsSection(SectionBody):
    DEFAULT_CSS = """
    NotificationsSection .n-test { height: auto; margin-top: 2; }
    NotificationsSection #n-test-note { color: $text-muted; height: auto; }
    """

    def compose_rows(self) -> ComposeResult:
        for sub, word in FLAGS[:4]:
            yield FlagRow(sub, word, ctx=self.ctx)
        yield SoundRow(ctx=self.ctx)
        yield FlagRow("suppress_when_focused", "suppress", ctx=self.ctx)
        with Vertical(classes="n-test"):
            yield FormButton(t("notifications.test.button"), classes="-first", id="n-test")
            yield Static("", id="n-test-note", markup=False)

    def show(self, settings: Settings) -> None:
        self.query_one("#n-test", FormButton).disabled = not settings.notifications.enabled

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        note = self.query_one("#n-test-note", Static)
        try:
            await self.ctx.call("notify.test")
        except Exception as e:
            note.update(
                Text(t("notifications.test.failed", detail=error_text(e)), TOKENS["status-failed"])
            )
            return
        note.update(t("notifications.test.sent"))
        await mark_notifications_done(self.ctx)  # setup checklist step 1


def make(ctx: SettingsContext) -> NotificationsSection:
    return NotificationsSection(ctx, t("notifications.title"), t("notifications.description"))


def register() -> None:
    register_section(
        SectionSpec(
            "notifications",
            "interface",
            t("notifications.title"),
            t("notifications.description"),
            order=30,
            factory=make,
            search=(
                SearchEntry(
                    t("notifications.enabled.title"),
                    "Master switch for pepo desktop notifications.",
                    ("notifications", "desktop", "system", "native"),
                ),
                SearchEntry(
                    t("notifications.complete.title"),
                    "Notify when a coding agent transitions from working to idle.",
                    ("notifications", "agent", "complete", "idle", "task"),
                ),
                SearchEntry(
                    t("notifications.input.title"),
                    "Notify when a coding agent needs permission or asks a question.",
                    ("notifications", "agent", "needs", "permission", "question", "input"),
                ),
                SearchEntry(
                    t("notifications.bell.title"),
                    "Notify when a background terminal emits a bell character.",
                    ("notifications", "terminal", "bell", "attention"),
                ),
                SearchEntry(
                    t("notifications.suppress.title"),
                    "Avoid notifying when pepo is focused on the active worktree.",
                    ("notifications", "focused", "suppress"),
                ),
                SearchEntry(
                    t("notifications.sound.title"),
                    "Choose the system or macOS sound pepo plays for desktop notifications.",
                    ("notifications", "sound", "audio"),
                ),
                SearchEntry(t("notifications.test.button"), "", ("notifications", "test")),
            ),
        )
    )

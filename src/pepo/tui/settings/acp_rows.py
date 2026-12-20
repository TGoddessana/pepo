"""Settings > Agents rows of an agent that chats through ACP (contracts v2.14, docs/10-p5.html
section 2): one process for its chats, and the models it offers.

orca has the model list in each chat's model picker (the catalog comes from a throwaway session,
tmp/orca/src/main/agents/acp/catalog/); pepo names a model by id (`--model`, a bot's Model line),
so the list is shown here and a picked id is copied. orca's `sharedServer` is a launch flag no
shipped agent sets; pepo makes it a setting per agent, off by default.
"""

from __future__ import annotations

from typing import Any

from pepo.contracts.rpc import Settings
from pepo.tui.i18n import t
from pepo.tui.screens.forms import Choice
from pepo.tui.settings import SettingsContext
from pepo.tui.settings.rows import ChoiceRow


class SharedServerRow(ChoiceRow):
    """acp_shared_servers is a list, so the whole list is sent."""

    def __init__(self, agent: str, name: str, *, ctx: SettingsContext) -> None:
        self.agent = agent
        super().__init__(
            "acp_shared_servers",
            t("agents.acp.shared.title", agent=name),
            [(t("agents.acp.shared.on"), "on"), (t("agents.acp.shared.off"), "off")],
            t("agents.acp.shared.description", agent=name),
            ctx=ctx,
        )

    def control(self) -> Any:
        return Choice(self.options, id=f"c-shared-{self.agent}")

    def value_of(self, settings: Settings) -> str:
        return "on" if self.agent in settings.acp_shared_servers else "off"

    def wire(self, value: str) -> Any:
        return value

    async def send(self, value: Any) -> None:
        rest = [a for a in self.ctx.settings.acp_shared_servers if a != self.agent]
        await super().send([*rest, self.agent] if value == "on" else rest)


def model_rows(listing: dict[str, Any]) -> list[tuple[str, str]]:
    """(model id, "* id  name") for the list: the star marks the one the agent uses now."""
    rows = []
    for m in listing.get("models") or []:
        mark = "*" if m.get("current") else " "
        name = m.get("name") if m.get("name") and m.get("name") != m.get("id") else ""
        rows.append((m["id"], f"{mark} {m['id']}" + (f"  {name}" if name else "")))
    return rows


async def show_models(section: Any, agent: str, name: str) -> None:
    """agent.models, then a list; Enter copies the id (to use with --model or a bot's Model)."""
    from pepo.tui.screens.source import _Dialog

    section.notify(t("agents.acp.models.asking", agent=name))
    try:
        listing = await section.ctx.call("agent.models", {"agent": agent})
    except Exception as e:
        section.notify(
            t("agents.acp.models.failed", agent=name, detail=getattr(e, "message", None) or str(e))
        )
        return
    rows = model_rows(listing)
    if not rows:
        detail = listing.get("detail") or t("agents.acp.models.none_detail")
        section.notify(t("agents.acp.models.failed", agent=name, detail=detail))
        return

    def picked(model: str | None) -> None:
        if model:
            section.app.copy_to_clipboard(model)
            section.notify(t("agents.acp.models.copied", model=model))

    section.app.push_screen(_Dialog(t("agents.acp.models.title", agent=name), rows), picked)

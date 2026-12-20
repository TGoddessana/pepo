"""The "This chat" column of a bot chat (v2.6 Chat board): where the conversation comes from,
who asked, where the answer goes, the items made in it. Plain words for what the agent is told
in "[pepo: ...]" lines (those never reach the screen)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rich.text import Text
from textual.widgets import Static

from pepo.tui import glyphs
from pepo.tui.i18n import t

from .chat_model import kind_label

CONNECTOR_KINDS = ("github", "slack", "telegram", "linear")


@dataclass
class SideInfo:
    from_text: str
    asked_by: str | None
    answers_to: str
    url: str | None = None
    open_label: str | None = None  # "[o] open on GitHub"
    items: list[tuple[str, str]] = field(default_factory=list)  # (mark, title)


def side_info(
    source: dict[str, Any] | None,
    items: list[dict[str, Any]] | None = None,
) -> SideInfo:
    """What the column shows. source: the chat's newest message source (None: a Home Chat)."""
    mark = {"done": glyphs.CHECK, "canceled": glyphs.CROSS}
    rows = [
        (mark.get(str(i.get("status")), glyphs.RING), str(i.get("title") or ""))
        for i in items or []
    ]
    src = source or {}
    kind = str(src.get("kind") or "")
    if not kind:
        return SideInfo(t("side.home_from"), None, t("side.home_to"), items=rows)
    place = str(src.get("place_label") or "")
    label = kind_label(kind)
    if kind in ("github", "linear"):
        from_text = t(f"side.from.{kind}", place=place).strip()
    elif kind in CONNECTOR_KINDS:
        from_text = t("side.from.other", kind=label, place=place).strip()
    else:
        from_text = t("side.from.own", kind=label, place=src.get("label") or place).strip(": ")
    asked = t("side.you_owner") if src.get("is_owner") else src.get("asker_name")
    answers = t(f"side.to.{kind}") if kind in CONNECTOR_KINDS else t("side.to.other")
    url = src.get("url") or None
    return SideInfo(
        from_text,
        str(asked) if asked else None,
        answers,
        url,
        t("side.open_on", kind=label) if url else None,
        rows,
    )


class ChatSide(Static):
    DEFAULT_CSS = """
    ChatSide { width: 30; height: 1fr; background: $pane-sidebar; padding: 1 2; }
    """

    def __init__(self) -> None:
        super().__init__("", id="chat-side", markup=False)

    def show(self, info: SideInfo) -> None:
        out = Text(t("side.title"), style="bold dim")

        def section(name: str, value: str) -> None:
            out.append(f"\n\n{name}\n", style="dim")
            out.append(value)

        section(t("side.from"), info.from_text)
        if info.open_label:
            out.append("\n")
            out.append(info.open_label, style="dim")
        if info.asked_by:
            section(t("side.asked_by"), info.asked_by)
        section(t("side.answers_to"), info.answers_to)
        if info.items:
            out.append(f"\n\n{t('side.items')}", style="dim")
            for m, title in info.items:
                out.append(f"\n{glyphs.g(m)} {title}")
        out.append(f"\n\n{t('side.note')}", style="dim")
        self.update(out)

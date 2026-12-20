"""What a chat shows for a turn pepo started itself (contracts v2.6 user_message display).

The agent gets the full prompt with its "[pepo: ...]" lines; the screen gets only the human part
(display_text) and where it came from (source, contracts.connectors.MessageSource with kind
"automation", "look_around", "tidy_up", "suggestion", "mail" or "group" and a label).
"""

from __future__ import annotations

from typing import Any


def pepo_display(kind: str, label: str | None, text: str) -> dict[str, Any]:
    source: dict[str, Any] = {"kind": kind}
    if label:
        source["label"] = " ".join(label.split())[:120]
    return {"display_text": text.strip(), "source": source}

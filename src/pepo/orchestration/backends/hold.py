"""Why mail to an agent is not handed over right now, read from the same checks that hold it, so
what a send says is true when it says it.
orca: tmp/orca/src/main/runtime/orchestration/mailbox/delivery-hold/mailbox-delivery-hold.ts:8-56"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

HoldKind = Literal[
    "gone",  # the terminal is closed or its agent has exited
    "starting",  # the agent has not reached its prompt yet
    "stopping",  # pepo pressed Esc for `send --interrupt`; typing waits for that turn to end
    "prompt",  # a dialog only a person can answer
    "blocked",  # a startup dialog (folder trust, the full-access warning)
    "draft",  # typed text that a line from pepo would be submitted with
    "unread",  # an earlier line of this turn is not read yet; its check takes this mail too
    "unverified",  # working, and its prompt is not on the screen
    "busy",  # a turn runs (only --delivery immediate minds)
    "behind-prompt",  # a chat with an open card: queued, read after the card is answered
    "unsupported",  # a terminal agent pepo cannot type into (any but Claude)
]


@dataclass(frozen=True)
class Hold:
    kind: HoldKind
    detail: str | None = None

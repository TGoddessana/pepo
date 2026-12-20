"""Which worker runs in a terminal or a chat, and when it closes: one shared record per app, for the
closing strip at the top of each tab (widgets/worker_strip.py).

Two small reads when the daemon connects (the workers at work, and the finished ones still open),
then only pushes: orchestration.dispatch carries the whole Dispatch, auto_close_at included, and
settings.changed the settings. orca asks per pane instead and polls it
(tmp/orca/src/shared/orchestration/workers/worker-auto-close.ts).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from pepo.contracts.models import Dispatch
from pepo.contracts.rpc import OrchestrationSettings
from pepo.contracts.status import TerminalState, WorkerState
from pepo.tui.ext import CONNECTED
from pepo.tui.worker_rows import ACTIVE, RESET, unreadable

log = logging.getLogger("pepo.tui.worker_book")

GRACE_MIN = 2  # orca WORKER_AUTO_CLOSE_GRACE_MS: 2 minutes
_ATTR = "_pepo_worker_book"


def countdown(closes_at: int, now_ms: int) -> str:
    """m:ss until then, never below 0:00 (worker-auto-close.ts formatWorkerAutoCloseCountdown)."""
    seconds = max(0, -((now_ms - closes_at) // 1000))
    return f"{seconds // 60}:{seconds % 60:02d}"


def book_of(host: Any) -> WorkerBook | None:
    """The app's book, made on first use. None in an app that is no ext.Host (small test apps)."""
    book = getattr(host, _ATTR, None)
    if book is None and hasattr(host, "add_listener"):
        book = WorkerBook(host)
        setattr(host, _ATTR, book)
    return book


class WorkerBook:
    def __init__(self, host: Any) -> None:
        self.host = host
        self.dispatches: dict[str, Dispatch] = {}
        self.auto_close = True
        self._watchers: list[Callable[[], None]] = []
        self._touched: set[str] = set()
        self._gone: set[str] = set()  # deleted by `orchestration reset`
        self._clocked: set[str] = set()  # seen with a closing time: pepo closes these
        self._settings_pushed = False
        self._loading = False
        self._again = False
        host.add_listener([CONNECTED, "orchestration.dispatch", "settings.changed"], self._on_event)
        if getattr(host, "connected", True):
            self.reload()

    # ------------------------------------------------------------------ data

    def reload(self) -> None:
        if self._loading:
            self._again = True
            return
        self._loading = True
        self.host.run_worker(self._load_loop(), group="worker-book")

    async def _load_loop(self) -> None:
        try:
            while True:
                self._again = False
                try:
                    await self._load()
                except Exception:
                    log.exception("the workers could not be loaded")
                if not self._again:
                    return
        finally:
            self._loading = False

    async def _load(self) -> None:
        self._touched.clear()
        self._settings_pushed = False
        found: dict[str, Dispatch] = {}
        try:
            for params in (
                {"active_only": True},
                {"terminal_state": TerminalState.RECLAIMABLE.value},
            ):
                res = await self.host.client.call("orchestration.worker-list", params)
                for raw in res.get("dispatches") or []:
                    found[raw["id"]] = Dispatch.model_validate(raw)
            settings = OrchestrationSettings.model_validate(
                await self.host.client.call("settings.get", {})
            )
        except Exception as e:  # an older daemon: no strips
            log.debug("workers could not be read: %s", e)
            if not found:
                return
            settings = None
        for did in self._touched & set(self.dispatches):
            found[did] = self.dispatches[did]
        self.dispatches = {k: d for k, d in found.items() if k not in self._gone}
        if settings is not None and not self._settings_pushed:
            self.auto_close = settings.worker_auto_close
        self._tell()

    def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == CONNECTED:  # the first connection and every one after a drop
            self.reload()
        elif topic == "orchestration.dispatch":
            raw = data.get("dispatch") or {}
            if raw.get("id"):
                self.put(Dispatch.model_validate(raw))
        elif topic == "settings.changed":
            s = OrchestrationSettings.model_validate(data.get("settings") or {})
            self._settings_pushed = True
            if s.worker_auto_close != self.auto_close:
                self.auto_close = s.worker_auto_close
                self._tell()

    def put(self, d: Dispatch) -> None:
        if d.termination_reason == RESET or d.id in self._gone:
            self._gone.add(d.id)
            if self.dispatches.pop(d.id, None) is not None:
                self._tell()
            return
        old = self.dispatches.get(d.id)
        if old is not None and d.agent is None:
            d = d.model_copy(update={"agent": old.agent})
        self.dispatches[d.id] = d
        self._touched.add(d.id)
        if d != old:
            self._tell()

    # ------------------------------------------------------------------ views

    def watch(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._watchers.append(cb)

        def off() -> None:
            if cb in self._watchers:
                self._watchers.remove(cb)

        return off

    def _tell(self) -> None:
        for cb in list(self._watchers):
            cb()

    def worker_of(
        self, terminal_id: str | None = None, chat_id: str | None = None
    ) -> Dispatch | None:
        """The newest Dispatch that terminal or chat works on."""
        handle = f"terminal:{terminal_id}" if terminal_id else f"chat:{chat_id}"
        mine = [
            d
            for d in self.dispatches.values()
            if d.assignee_handle == handle
            or (terminal_id and d.terminal_id == terminal_id)
            or (chat_id and d.chat_session_id == chat_id)
        ]
        return max(mine, key=lambda d: (d.created_at, d.id), default=None)

    def closing(self, d: Dispatch | None, agent: str | None = None) -> tuple[bool, int | None]:
        """(pepo will close it, when). The time is None while it works. Not for a worker kept
        open, a borrowed or unsupervised one, or an agent whose end pepo cannot see."""
        if (
            d is None
            or d.keep_open
            or d.closed_at is not None
            or d.release_state is not None
            or not d.owns_terminal
            or not d.supervised
        ):
            return False, None
        if d.auto_close_at is not None:
            self._clocked.add(d.id)
            return True, d.auto_close_at
        # a finished worker that works again has no time until it rests, and still closes then
        works = d.id in self._clocked or (
            d.status in ACTIVE and d.worker_state == WorkerState.READY
        )
        readable = not unreadable(
            d.agent or agent, d.mode or ("chat" if d.chat_session_id else None)
        )
        return works and readable and self.auto_close, None

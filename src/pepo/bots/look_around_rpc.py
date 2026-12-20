"""Look around's daemon part (v2.3, lane N): the runner, the scheduler tick and bot.look-around.run.
Loaded through pepo.bots.rpc.

The tick: service "automations" (lane J) calls every listener once per scheduler tick (60 s,
orca runs Look around and Tidy up on the automation tick: tmp/orca/src/main/automations/
automation-service.ts:51,118). "automations" is set up after "bots" (contracts SETUP_ORDER), so
Ticks looks for it a moment after setup, retrying for a minute; without it pepo ticks on its own
timer. Tests drive LookAroundRunner.tick(now) directly.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.automations import ENV_TICK_MS, TICK_MS
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .look_around import LookAroundRunner
from .suggestions_rpc import store

log = logging.getLogger("pepo.bots.ticks")

SERVICE = "bots.look_around"
TICKS = "bots.ticks"
ATTACH_TRIES = 60  # seconds to wait for service "automations" before ticking on our own

TickFn = Callable[[int], Awaitable[Any] | None]


class Ticks:
    """One tick source for Look around and Tidy up."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.fns: list[TickFn] = []
        self.source: str | None = None  # "automations" | "own"
        self._handle: asyncio.TimerHandle | None = None
        self._tries = 0
        self._busy = False
        self._stopped = False
        self._tasks: set[asyncio.Task[None]] = set()  # own-timer ticks in flight

    def add(self, fn: TickFn) -> None:
        self.fns.append(fn)

    def start(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._handle = loop.call_later(0.2, self._attach)

    def stop(self) -> None:
        self._stopped = True
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        for task in list(self._tasks):
            task.cancel()

    def _attach(self) -> None:
        if self._stopped:
            return
        loop = asyncio.get_running_loop()
        if self.daemon.has_service("automations"):
            try:
                self.daemon.service("automations").add_tick_listener(self.tick)
                self.source = "automations"
                return
            except Exception:
                log.exception("automations would not take the look-around tick")
        self._tries += 1
        if self._tries < ATTACH_TRIES:
            self._handle = loop.call_later(1.0, self._attach)
            return
        self.source = "own"
        self._schedule_own(loop)

    def _period_s(self) -> float:
        try:
            return max(0.05, int(os.environ.get(ENV_TICK_MS, TICK_MS)) / 1000)
        except ValueError:
            return TICK_MS / 1000

    def _schedule_own(self, loop: asyncio.AbstractEventLoop) -> None:
        def fire() -> None:
            if self._stopped:
                return
            task = loop.create_task(self.tick(now_ms()))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            self._schedule_own(loop)

        self._handle = loop.call_later(self._period_s(), fire)

    async def tick(self, now: int | None = None) -> None:
        if self._stopped or self._busy:
            return
        self._busy = True
        try:
            for fn in list(self.fns):
                try:
                    r = fn(now if now is not None else now_ms())
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    log.exception("background tick failed")
        finally:
            self._busy = False


async def setup(daemon: DaemonContext) -> None:
    runner = LookAroundRunner(daemon, store(daemon))
    runner.close_stale()
    daemon.register_service(SERVICE, runner)
    ticks = Ticks(daemon)
    ticks.add(runner.tick)
    daemon.register_service(TICKS, ticks)
    ticks.start()


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service(TICKS):
        daemon.service(TICKS).stop()


def runner(daemon: Any) -> LookAroundRunner:
    try:
        return daemon.service(SERVICE)
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "look around not running") from None


@rpc_method("bot.look-around.run")
async def look_around_run(cc: CallContext, p: rpc.BotRef) -> Any:
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "only the owner can start a look", {"code": "not_owner"})
    bot = cc.daemon.service("bots").get_bot(p.bot)
    await runner(cc.daemon).run(bot)
    return rpc.Ok()

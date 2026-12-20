"""A small in-process DaemonContext for lane tests. No socket: call handlers directly.

    ctx = FakeDaemon.open(tmp_path)          # temp PEPO_HOME, migrations applied
    cc = ctx.call()                          # CallContext as owner
    res = await ctx.invoke("worktree.list", {})   # validates params, runs the registered handler
    assert ctx.events_of("worktree.changed")

Lane A's real Store/Daemon must behave the same way (same schema, same publish shape).
"""

from __future__ import annotations

import importlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from . import rpc
from .ids import now_ms
from .paths import PepoPaths, private_file
from .runtime import CallContext, registered_handlers

SQL_DIR = Path(__file__).parent / "sql"


def migration_files() -> list[Path]:
    return sorted(SQL_DIR.glob("[0-9][0-9][0-9]_*.sql"))


def apply_migrations(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    current = int(row[0]) if row else 0
    for f in migration_files():
        n = int(f.name[:3])
        if n <= current:
            continue
        conn.executescript(f.read_text())
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(n),),
        )
        conn.commit()
        current = n
    return current


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        private_file(Path(path))  # pepo.db holds chats and bot notes: 0600
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


class SimpleStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._depth = 0

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        else:
            self.conn.execute(f"SAVEPOINT sp{self._depth}")
        self._depth += 1
        try:
            yield self.conn
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("ROLLBACK")
            else:
                self.conn.execute(f"ROLLBACK TO sp{self._depth}")
                self.conn.execute(f"RELEASE sp{self._depth}")
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute(f"RELEASE sp{self._depth}")


@dataclass
class FakeDaemon:
    paths: PepoPaths
    store: SimpleStore
    started_at: int = field(default_factory=now_ms)
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    services: dict[str, Any] = field(default_factory=dict)
    listeners: list[tuple[frozenset[str], Any]] = field(default_factory=list)

    @classmethod
    def open(cls, root: Path) -> FakeDaemon:
        paths = PepoPaths(
            home=root / "pepo-home",
            workspaces=root / "workspaces",
            skills_home=root / "skills",
            agent_home=root / "agent-home",
        )
        paths.ensure()
        conn = connect(paths.db)
        apply_migrations(conn)
        return cls(paths=paths, store=SimpleStore(conn))

    # DaemonContext
    def publish(self, topic: str, data: BaseModel | dict[str, Any]) -> None:
        payload = data.model_dump(mode="json") if isinstance(data, BaseModel) else data
        self.events.append((topic, payload))
        for topics, fn in list(self.listeners):
            if topic in topics or "*" in topics:
                fn(topic, payload)

    def add_listener(self, topics: list[str], fn: Any) -> None:
        self.listeners.append((frozenset(topics), fn))

    def register_service(self, name: str, service: Any) -> None:
        self.services[name] = service

    def service(self, name: str) -> Any:
        return self.services[name]

    def has_service(self, name: str) -> bool:
        return name in self.services

    # helpers
    def call(self, caller: str = "owner", client: str = "test") -> CallContext:
        return CallContext(daemon=self, caller=caller, conn_id="test", client=client)

    async def setup_modules(self, *modules: str) -> None:
        """Import pepo.<m>.rpc and run its setup(); e.g. await d.setup_modules('git', 'workspace')."""
        for m in modules:
            mod = importlib.import_module(f"pepo.{m}.rpc")
            setup = getattr(mod, "setup", None)
            if setup:
                await setup(self)

    async def invoke(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        caller: str = "owner",
        client: str = "test",
    ) -> Any:
        params_model, _ = rpc.METHODS[method]
        p = params_model.model_validate(params or {})
        handler = registered_handlers()[method]
        res = await handler(self.call(caller, client), p)
        return res

    def events_of(self, topic: str) -> list[dict[str, Any]]:
        return [d for t, d in self.events if t == topic]

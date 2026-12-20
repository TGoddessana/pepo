"""The daemon's SQLite store (runtime.Store Protocol).

One connection, owned by the daemon's asyncio thread. The schema and migrations are the contract's
(`pepo.contracts.testing.connect` + `apply_migrations`); this module only adds the transaction
helper and a few typed conveniences. Other lanes write their own SQL against `store.conn`.

    store = Store.open(paths.db)
    with store.tx() as conn:            # BEGIN IMMEDIATE ... COMMIT, nested = SAVEPOINT
        conn.execute("INSERT ...")
    rows = store.all("SELECT * FROM projects")
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pepo.contracts.testing import apply_migrations, connect

__all__ = ["Store"]


class Store:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._depth = 0

    @classmethod
    def open(cls, path: Path | str) -> Store:
        conn = connect(path)
        apply_migrations(conn)
        return cls(conn)

    @property
    def schema_version(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0

    @property
    def in_tx(self) -> bool:
        return self._depth > 0

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT (ROLLBACK on error). Nesting uses savepoints.

        Same semantics as contracts.testing.SimpleStore, so lane tests on FakeDaemon hold here.
        """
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

    # ---------------------------------------------------------------- small helpers

    def one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return row[0] if row else None

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

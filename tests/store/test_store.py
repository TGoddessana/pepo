import sqlite3

import pytest

from pepo.contracts.models import LayoutValue
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import Store as StoreProtocol
from pepo.contracts.testing import migration_files
from pepo.store import Store
from pepo.store.rpc import read_layout, write_layout


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "pepo.db")
    yield s
    s.close()


def test_open_applies_contract_migrations(store):
    assert isinstance(store, StoreProtocol)
    assert store.schema_version == int(migration_files()[-1].name[:3])
    tables = {r[0] for r in store.all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"projects", "layout", "activity", "agent_sessions"} <= tables
    assert store.scalar("PRAGMA journal_mode") == "wal"
    assert store.scalar("PRAGMA foreign_keys") == 1


def test_reopen_is_idempotent(tmp_path):
    Store.open(tmp_path / "a.db").close()
    s = Store.open(tmp_path / "a.db")
    assert s.schema_version == int(migration_files()[-1].name[:3])
    s.close()


def _projects(store):
    return [r["id"] for r in store.all("SELECT id FROM projects ORDER BY id")]


def _add(conn, pid):
    conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES(?,?,?,0)", (pid, pid, f"/p/{pid}")
    )


def test_tx_commits_and_rolls_back(store):
    with store.tx() as conn:
        _add(conn, "a")
    with pytest.raises(RuntimeError), store.tx() as conn:
        _add(conn, "b")
        raise RuntimeError("boom")
    assert _projects(store) == ["a"]
    assert not store.in_tx


def test_nested_tx_uses_savepoints(store):
    with store.tx() as conn:
        _add(conn, "outer")
        with pytest.raises(sqlite3.IntegrityError), store.tx() as inner:
            _add(inner, "inner")
            _add(inner, "inner")  # duplicate key: only the savepoint rolls back
        with store.tx() as inner:
            _add(inner, "kept")
    assert _projects(store) == ["kept", "outer"]


def test_layout_rev_and_conflict(store):
    st = read_layout(store, "main")
    assert st.rev == 0 and st.updated_at == 0
    st = write_layout(store, "main", LayoutValue(), if_rev=0)
    assert st.rev == 1
    with pytest.raises(RpcError) as e:
        write_layout(store, "main", LayoutValue(), if_rev=0)
    assert e.value.code == ErrorCode.CONFLICT
    assert e.value.data["rev"] == 1
    assert write_layout(store, "main", LayoutValue(), if_rev=None).rev == 2
    assert read_layout(store, "main").rev == 2


def test_migration_003_drops_tmux_layouts(tmp_path):
    """v2.0: the tmux layout mode is gone. Its rows go and the fields only it used are removed."""
    import json

    from pepo.contracts.testing import apply_migrations, connect

    conn = connect(tmp_path / "s.db")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for f in migration_files():
        if int(f.name[:3]) <= 2:
            conn.executescript(f.read_text())
    conn.execute("INSERT INTO meta VALUES('schema_version','2')")
    old = {
        "mode": "tmux",
        "switch": "swap",
        "widths": {"sidebar": 32},
        "tmux": {"session": "w"},
        "active_group": "wt1",
    }
    for key in ("tmux:work", "main"):
        conn.execute(
            "INSERT INTO layout(key, value, rev, updated_at) VALUES(?,?,1,1)",
            (key, json.dumps(old)),
        )
    assert apply_migrations(conn) >= 3
    rows = {r["key"]: json.loads(r["value"]) for r in conn.execute("SELECT * FROM layout")}
    assert rows == {"main": {"active_group": "wt1"}}

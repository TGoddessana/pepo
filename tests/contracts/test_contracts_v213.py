"""Contracts v2.13: the three lanes that met here (v2.11 P4 gaps, v2.12 agent runtime, v2.13
accounts and usage) as one contract. Migrations 009, 010 and 011 apply in that order, on a new
database and on one a v2.10 daemon left at 008."""

from __future__ import annotations

import sqlite3

from pepo.contracts import rpc
from pepo.contracts.testing import SQL_DIR, apply_migrations, migration_files


def test_version_is_the_merged_one():
    # v2.13 at the merge; later rounds only add (tests/contracts/test_contracts_v215.py)
    assert tuple(int(n) for n in rpc.CONTRACT_VERSION.split(".")) >= (2, 13, 0)


def test_migration_numbers_have_no_gap_and_no_twin():
    numbers = [int(f.name[:3]) for f in migration_files()]
    assert numbers == list(range(1, len(numbers) + 1)) and numbers[-1] == 11
    names = {int(f.name[:3]): f.name for f in migration_files()}
    assert (names[9], names[10], names[11]) == (
        "009_p4_gaps.sql",
        "010_agents.sql",
        "011_accounts_usage.sql",
    )


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def check_v213(conn: sqlite3.Connection) -> None:
    # 009 (v2.11)
    assert {"linked_issue", "linked_linear"} <= columns(conn, "worktrees")
    assert "cleanup_policy" in columns(conn, "projects")
    assert {"cleanup_dismissals", "cleanup_runs"} <= tables(conn)
    # 010 (v2.12)
    assert {"outcome", "transcript_path"} <= columns(conn, "agent_sessions")
    # 011 (v2.13)
    assert {"accounts", "account_selection", "account_sessions", "usage_limits"} <= tables(conn)


def test_a_new_database_gets_all_eleven(tmp_path):
    conn = sqlite3.connect(tmp_path / "new.db")
    assert apply_migrations(conn) == 11
    check_v213(conn)
    assert apply_migrations(conn) == 11  # and nothing runs twice


def test_a_database_at_008_keeps_its_rows_and_gets_009_to_011(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for f in migration_files():
        if int(f.name[:3]) <= 8:
            conn.executescript(f.read_text())
    conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', '8')")
    conn.execute(
        "INSERT INTO projects(id, name, path, created_at) VALUES('p1', 'web', '/r/web', 1)"
    )
    conn.execute(
        "INSERT INTO worktrees(id, project_id, name, path, branch, is_main, created_at)"
        " VALUES('w1', 'p1', 'main', '/r/web', 'main', 1, 1)"
    )
    conn.execute(
        "INSERT INTO agent_sessions(id, agent, mode, worktree_id, list_status, created_at)"
        " VALUES('a1', 'claude', 'terminal', 'w1', 'idle', 1)"
    )
    conn.commit()
    assert not {"accounts", "cleanup_runs"} & tables(conn)
    assert apply_migrations(conn) == 11
    check_v213(conn)
    row = conn.execute(
        "SELECT w.linked_issue, p.cleanup_policy, a.outcome FROM worktrees w"
        " JOIN projects p ON p.id = w.project_id JOIN agent_sessions a ON a.worktree_id = w.id"
    ).fetchone()
    assert row == (None, None, None)  # old rows mean what they meant
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "11"


def test_every_lane_s_methods_are_in_the_one_table():
    for method in (
        "workspace.assist",  # v2.11
        "agent.hooks.status",  # v2.12
        "usage.summary",  # v2.13
        "sessions.search",
        "accounts.select",
        "mcp.list",
    ):
        assert method in rpc.METHODS, method
    assert SQL_DIR.is_dir()

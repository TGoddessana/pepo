import sqlite3

from pepo.contracts import rpc, status
from pepo.contracts.paths import PepoPaths
from pepo.contracts.status import (
    AgentPhase,
    AgentState,
    AgentTransition,
    ItemStatus,
    claude_hook_state,
    hook_row_transition,
    item_transition_allowed,
)
from pepo.contracts.testing import FakeDaemon, apply_migrations, migration_files


def test_paths_follow_env(tmp_path):
    p = PepoPaths.from_env()
    assert str(p.home).startswith(str(tmp_path))
    assert p.socket == p.home / "run" / "pepo.sock"


def test_migrations_apply_and_are_idempotent(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    last = int(migration_files()[-1].name[:3])  # numbers may skip while lanes merge
    assert apply_migrations(conn) == last
    assert apply_migrations(conn) == last
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in [
        "projects",
        "worktrees",
        "terminals",
        "agent_sessions",
        "chat_sessions",
        "chat_events",
        "bots",
        "bot_items",
        "bot_item_events",
        "bot_groups",
        "runs",
        "tasks",
        "dispatch_contexts",
        "worker_dispatches",
        "messages",
        "layout",
    ]:
        assert t in tables


def test_item_status_check_constraint(tmp_path):
    d = FakeDaemon.open(tmp_path)
    c = d.store.conn
    c.execute(
        "INSERT INTO bots(id,name,folder,created_at,updated_at) VALUES('b','scout','scout',0,0)"
    )
    try:
        c.execute(
            "INSERT INTO bot_items(uid,number,owner_bot_id,chat_id,title,status,"
            "last_activity_at,created_at,updated_at) VALUES('i',1,'b','c','t','bogus',0,0,0)"
        )
        raise AssertionError("CHECK should refuse")
    except sqlite3.IntegrityError:
        pass


def test_every_method_has_models():
    for name, (pm, rm) in rpc.METHODS.items():
        assert "." in name
        pm.model_json_schema()
        rm.model_json_schema()


def test_claude_hook_mapping():
    assert claude_hook_state("UserPromptSubmit", {}) == AgentState.WORKING
    assert claude_hook_state("PreToolUse", {"tool_name": "Bash"}) == AgentState.WORKING
    assert claude_hook_state("PreToolUse", {"tool_name": "AskUserQuestion"}) == AgentState.WAITING
    assert claude_hook_state("PermissionRequest", {}) == AgentState.WAITING
    assert claude_hook_state("Stop", {}) == AgentState.DONE
    assert (
        claude_hook_state("Notification", {"notification_type": "idle_prompt"}) == AgentState.DONE
    )
    assert claude_hook_state("SessionStart", {"source": "compact"}) is None


def test_transitions_match_orca():
    W, N, D, Rst = AgentPhase.WORKING, AgentPhase.NEEDS_YOU, AgentPhase.DONE, AgentPhase.REST
    assert hook_row_transition(Rst, W) == AgentTransition.PROMPT_SUBMITTED
    assert hook_row_transition(W, N) == AgentTransition.NEEDS_INPUT
    assert hook_row_transition(N, W) is None  # approval resume is not news
    assert hook_row_transition(W, D) == AgentTransition.TURN_FINISHED
    assert hook_row_transition(W, D, failed=True) == AgentTransition.ERRORED
    assert hook_row_transition(W, D, session_boundary=True) is None
    assert status.next_agent_phase(Rst, D) == Rst


def test_item_rules():
    assert not item_transition_allowed(ItemStatus.NEEDS_YOU, ItemStatus.WAITING)
    assert item_transition_allowed(ItemStatus.NEEDS_YOU, ItemStatus.WORKING)
    assert item_transition_allowed(ItemStatus.DONE, ItemStatus.WORKING)  # reopen (orca)
    assert not item_transition_allowed(ItemStatus.DONE, ItemStatus.NEEDS_YOU)
    assert item_transition_allowed(ItemStatus.PLANNED, ItemStatus.NEEDS_YOU)


def test_status_looks_cover_all():
    assert set(status.AGENT_LOOKS) == set(status.AgentListStatus)
    assert set(status.ITEM_LOOKS) == set(status.ItemStatus)


def test_i18n_has_every_look_word():
    from pepo.tui.i18n import _table

    en = _table("en")
    words = (
        [lk.word for lk in status.AGENT_LOOKS.values()]
        + [lk.word for lk in status.ITEM_LOOKS.values()]
        + list(status.ITEM_GROUP_WORDS.values())
    )
    missing = [w for w in words if w not in en]
    assert not missing, missing


def test_theme_has_every_look_color():
    from pepo.tui.theme import TOKENS

    for lk in list(status.AGENT_LOOKS.values()) + list(status.ITEM_LOOKS.values()):
        assert lk.color in TOKENS


def test_interrupt_rests_without_news():
    from pepo.contracts.status import claude_hook_ended_on_purpose, hook_state_phase

    st = claude_hook_state("Interrupt", {"reason": "permission_denied"})
    assert st == AgentState.DONE
    phase = hook_state_phase(st, claude_hook_ended_on_purpose("Interrupt", {}))
    assert phase == AgentPhase.REST
    assert hook_row_transition(AgentPhase.NEEDS_YOU, phase) is None


def test_permission_request_kind():
    from pepo.contracts.status import permission_request_kind

    assert permission_request_kind("AskUserQuestion") == "question"
    assert permission_request_kind("Bash") == "permission"

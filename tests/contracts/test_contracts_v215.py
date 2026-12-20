"""Contracts v2.15: round 2 of the data lane (contracts/r2_data.py, docs/11-p5-accounts.html)."""

from __future__ import annotations

from pepo.contracts import p5_data, r2_data, rpc


def test_version_and_tables_are_merged():
    assert tuple(int(n) for n in rpc.CONTRACT_VERSION.split(".")) >= (2, 15, 0)
    for name, pair in r2_data.R2_DATA_METHODS.items():
        assert rpc.METHODS[name] == pair
    for name, model in r2_data.R2_DATA_TOPICS.items():
        assert rpc.TOPICS[name] is model
    # nothing of round 1 was renamed or taken away
    for name, pair in p5_data.P5_DATA_METHODS.items():
        assert rpc.METHODS[name] == pair


def test_session_agents_are_orcas_26():
    assert len(p5_data.SESSION_AGENTS) == 26
    assert p5_data.SESSION_AGENTS[:4] == ("claude", "codebuddy", "qoder", "codex")
    assert p5_data.SESSION_AGENT_LABELS["dsh"] == "DeepSeek Harness"


def test_round_one_clients_still_parse():
    """Additions only: a v2.13 answer is still a valid v2.15 answer."""
    row = p5_data.SessionRow(
        id="claude:a", agent="claude", session_id="a", title="t", file_path="/x", modified_at=1
    )
    assert (row.can_delete, row.can_resume, row.subagents) == (False, True, 0)
    assert p5_data.SessionList().agents == []
    assert p5_data.SessionShowParams(id="a").subagent is None

"""Skills: bundled stubs and guides, install into a temp agent home (tests/conftest.py env)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pepo.cli.main import main
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.skills import library

NAMES = ["pepo-cli", "pepo-orchestration"]


@pytest.fixture
def paths(tmp_path) -> PepoPaths:
    p = PepoPaths.from_env()
    # the autouse fixture points every path at tmp_path: never the real home
    for d in (p.home, p.skills_home, p.agent_home):
        assert str(d).startswith(str(tmp_path))
    return p


def test_bundled_skills_have_stub_and_guide():
    got = library.bundled()
    assert [b.name for b in got] == NAMES
    for b in got:
        stub = (b.path / "SKILL.md").read_text()
        assert stub.startswith("---\nname: " + b.name)
        assert f"pepo skills get {b.name}" in stub  # discovery stub loads the guide
        assert "orca" not in stub.lower()
        guide = library.guide(b.name)
        assert guide.startswith("---\nname: " + b.name) and len(guide) > len(stub)
        assert b.description
    g = library.guide("pepo-orchestration")
    assert "pepo orchestration worker-start" in g and "worker_done" in g
    refs = library.references("pepo-orchestration")
    assert refs == [
        "references/coordinator-loop.md",
        "references/messaging-and-gates.md",
        "references/parallel-start.md",
        "references/recovery-and-cleanup.md",
        "references/worker-teardown.md",
    ]
    for name in refs:
        assert f"`{name}`" in g  # the guide says when to load each one
    ref = library.guide("pepo-orchestration", reference="references/coordinator-loop.md")
    assert ref.startswith("# Coordinator loop")
    last = library.guide("pepo-orchestration", reference=refs[-1])
    assert library.guide("pepo-orchestration", full=True).endswith(last)


def test_unknown_skill_and_reference():
    with pytest.raises(RpcError) as e:
        library.guide("nope")
    assert e.value.code == ErrorCode.NOT_FOUND
    with pytest.raises(RpcError):
        library.guide("pepo-cli", reference="references/x.md")


def test_install_for_claude_links_into_agent_home(paths):
    done = library.install(paths, None, ["claude"])
    for name in NAMES:
        canonical = paths.skills_home / name
        link = paths.agent_home / ".claude" / "skills" / name
        assert (canonical / "SKILL.md").read_text() == (
            library.get_bundled(name).path / "SKILL.md"
        ).read_text()
        assert link.is_symlink() and Path(os.readlink(link)) == canonical
        assert (link / "SKILL.md").is_file()
        assert str(canonical / "SKILL.md") in done and str(link) in done
    skills = {s.name: s for s in library.list_skills(paths)}
    assert skills["pepo-cli"].installed == {"claude": True, "codex": False}
    # idempotent: a second install replaces its own links
    again = library.install(paths, ["pepo-cli"], ["claude"])
    assert len(again) == 2


def test_install_for_codex_and_all(paths):
    library.install(paths, ["pepo-orchestration"], ["all"])
    codex = paths.agent_home / ".agents" / "skills" / "pepo-orchestration"
    assert codex.is_symlink() and codex.resolve() == (paths.skills_home / "pepo-orchestration")
    s = {x.name: x for x in library.list_skills(paths)}["pepo-orchestration"]
    assert s.installed == {"claude": True, "codex": True}


def test_codex_reads_canonical_when_skills_home_is_its_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_SKILLS_HOME", str(tmp_path / "agent-home" / ".agents" / "skills"))
    p = PepoPaths.from_env()
    done = library.install(p, ["pepo-cli"], ["codex"])
    assert done == [str(p.skills_home / "pepo-cli" / "SKILL.md")]  # nothing to link
    assert not (p.skills_home / "pepo-cli").is_symlink()
    assert library.is_installed(p, "pepo-cli", "codex")


def test_install_refuses_foreign_folders(paths):
    foreign = paths.agent_home / ".claude" / "skills" / "pepo-cli"
    foreign.mkdir(parents=True)
    (foreign / "SKILL.md").write_text("---\nname: something-else\n---\n")
    with pytest.raises(RpcError) as e:
        library.install(paths, ["pepo-cli"], ["claude"])
    assert e.value.code == ErrorCode.CONFLICT
    assert (foreign / "SKILL.md").read_text().startswith("---\nname: something-else")
    with pytest.raises(RpcError) as e:
        library.install(paths, ["pepo-cli"], ["cursor"])
    assert e.value.code == ErrorCode.INVALID_PARAMS


def test_cli_list_get_install(paths, capsys):
    assert main(["skills", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["skills"]
    assert [s["name"] for s in listed] == NAMES
    assert main(["skills", "show", "pepo-orchestration"]) == 0
    assert "# pepo orchestration" in capsys.readouterr().out
    assert main(["skills", "get", "pepo-cli", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "pepo-cli"
    assert main(["skills", "install", "pepo-orchestration", "--agent", "claude,codex"]) == 0
    out = capsys.readouterr().out.split()
    assert str(paths.agent_home / ".claude" / "skills" / "pepo-orchestration") in out
    assert str(paths.agent_home / ".agents" / "skills" / "pepo-orchestration") in out
    assert not (paths.skills_home / "pepo-cli").exists()
    assert main(["skills", "get", "nope"]) == 2


async def test_rpc_handlers(tmp_path):
    import pepo.skills.rpc  # noqa: F401  (registers the handlers)

    d = FakeDaemon.open(tmp_path / "d")
    res = await d.invoke("skills.list")
    assert [s.name for s in res.skills] == NAMES
    body = await d.invoke("skills.get", {"name": "pepo-cli"})
    assert body.body.startswith("---\nname: pepo-cli")
    inst = await d.invoke(
        "skills.install", {"names": ["pepo-cli"], "agents": ["claude"]}, client="tui"
    )
    link = d.paths.agent_home / ".claude" / "skills" / "pepo-cli"
    assert str(link) in inst.installed and link.is_symlink()

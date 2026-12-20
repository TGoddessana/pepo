"""v2.9 lane 3: a skill's state per agent (installed / missing / outdated / other), Replace moves
a same-named folder to the backup folder, and skills.install is a person's call (docs/08 section 4,
8 scene 8). orca: bundled-skill-summary.ts:132-153."""

from __future__ import annotations

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.daemon.testing import temp_paths
from pepo.skills import library


@pytest.fixture
def paths(tmp_path):
    p = temp_paths(tmp_path)
    p.skills_home.mkdir(parents=True)
    p.agent_home.mkdir(parents=True)
    return p


def state(paths, name="pepo-cli"):
    return {s.name: s for s in library.list_skills(paths)}[name].state


def test_missing_then_installed(paths):
    assert state(paths) == {"claude": "missing", "codex": "missing"}
    library.install(paths, ["pepo-cli"], ["claude"])
    assert state(paths)["claude"] == "installed"


def test_another_versions_stub_is_outdated(paths):
    library.install(paths, ["pepo-cli"], ["claude", "codex"])
    stub = paths.skills_home / "pepo-cli" / "SKILL.md"
    stub.write_text(stub.read_text().replace("# pepo CLI", "# pepo CLI (old)"))
    assert state(paths) == {"claude": "outdated", "codex": "outdated"}
    library.install(paths, ["pepo-cli"], ["claude", "codex"])  # "Update"
    assert state(paths) == {"claude": "installed", "codex": "installed"}


def test_a_foreign_folder_is_other_and_replace_moves_it_aside(paths):
    foreign = paths.agent_home / ".claude" / "skills" / "pepo-cli"
    foreign.mkdir(parents=True)
    (foreign / "SKILL.md").write_text("---\nname: something-else\n---\nmine\n")
    assert state(paths)["claude"] == "other"
    with pytest.raises(RpcError) as e:
        library.install(paths, ["pepo-cli"], ["claude"])
    assert e.value.code == ErrorCode.CONFLICT
    library.install(paths, ["pepo-cli"], ["claude"], replace=True)
    assert state(paths)["claude"] == "installed"
    backups = list((paths.skills_home.parent / ".pepo-skill-backups").iterdir())
    assert len(backups) == 1 and backups[0].name.startswith("pepo-cli-claude-")
    assert "mine" in (backups[0] / "SKILL.md").read_text()


def test_a_foreign_canonical_folder_is_other(paths):
    canon = paths.skills_home / "pepo-orchestration"
    canon.mkdir()
    (canon / "SKILL.md").write_text("---\nname: nope\n---\n")
    assert state(paths, "pepo-orchestration") == {"claude": "other", "codex": "other"}
    library.install(paths, ["pepo-orchestration"], ["claude"], replace=True)
    assert state(paths, "pepo-orchestration")["claude"] == "installed"
    assert (paths.skills_home.parent / ".pepo-skill-backups").is_dir()


async def test_install_is_a_persons_call(tmp_path):
    import pepo.skills.rpc  # noqa: F401

    d = FakeDaemon.open(tmp_path / "d")
    with pytest.raises(RpcError) as e:
        await d.invoke("skills.install", {"names": ["pepo-cli"]})
    assert e.value.code == ErrorCode.REFUSED
    with pytest.raises(RpcError):
        await d.invoke(
            "skills.install", {"names": ["pepo-cli"]}, caller="terminal:t1", client="tui"
        )
    assert not (d.paths.agent_home / ".claude").exists()
    await d.invoke("skills.install", {"names": ["pepo-cli"]}, client="tui")
    assert (d.paths.agent_home / ".claude" / "skills" / "pepo-cli").is_symlink()

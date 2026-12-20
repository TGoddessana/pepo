"""Bundled skills: list, read and install them. No daemon needed (orca reads its bundled skill
registry locally too: tmp/orca/src/cli/specs/skills.ts:46-90).

Layout (orca's, docs/04 section 9):
- data/<name>/SKILL.md is a small discovery stub ("run `pepo skills get <name>`"); it is what gets
  installed, so an installed skill always loads the guide of the pepo that runs it
  (orca: tmp/orca/skills/*/SKILL.md, tmp/orca/src/cli/skills/skill-guide-get.ts).
- data/<name>/GUIDE.md is the guide `pepo skills get <name>` prints; data/<name>/references/*.md
  are loaded one at a time with --reference.
- install copies the stub to PEPO_SKILLS_HOME/<name>/ (the canonical copy, default
  ~/.agents/skills) and links it into each agent's own skills folder under PEPO_AGENT_HOME.
  orca: tmp/orca/src/shared/skills/installation/skill-install-providers.ts:13-27: Claude Code
  reads <home>/.claude/skills; Codex has no separate placement and reads the canonical
  .agents/skills, so pepo links <agent_home>/.agents/skills/<name> only when PEPO_SKILLS_HOME is
  somewhere else. orca also honors CLAUDE_CONFIG_DIR; pepo does not, so a test home never
  leaks into a real one.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from pepo.contracts.models import Skill
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import ErrorCode, RpcError

DATA = Path(__file__).parent / "data"
STUB = "SKILL.md"
GUIDE = "GUIDE.md"

# agent -> path segments of its global skills folder under the agent home (None: canonical)
AGENT_SKILL_DIRS: dict[str, tuple[str, ...] | None] = {
    "claude": (".claude", "skills"),
    "codex": None,
}
CANONICAL_SEGMENTS = (".agents", "skills")


@dataclass(frozen=True)
class Bundled:
    name: str
    description: str
    path: Path


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("pepo")
    except Exception:
        return "0"


def _frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    data = yaml.safe_load(text[3:end]) or {}
    return data if isinstance(data, dict) else {}


def bundled() -> list[Bundled]:
    out = []
    for d in sorted(DATA.iterdir()):
        stub = d / STUB
        if not stub.is_file():
            continue
        meta = _frontmatter(stub.read_text(encoding="utf-8"))
        desc = " ".join(str(meta.get("description") or "").split())
        out.append(Bundled(name=str(meta.get("name") or d.name), description=desc, path=d))
    return out


def get_bundled(name: str) -> Bundled:
    for b in bundled():
        if b.name == name:
            return b
    known = ", ".join(b.name for b in bundled())
    raise RpcError(ErrorCode.NOT_FOUND, f"unknown skill: {name} (bundled: {known})")


def references(name: str) -> list[str]:
    ref_dir = get_bundled(name).path / "references"
    if not ref_dir.is_dir():
        return []
    return sorted(f"references/{p.name}" for p in ref_dir.glob("*.md"))


def guide(name: str, *, reference: str | None = None, full: bool = False) -> str:
    """The version-matched guide (`pepo skills get`)."""
    b = get_bundled(name)
    if reference is not None:
        ref = reference if reference.startswith("references/") else f"references/{reference}"
        if ref not in references(name):
            raise RpcError(
                ErrorCode.NOT_FOUND,
                f"no reference {reference!r} in {name} (have: {', '.join(references(name))})",
            )
        return (b.path / ref).read_text(encoding="utf-8")
    path = b.path / GUIDE
    body = (path if path.is_file() else b.path / STUB).read_text(encoding="utf-8")
    if full:
        for ref in references(name):
            body += f"\n\n<!-- {ref} -->\n\n" + (b.path / ref).read_text(encoding="utf-8")
    return body


def agent_dir(paths: PepoPaths, agent: str) -> Path:
    if agent not in AGENT_SKILL_DIRS:
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            f"unknown agent: {agent} (known: {', '.join(AGENT_SKILL_DIRS)}, all)",
        )
    segs = AGENT_SKILL_DIRS[agent] or CANONICAL_SEGMENTS
    return paths.agent_home.joinpath(*segs)


def expand_agents(agents: list[str]) -> list[str]:
    out: list[str] = []
    for a in agents:
        for part in a.split(","):
            part = part.strip()
            if not part:
                continue
            for x in AGENT_SKILL_DIRS if part == "all" else [part]:
                if x not in out:
                    out.append(x)
    return out


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def is_installed(paths: PepoPaths, name: str, agent: str) -> bool:
    canonical = paths.skills_home / name
    if not (canonical / STUB).is_file():
        return False
    return _same(agent_dir(paths, agent) / name, canonical)


def _canonical_state(canonical: Path, b: Bundled) -> str:
    """ "absent" | "current" | "outdated" | "other" for the canonical folder."""
    if canonical.is_symlink() or (canonical.exists() and not canonical.is_dir()):
        return "other"
    if not canonical.is_dir() or not any(canonical.iterdir()):
        return "absent"
    if not _ours(canonical, b.name):
        return "other"
    # the stub is pepo's own text for the version that wrote it: a different text is another pepo
    if (canonical / STUB).read_bytes() != (b.path / STUB).read_bytes():
        return "outdated"
    return "current"


def skill_state(paths: PepoPaths, b: Bundled, agent: str) -> str:
    """One skill for one agent: "installed", "missing", "outdated" (pepo's copy from another
    version, or a link install would redo) or "other" (a same-named folder pepo did not make;
    the page offers "Replace with pepo's").
    # tmp/orca/src/shared/skills/bundled/bundled-skill-summary.ts:132-153
    # tmp/orca/src/shared/skills/bundled/bundled-skill-locations.ts:53-58"""
    canonical = paths.skills_home / b.name
    link = agent_dir(paths, agent) / b.name
    have = _canonical_state(canonical, b)
    if have in ("other", "outdated"):
        return have
    if _same(link, canonical) and (link.exists() or link.is_symlink()):
        return "installed" if have == "current" else "missing"
    if link.is_symlink():
        return "outdated" if have == "current" else "missing"
    if link.exists():
        if link.is_dir() and _ours(link, b.name):
            return "outdated"
        return "other"
    return "missing"


def list_skills(paths: PepoPaths) -> list[Skill]:
    v = _version()
    return [
        Skill(
            name=b.name,
            description=b.description,
            version=v,
            installed={a: is_installed(paths, b.name, a) for a in AGENT_SKILL_DIRS},
            state={a: skill_state(paths, b, a) for a in AGENT_SKILL_DIRS},
        )
        for b in bundled()
    ]


def _ours(path: Path, name: str) -> bool:
    """A directory a previous install made: its stub names this skill."""
    stub = path / STUB
    return stub.is_file() and _frontmatter(stub.read_text(encoding="utf-8")).get("name") == name


def backup_dir(paths: PepoPaths) -> Path:
    """~/.agents/.pepo-skill-backups (the parent of PEPO_SKILLS_HOME, so a test never reaches the
    real one). orca: skillBackupDirectory, bundled-skill-locations.ts:53-58"""
    return paths.skills_home.parent / ".pepo-skill-backups"


def _move_aside(paths: PepoPaths, path: Path, label: str) -> Path:
    """Move a folder pepo did not make (or an older copy) into the backup folder; returns where."""
    dest_dir = backup_dir(paths)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = dest_dir / f"{label}-{stamp}"
    n = 1
    while dest.exists() or dest.is_symlink():
        n += 1
        dest = dest_dir / f"{label}-{stamp}-{n}"
    shutil.move(str(path), str(dest))
    return dest


def install(
    paths: PepoPaths,
    names: list[str] | None = None,
    agents: list[str] | None = None,
    replace: bool = False,
) -> list[str]:
    """Copy each stub to the canonical folder and link it for each agent. Returns the paths
    written or linked. Refuses to replace a folder or file that is not a previous pepo install,
    unless `replace`: then that folder (and an older pepo copy) moves to backup_dir() first, as
    orca's "Replace with Orca's" does (bundled-skill-summary.ts:132-153)."""
    chosen = [get_bundled(n) for n in names] if names else bundled()
    agent_ids = expand_agents(agents or ["claude"])
    for a in agent_ids:
        agent_dir(paths, a)  # validate before writing anything
    done: list[str] = []
    for b in chosen:
        canonical = paths.skills_home / b.name
        if replace:
            if _canonical_state(canonical, b) in ("other", "outdated"):
                _move_aside(paths, canonical, b.name)
            for a in agent_ids:
                link = agent_dir(paths, a) / b.name
                if link.is_dir() and not link.is_symlink() and not _ours(link, b.name):
                    _move_aside(paths, link, f"{b.name}-{a}")
        if canonical.is_symlink() or (canonical.exists() and not canonical.is_dir()):
            raise RpcError(ErrorCode.CONFLICT, f"{canonical} exists and is not a folder")
        if canonical.is_dir() and any(canonical.iterdir()) and not _ours(canonical, b.name):
            raise RpcError(ErrorCode.CONFLICT, f"{canonical} exists and is not a pepo skill")
        canonical.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(b.path / STUB, canonical / STUB)
        done.append(str(canonical / STUB))
        for a in agent_ids:
            link = agent_dir(paths, a) / b.name
            if not link.is_symlink() and _same(link, canonical):
                continue  # this agent reads the canonical folder itself
            if link.is_symlink():
                link.unlink()
            elif link.exists():
                if not (link.is_dir() and _ours(link, b.name)):
                    raise RpcError(ErrorCode.CONFLICT, f"{link} exists and is not a pepo link")
                shutil.rmtree(link)
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(canonical, link, target_is_directory=True)
            done.append(str(link))
    return done

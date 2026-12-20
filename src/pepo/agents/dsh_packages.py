"""Does every DSH profile carry the packages pepo's hook row needs? (contracts v2.15)

DSH imports the hooks executor from each profile's own node_modules, so a profile without it, or
with a copy made for another DSH version, sends pepo no events while `pepo agent hooks` would
still say "installed". orca checks the profiles and says which ones cannot load the row
(tmp/orca/src/main/dsh/dsh-hook-packages.ts:16-248); this is that check, read only.

The version rules are DSH's plugin loader's: npm semver ranges with prereleases included. Only
what a package.json range can say is implemented here (comparators, ^ and ~, x-ranges, hyphen
ranges, `||`); a range this cannot read counts as compatible, as an invalid range does in orca
(dsh-hook-packages.ts:40-50).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

MAX_PROFILES = 64  # dsh-hook-packages.ts:16-18
MAX_DIR_ENTRIES = 256
MAX_MANIFEST_BYTES = 256 * 1024
EXECUTOR = "@deepseek-ai/dsh-hooks-claude-code"
# the engine ships every executor peer except the hook protocol: a profile must carry both
HOOK_PACKAGES = (EXECUTOR, "@deepseek-ai/dsh-hook-protocol")
ENGINE_PEERS = ("@deepseek-ai/dsh-agent", "@deepseek-ai/dsh-llm", "@deepseek-ai/dsh-session")

Version = tuple[int, int, int, tuple[Any, ...]]
_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_PARTIAL = re.compile(
    r"^v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?(?:-([0-9A-Za-z.-]+))?(?:\+\S+)?$"
)


def parse_version(text: str) -> Version | None:
    m = _VERSION.match(text.strip())
    if not m:
        return None
    pre: tuple[Any, ...] = ()
    if m.group(4):
        pre = tuple(int(p) if p.isdigit() else p for p in m.group(4).split("."))
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), pre


def _key(v: Version) -> tuple[Any, ...]:
    # a release sorts after its prereleases; numeric identifiers sort before words
    pre = tuple((0, p, "") if isinstance(p, int) else (1, 0, p) for p in v[3])
    return (v[0], v[1], v[2], 0 if v[3] else 1, pre)


def _bounds(part: str) -> tuple[Version | None, Version | None] | None:
    """A partial version as [low, high): `1` is 1.0.0 to 2.0.0, `1.2` is 1.2.0 to 1.3.0, a full
    one has no upper bound of its own, `*` has neither."""
    m = _PARTIAL.match(part)
    if not m:
        return None
    nums = [None if g is None or g in "xX*" else int(g) for g in m.group(1, 2, 3)]
    pre: tuple[Any, ...] = ()
    if m.group(4) and None not in nums:
        pre = tuple(int(p) if p.isdigit() else p for p in m.group(4).split("."))
    major, minor, patch = nums
    if major is None:
        return None, None
    if minor is None:
        return (major, 0, 0, ()), (major + 1, 0, 0, (0,))
    if patch is None:
        return (major, minor, 0, ()), (major, minor + 1, 0, (0,))
    return (major, minor, patch, pre), None


def _comparators(clause: str) -> list[tuple[str, Version]] | None:
    """One AND-clause as (operator, version) pairs; None when it cannot be read."""
    hyphen = re.match(r"^\s*(\S+)\s+-\s+(\S+)\s*$", clause)
    if hyphen:
        low, high = _bounds(hyphen.group(1)), _bounds(hyphen.group(2))
        if low is None or high is None or low[0] is None:
            return None
        out = [(">=", low[0])]
        if high[1] is not None:
            out.append(("<", high[1]))
        elif high[0] is not None:
            out.append(("<=", high[0]))
        return out
    out: list[tuple[str, Version]] = []
    for token in re.sub(r"(>=|<=|>|<|=|\^|~>?)\s+", r"\1", clause).split():
        m = re.match(r"^(>=|<=|>|<|=|\^|~>?|)(.+)$", token)
        if not m:
            return None
        op, bounds = m.group(1), _bounds(m.group(2))
        if bounds is None:
            return None
        low, high = bounds
        if low is None:  # `*`
            continue
        if op in ("^",):
            major, minor, patch, _pre = low
            if high is not None:  # ^1 or ^1.2: the partial's own range, capped by the major
                top: Version = (major + 1, 0, 0, (0,)) if major or high[1] else high
                out += [(">=", low), ("<", top)]
            elif major > 0:
                out += [(">=", low), ("<", (major + 1, 0, 0, (0,)))]
            elif minor > 0:
                out += [(">=", low), ("<", (0, minor + 1, 0, (0,)))]
            else:
                out += [(">=", low), ("<", (0, 0, patch + 1, (0,)))]
        elif op.startswith("~"):
            top = high if high is not None else (low[0], low[1] + 1, 0, (0,))
            out += [(">=", low), ("<", top)]
        elif op in ("", "="):
            out += [(">=", low), ("<", high)] if high is not None else [("=", low)]
        elif op == ">":
            out.append((">=", high) if high is not None else (">", low))
        elif op == "<=":
            out.append(("<", high) if high is not None else ("<=", low))
        elif op == "<":
            # with prereleases included, `<3.0.0` stops before 3.0.0's own prereleases
            out.append(("<", low if low[3] else (low[0], low[1], low[2], (0,))))
        else:  # >=
            out.append((op, low))
    return out


def satisfies(version: str, range_text: str) -> bool:
    """isDshVersionCompatibleWithRange (dsh-hook-packages.ts:40-50): prereleases included, and
    anything unreadable counts as compatible."""
    wanted = range_text.strip()
    if not wanted or wanted in ("*", "workspace:*"):
        return True
    v = parse_version(version)
    if v is None:
        return True
    clauses = [_comparators(c) for c in wanted.split("||")]
    if any(c is None for c in clauses):
        return True
    have = _key(v)
    for clause in clauses:
        ok = True
        for op, bound in clause or []:
            other = _key(bound)
            ok = (
                ok
                and {
                    ">=": have >= other,
                    ">": have > other,
                    "<=": have <= other,
                    "<": have < other,
                    "=": have == other,
                }[op]
            )
        if ok:
            return True
    return False


def _manifest(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def engine_version(profile: dict[str, Any], agent: dict[str, Any] | None) -> str | None:
    """resolveProfileEngineVersion (dsh-hook-packages.ts:100-120): the installed dsh-agent, else
    what the profile pins."""
    version = (agent or {}).get("version")
    if isinstance(version, str) and version.strip():
        return version.strip()
    deps = _record(profile.get("dependencies"))
    for pkg in ENGINE_PEERS:
        spec = deps.get(pkg)
        if isinstance(spec, str):
            cleaned = re.sub(r"^[~^=]", "", spec).strip()
            if parse_version(cleaned):
                return cleaned
    return None


def incompatible(pkg: str, manifest: dict[str, Any], engine: str | None) -> str | None:
    """describeIncompatibleDshHookPackage (dsh-hook-packages.ts:123-153)."""
    if not engine:
        return None
    version = manifest.get("version")
    version = version.strip() if isinstance(version, str) else ""
    if version and version == engine:
        return None
    wants = _record(manifest.get("engines")).get("dsh")
    if isinstance(wants, str) and not satisfies(engine, wants):
        return f"{pkg}@{version or '?'} (requires dsh {wants}, profile runs {engine})"
    peers = _record(manifest.get("peerDependencies"))
    for peer in ENGINE_PEERS:
        wanted = peers.get(peer)
        if isinstance(wanted, str) and not satisfies(engine, wanted):
            return f"{pkg}@{version or '?'} (requires {peer} {wanted}, profile runs {engine})"
    return None


def describe_missing(dsh_home: Path) -> str | None:
    """describeDshProfilesMissingHookPackages (dsh-hook-packages.ts:179-248): None when every
    profile can load the row, or when DSH has made no profile yet."""
    profiles = dsh_home / "profiles"
    try:
        entries = sorted(os.scandir(profiles), key=lambda e: e.name)
    except FileNotFoundError:
        return None
    except OSError:
        return f"Could not read the DSH profiles directory {profiles}"
    broken: list[tuple[str, list[str], str | None]] = []
    checked = scanned = 0
    truncated = False
    for entry in entries:
        if scanned >= MAX_DIR_ENTRIES or checked >= MAX_PROFILES:
            truncated = True
            break
        scanned += 1
        if not (entry.is_dir() or entry.is_symlink()):
            continue
        folder = Path(entry.path)
        profile = _manifest(folder / "package.json")
        if profile is None:
            continue
        checked += 1
        modules = folder / "node_modules"
        engine = engine_version(profile, _manifest(modules / ENGINE_PEERS[0] / "package.json"))
        problems = []
        for pkg in HOOK_PACKAGES:
            manifest = _manifest(modules / pkg / "package.json")
            if manifest is None:
                problems.append(f"missing {pkg}")
                continue
            why = incompatible(pkg, manifest, engine)
            if why:
                problems.append(f"incompatible {why}")
        if problems:
            broken.append((str(folder), problems, engine))
    note = (
        f"Checked only the first {checked} DSH profile(s) in {profiles}; additional entries were"
        " not verified."
        if truncated
        else None
    )
    if not broken:
        return note
    listed = "; ".join(f"{folder} ({'; '.join(problems)})" for folder, problems, _e in broken)
    pin = next((e for _f, _p, e in broken if e), None) or "<dsh version>"
    install = " ".join(f"{pkg}@{pin}" for pkg in HOOK_PACKAGES)
    base = (
        "These DSH profiles cannot load pepo's hooks, so their sessions send no events to pepo:"
        f" {listed}. Run `pnpm add {install}` in each profile, then restart DSH."
    )
    return f"{base} {note}" if note else base

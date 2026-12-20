#!/usr/bin/env python3
"""Check a built wheel and source distribution against the source tree.

    uv build --out-dir dist
    python scripts/check_wheel.py dist

The wheel must carry every file under src/pepo (code, SQL migrations, i18n JSON, theme.tcss, the
bundled skills and bot templates) and nothing else: a data file that is missing from the wheel
only shows up on someone else's computer. Exit code 0 when everything matches, 1 with the list of
differences otherwise. Standard library only.
"""

from __future__ import annotations

import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JUNK_ENDINGS = (".pyc", ".pyo", ".DS_Store")


def source_files(root: Path = ROOT) -> set[str]:
    """Files under src/pepo as paths inside the wheel ("pepo/..."). Tracked files when this is a
    git checkout (so a stray local file is not expected in the wheel), else every file."""
    src = root / "src"
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "src/pepo"],
            cwd=root,
            capture_output=True,
            check=True,
        ).stdout.decode()
        names = [n for n in out.split("\0") if n and (root / n).is_file()]
    except (OSError, subprocess.CalledProcessError):
        names = [str(p.relative_to(root)) for p in (src / "pepo").rglob("*") if p.is_file()]
    files = {str(Path(n).relative_to("src")) for n in names}
    return {f for f in files if not is_junk(f)}


def is_junk(name: str) -> bool:
    return "__pycache__" in name or name.endswith(JUNK_ENDINGS) or Path(name).name == ".env"


def compare_wheel(wheel_names: list[str], expected: set[str], dist_info: str) -> list[str]:
    """Problems with a wheel's file list, as sentences. Empty when it is right."""
    problems: list[str] = []
    files = {n for n in wheel_names if not n.endswith("/")}
    code = {n for n in files if not n.startswith(dist_info + "/")}
    for n in sorted(expected - code):
        problems.append(f"missing from the wheel: {n}")
    for n in sorted(code - expected):
        problems.append(f"in the wheel but not in src/: {n}")
    for n in sorted(n for n in files if is_junk(n)):
        problems.append(f"junk in the wheel: {n}")
    for needed in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE"):
        if f"{dist_info}/{needed}" not in files:
            problems.append(f"missing from the wheel: {dist_info}/{needed}")
    return problems


def check_wheel(path: Path, project: dict) -> list[str]:
    name, version = project["name"], project["version"]
    dist_info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(path) as z:
        problems = compare_wheel(z.namelist(), source_files(), dist_info)
        if f"{dist_info}/METADATA" in z.namelist():
            meta = z.read(f"{dist_info}/METADATA").decode()
            for line in (f"Name: {name}", f"Version: {version}", "License-Expression: MIT"):
                if line not in meta:
                    problems.append(f"METADATA lacks '{line}'")
            if f"Requires-Python: {project['requires-python']}" not in meta:
                problems.append("METADATA Requires-Python differs from pyproject.toml")
            for dep in project["dependencies"]:
                # the build backend rewrites environment markers: compare the requirement itself
                requirement = dep.split(";")[0].strip()
                if f"Requires-Dist: {requirement}" not in meta:
                    problems.append(f"METADATA lacks the dependency {requirement}")
            if "Description-Content-Type: text/markdown" not in meta:
                problems.append("METADATA has no README (long description)")
        if f"{dist_info}/entry_points.txt" in z.namelist():
            entry = z.read(f"{dist_info}/entry_points.txt").decode()
            if "pepo = pepo.cli.main:main" not in entry:
                problems.append("the `pepo` console script is missing from entry_points.txt")
    if not path.name.endswith("-py3-none-any.whl"):
        problems.append(f"not a pure Python wheel: {path.name}")
    return problems


def check_sdist(path: Path, project: dict) -> list[str]:
    prefix = f"{project['name']}-{project['version']}/"
    with tarfile.open(path) as t:
        names = {m.name for m in t.getmembers() if m.isfile()}
    problems = [f"outside {prefix}: {n}" for n in sorted(names) if not n.startswith(prefix)]
    rel = {n[len(prefix) :] for n in names if n.startswith(prefix)}
    for needed in ("pyproject.toml", "README.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "PKG-INFO"):
        if needed not in rel:
            problems.append(f"missing from the sdist: {needed}")
    for n in sorted(f"src/{f}" for f in source_files()):
        if n not in rel:
            problems.append(f"missing from the sdist: {n}")
    if not any(n.startswith("tests/") for n in rel):
        problems.append("the sdist has no tests/")
    for n in sorted(n for n in rel if is_junk(n)):
        problems.append(f"junk in the sdist: {n}")
    return problems


def main(argv: list[str]) -> int:
    dist = Path(argv[1]) if len(argv) > 1 else ROOT / "dist"
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        print(f"expected one wheel and one sdist in {dist}, found {len(wheels)} and {len(sdists)}")
        return 1
    problems = check_wheel(wheels[0], project) + check_sdist(sdists[0], project)
    for p in problems:
        print(p)
    if problems:
        print(f"\n{len(problems)} problem(s)")
        return 1
    with zipfile.ZipFile(wheels[0]) as z:
        count = len([n for n in z.namelist() if not n.endswith("/")])
    print(f"ok: {wheels[0].name} ({count} files) and {sdists[0].name} match the source tree")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

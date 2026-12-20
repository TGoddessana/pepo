#!/usr/bin/env python3
"""Print one version's section of CHANGELOG.md, for the GitHub Release notes.

    python scripts/changelog_section.py 0.1.0

Exit code 1 when the changelog has no section for that version, so a release cannot go out
without its notes. Standard library only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def section(changelog: str, version: str) -> str | None:
    """The text under `## [version]` up to the next `## [` heading or the link list at the end."""
    lines = changelog.splitlines()
    start = next(
        (i for i, ln in enumerate(lines) if re.match(rf"## \[{re.escape(version)}\]", ln)), None
    )
    if start is None:
        return None
    out: list[str] = []
    for ln in lines[start + 1 :]:
        if ln.startswith("## [") or re.match(r"\[[^\]]+\]: https?://", ln):
            break
        out.append(ln)
    return "\n".join(out).strip() or None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: changelog_section.py X.Y.Z", file=sys.stderr)
        return 2
    version = argv[1].removeprefix("v")
    text = section((ROOT / "CHANGELOG.md").read_text(), version)
    if text is None:
        print(f"CHANGELOG.md has no section for {version}", file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

#!/usr/bin/env python3
"""Make README.md readable outside the repository (PyPI shows it as the project page).

    python scripts/pypi_readme.py v0.1.0            # rewrite README.md in place
    python scripts/pypi_readme.py v0.1.0 --check    # exit 1 if a relative link is left

In the repository the README points at files next to it (assets/banner.png, docs/INSTALL.md):
that works on GitHub for every branch, fork and private copy. On PyPI those paths lead nowhere,
and the source distribution has no assets folder. The release workflow runs this before the
build, so the uploaded page shows the pictures and links of exactly that tag. Standard library
only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "TGoddessana/pepo"
RAW = "https://raw.githubusercontent.com/{repo}/{ref}/{path}"
BLOB = "https://github.com/{repo}/blob/{ref}/{path}"
TREE = "https://github.com/{repo}/tree/{ref}/{path}"

# src="..." and href="..." in the HTML parts, ](...) in the Markdown parts
_ATTR = re.compile(r'\b(src|href)="([^"]+)"')
_LINK = re.compile(r"(!?)\[([^\]\n]*)\]\(([^)\s]+)\)")
_ABSOLUTE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|#)", re.I)


def absolute(target: str, ref: str, *, image: bool, repo: str = REPO) -> str:
    """`target` as a URL of the repository at `ref`. Pictures come from the raw host, files
    open on their GitHub page, folders in the tree view. Anchors and full URLs stay."""
    if _ABSOLUTE.match(target):
        return target
    path = target.removeprefix("./")
    if image:
        return RAW.format(repo=repo, ref=ref, path=path)
    kind = TREE if path.split("#", 1)[0].endswith("/") else BLOB
    return kind.format(repo=repo, ref=ref, path=path.rstrip("/") if kind is TREE else path)


def rewrite(text: str, ref: str, repo: str = REPO) -> str:
    def attr(m: re.Match[str]) -> str:
        name, target = m.group(1), m.group(2)
        return f'{name}="{absolute(target, ref, image=name == "src", repo=repo)}"'

    def link(m: re.Match[str]) -> str:
        bang, label, target = m.groups()
        return f"{bang}[{label}]({absolute(target, ref, image=bool(bang), repo=repo)})"

    return _LINK.sub(link, _ATTR.sub(attr, text))


def relative_links(text: str) -> list[str]:
    found = [m.group(2) for m in _ATTR.finditer(text)] + [m.group(3) for m in _LINK.finditer(text)]
    return [target for target in found if not _ABSOLUTE.match(target)]


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        print("usage: pypi_readme.py <tag or branch> [--check]", file=sys.stderr)
        return 2
    readme = ROOT / "README.md"
    text = readme.read_text(encoding="utf-8")
    if "--check" in argv:
        left = relative_links(text)
        for target in left:
            print(f"relative link: {target}", file=sys.stderr)
        return 1 if left else 0
    readme.write_text(rewrite(text, args[0]), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

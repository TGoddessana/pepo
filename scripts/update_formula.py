#!/usr/bin/env python3
"""Set the release URL and checksum in the Homebrew formula.

    python scripts/update_formula.py dist/pepo-0.1.0.tar.gz            # prints the formula
    python scripts/update_formula.py dist/pepo-0.1.0.tar.gz -o pepo.rb # writes it

The version comes from the archive's name, the checksum from its bytes. The release workflow runs
this and attaches the result to the GitHub Release; copy it into the tap as Formula/pepo.rb
(docs/RELEASING.md). Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORMULA = ROOT / "packaging" / "homebrew" / "pepo.rb"
REPO = "TGoddessana/pepo"


def render(formula: str, version: str, sha256: str) -> str:
    """The formula text with its `url` and `sha256` lines pointing at this release."""
    url = f"https://github.com/{REPO}/releases/download/v{version}/pepo-{version}.tar.gz"
    out, n_url = re.subn(r'^  url "[^"]*"$', f'  url "{url}"', formula, flags=re.M)
    out, n_sha = re.subn(r'^  sha256 "[0-9a-f]{64}"$', f'  sha256 "{sha256}"', out, flags=re.M)
    if n_url != 1 or n_sha != 1:
        raise ValueError("the formula must have exactly one `url` line and one `sha256` line")
    return out


def version_of(archive: Path) -> str:
    m = re.fullmatch(r"pepo-(\d+\.\d+\.\d+(?:[a-z0-9.+-]*)?)\.tar\.gz", archive.name)
    if not m:
        raise ValueError(f"not a pepo source archive name: {archive.name}")
    return m.group(1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("archive", type=Path, help="the source distribution, dist/pepo-X.Y.Z.tar.gz")
    ap.add_argument("-o", "--output", type=Path, help="write here instead of printing")
    args = ap.parse_args(argv)
    try:
        version = version_of(args.archive)
        sha = hashlib.sha256(args.archive.read_bytes()).hexdigest()
        text = render(FORMULA.read_text(), version, sha)
    except (OSError, ValueError) as e:
        print(f"update_formula: {e}", file=sys.stderr)
        return 1
    if args.output:
        args.output.write_text(text)
        print(f"{args.output}: pepo {version}, sha256 {sha}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

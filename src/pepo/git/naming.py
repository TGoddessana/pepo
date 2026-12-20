"""Worktree and branch name rules, ported from orca.

orca: tmp/orca/src/main/ipc/worktrees/paths/worktree-name-sanitization.ts:15-78
Differences: no emoji-to-shortcode table (an emoji becomes '-', an all-emoji name becomes
'workspace' as in orca), no Windows device-name escaping (pepo runs on macOS and Linux only).
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

# orca: tmp/orca/src/main/workspaces/creation/worktree-create-candidates.ts:3
MAX_SUFFIX_ATTEMPTS = 100

_KEEP_PUNCT = "._-"


def _is_mark(ch: str) -> bool:
    return unicodedata.category(ch).startswith("M")


def _keep(ch: str) -> bool:
    return ch in _KEEP_PUNCT or unicodedata.category(ch)[0] in ("L", "M", "N")


def _sanitize_segment(text: str) -> str:
    # orca: worktree-name-sanitization.ts:15-26. NFC so macOS and Linux git store the same bytes.
    text = unicodedata.normalize("NFC", text).strip()
    out: list[str] = []
    for ch in text:
        if _keep(ch):
            out.append(ch)
        elif not out or out[-1] != "-":
            out.append("-")
    s = "".join(out)
    # A mark at the start or right after a separator has no letter to belong to.
    cleaned: list[str] = []
    for ch in s:
        if _is_mark(ch) and (not cleaned or cleaned[-1] in _KEEP_PUNCT):
            continue
        cleaned.append(ch)
    return re.sub(r"-+", "-", "".join(cleaned))


def _finish_segment(segment: str) -> str:
    # orca: worktree-name-sanitization.ts:29-37. Git rejects `..` and edge dots in a ref.
    segment = re.sub(r"\.{2,}", ".", segment)
    return re.sub(r"^[.-]+|[.-]+$", "", segment)


def _has_emoji(text: str) -> bool:
    return any(unicodedata.category(ch) == "So" for ch in text)


def sanitize_worktree_name(text: str) -> str:
    """One path segment: letters, digits (any script), '.', '_', '-'. Raises ValueError if empty.

    orca: worktree-name-sanitization.ts:61-78
    """
    s = _finish_segment(_sanitize_segment(text))
    if not s and _has_emoji(text):
        return "workspace"
    if not s or s in (".", ".."):
        raise ValueError(f"invalid worktree name: {text!r}")
    return s


def sanitize_branch_name(text: str) -> str:
    """Like the worktree name, but '/' separated segments are kept.

    orca: worktree-name-sanitization.ts:49-59, plus the `.lock` rewrite from
    tmp/orca/src/main/ipc/worktrees/creation/worktree-branch-name.ts:33-37.
    """
    parts = [_finish_segment(_sanitize_segment(seg)) for seg in text.split("/")]
    s = "/".join(p for p in parts if p)
    if not s:
        s = sanitize_worktree_name(text)
    return "/".join(re.sub(r"-?\.lock$", "-lock", seg) for seg in s.split("/"))


def candidate(value: str, suffix: int) -> str:
    """`name`, `name-2`, `name-3` ... orca: worktree-create-candidates.ts:5-7"""
    return value if suffix == 1 else f"{value}-{suffix}"


def project_slug(name: str) -> str:
    """Folder name for a project under PepoPaths.workspaces ("acme/web" -> "acme-web")."""
    base = name.strip().removesuffix(".git").replace("/", "-")
    try:
        return sanitize_worktree_name(base)
    except ValueError:
        return "project"


def ensure_within(target: Path, root: Path) -> Path:
    """orca: tmp/orca/src/main/ipc/worktrees/paths/worktree-logic.ts:24-34"""
    t = target.resolve()
    r = root.resolve()
    if t != r and r not in t.parents:
        raise ValueError(f"invalid worktree path: {target}")
    return t

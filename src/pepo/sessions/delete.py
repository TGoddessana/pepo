"""Deleting a past session, as orca's Session History does (tmp/orca/src/main/ai-vault/deletion/).

Which agents: orca's list (tmp/orca/src/shared/ai-vault/contracts/ai-vault-session-deletion.ts:
17-39). A session kept as files is removed as files; Codex and OpenCode 2 are asked to delete
their own session through their CLI, because only they know what else belongs to it.

What is removed for a file session (session-delete-target.ts:113-150):
- Rovo Dev, Cline and the legacy Grok CLI: the session's own folder;
- Claude: the transcript, its <session>/ folder (subagent transcripts) and its session-env folder;
- Antigravity: the conversation folder and its companion files beside brain/;
- the others: the session file.

Safety, the same checks orca makes before it removes anything:
- the path must be a session pepo.sessions.sources would discover, inside that agent's folders
  ("path-outside-known-roots", "undiscoverable-path"), also after links are resolved;
- each thing to remove must be the kind expected, a file or a folder ("unexpected-target-kind");
- a session an agent pepo runs is working in is refused ("session-in-use").

The files go to the Trash (orca: "Desktop moves to Trash"), so a delete can be undone from
there. PEPO_TRASH names the folder (tests); on Linux a .trashinfo records where each came from.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from . import more_transcripts as mt
from . import sources
from . import sqlite_transcripts as sq

# ai-vault-session-deletion.ts:17-32
FILE_AGENTS = frozenset(
    {
        "antigravity",
        "gemini",
        "copilot",
        "cursor",
        "devin",
        "openclaw",
        "droid",
        "pi",
        "omp",
        "claude",
        "codebuddy",
        "rovo",
        "grok",
        "cline",
    }
)
CLI_AGENTS = frozenset({"codex", "opencode2"})
DELETABLE = FILE_AGENTS | CLI_AGENTS
WHOLE_FOLDER = frozenset({"rovo", "grok", "cline"})  # session-delete-target.ts:25-29
# session-delete-target.ts:31-40
ANTIGRAVITY_COMPANIONS = (
    ("conversations", ".db"),
    ("conversations", ".db-wal"),
    ("conversations", ".db-shm"),
    ("conversations", ".db-journal"),
    ("conversations", ".pb"),
    ("conversations", ".meta"),
    ("annotations", ".pbtxt"),
    ("presence", ".lock"),
)
# session-delete-command.ts:22-25: nothing that could be read as a flag or a path
CODEX_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
OPENCODE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
CLI_TIMEOUT_S = 30
REASONS = {
    "invalid-path": "This session's path is not one pepo can delete.",
    "unsupported-agent": "pepo cannot delete this agent's sessions. Delete it in the agent.",
    "synthetic-path": "This session is a row in the agent's database. Delete it in the agent.",
    "path-outside-known-roots": "This session is not in a folder the agent keeps sessions in.",
    "session-in-use": "An agent is working in this session. Stop it, then delete the session.",
    "undiscoverable-path": "This file is not a session pepo lists.",
    "no-session-directory": "This session has no folder of its own to delete.",
    "unexpected-target-kind": "Something at this session's path is not what a session is.",
}


@dataclass(frozen=True)
class Removal:
    path: str
    kind: str  # "file" | "directory"
    roots: tuple[str, ...]


@dataclass
class Outcome:
    outcome: str  # deleted | rejected | failed
    reason: str | None = None
    message: str | None = None
    removed: tuple[str, ...] = ()
    trashed: bool = False


def _inside(root: str, path: str) -> bool:
    root = root.rstrip("/")
    return path == root or path.startswith(root + "/")


def _rejected(reason: str) -> Outcome:
    return Outcome("rejected", reason, REASONS[reason])


def plan(ctx: sources.Ctx, agent: str, path: str, session_id: str | None = None):
    """The things to remove for one file session, or the reason it is refused
    (validateAiVaultSessionDeleteTarget: session-delete-target.ts:51-111)."""
    path = (path or "").strip()
    if not path:
        return _rejected("invalid-path")
    if agent not in FILE_AGENTS:
        return _rejected("unsupported-agent")
    if sq.SEP in path:
        return _rejected("synthetic-path")
    resolved = os.path.abspath(path)
    roots = [os.path.abspath(str(r)) for r in sources.roots_of(ctx, agent) if str(r).strip()]
    matched = next((r for r in roots if _inside(r, resolved)), None)
    if matched is None:
        return _rejected("path-outside-known-roots")
    listed = {os.path.abspath(c.path) for c in sources.discover(ctx, [agent])[agent]}
    if agent == "omp":  # the Pi walk can hold OMP transcripts
        listed |= {os.path.abspath(c.path) for c in sources.discover(ctx, ["pi"])["pi"]}
    if agent == "antigravity":
        conversation = mt.antigravity_conversation_dir(resolved)
        if conversation is None or os.path.dirname(conversation) != matched:
            return _rejected("no-session-directory")
        cid = os.path.basename(conversation)
        if session_id is not None and session_id.strip() != cid:
            return _rejected("invalid-path")
        if not any(mt.antigravity_conversation_dir(p) == conversation for p in listed):
            return _rejected("undiscoverable-path")
        home = os.path.dirname(matched)
        removals = []
        if os.path.basename(matched).lower() == "brain" and home != os.path.dirname(home):
            removals = [
                Removal(os.path.join(home, folder, cid + suffix), "file", (home,))
                for folder, suffix in ANTIGRAVITY_COMPANIONS
            ]
        return [*removals, Removal(conversation, "directory", (matched,))]
    if resolved not in listed:
        return _rejected("undiscoverable-path")
    legacy_grok = agent == "grok" and os.path.basename(resolved) == "summary.json"
    if agent in WHOLE_FOLDER and (agent != "grok" or legacy_grok):
        folder = os.path.dirname(resolved)
        if folder == matched or not _inside(matched, folder):
            return _rejected("no-session-directory")
        return [Removal(folder, "directory", (matched,))]
    if agent == "claude":
        sid = os.path.splitext(os.path.basename(resolved))[0]
        if not sid or sid in (".", ".."):
            return _rejected("no-session-directory")
        env_root = os.path.join(os.path.dirname(matched), "session-env")
        return [
            Removal(os.path.join(os.path.dirname(resolved), sid), "directory", tuple(roots)),
            Removal(os.path.join(env_root, sid), "directory", (env_root,)),
            Removal(resolved, "file", tuple(roots)),
        ]
    return [Removal(resolved, "file", tuple(roots))]


def inspect(removal: Removal) -> str:
    """ "missing", "ready", or the reason this one is refused (inspectLocalRemoval:
    session-delete.ts:139-190): the right kind of thing, and still inside its folder once links
    are resolved."""
    try:
        st = os.lstat(removal.path)
    except FileNotFoundError:
        return "missing"
    except NotADirectoryError:
        return "unexpected-target-kind"
    import stat as stat_

    is_kind = stat_.S_ISREG(st.st_mode) if removal.kind == "file" else stat_.S_ISDIR(st.st_mode)
    if not is_kind:
        return "unexpected-target-kind"
    real = os.path.realpath(removal.path)
    if real != removal.path:
        ok = False
        for root in removal.roots:
            real_root = os.path.realpath(root)
            if _inside(real_root, real) and (removal.kind != "directory" or real != real_root):
                ok = True
                break
        if not ok:
            return "path-outside-known-roots"
    return "ready"


def trash_dir() -> tuple[Path, Path | None]:
    from pepo.workspace.local_extra import trash_root

    return trash_root()


def move_to_trash(path: str) -> str:
    """Move one file or folder to the Trash under a free name; returns where it went."""
    files, info = trash_dir()
    files.mkdir(parents=True, exist_ok=True)
    name = os.path.basename(path.rstrip("/")) or "session"
    target = files / name
    n = 2
    while target.exists() or target.is_symlink():
        target = files / f"{name} {n}"
        n += 1
    shutil.move(path, str(target))
    if info is not None:
        info.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        (info / (target.name + ".trashinfo")).write_text(
            f"[Trash Info]\nPath={quote(path)}\nDeletionDate={stamp}\n", encoding="utf-8"
        )
    return str(target)


def delete_files(ctx: sources.Ctx, agent: str, path: str, session_id: str | None) -> Outcome:
    planned = plan(ctx, agent, path, session_id)
    if isinstance(planned, Outcome):
        return planned
    ready: list[Removal] = []
    for removal in planned:
        state = inspect(removal)
        if state == "missing":
            continue
        if state != "ready":
            return _rejected(state)
        ready.append(removal)
    removed: list[str] = []
    try:
        for removal in ready:
            try:
                move_to_trash(removal.path)
            except FileNotFoundError:
                continue
            removed.append(removal.path)
    except OSError as e:
        return Outcome("failed", None, f"{type(e).__name__}: {e.strerror or e}", tuple(removed))
    return Outcome("deleted", removed=tuple(removed), trashed=True)


def cli_delete_argv(agent: str, session_id: str) -> list[str]:
    """deleteArgs (session-delete-command.ts:215-223)."""
    if agent == "codex":
        return ["--no-daemon", "delete", "--force", session_id]
    return ["session", "delete", session_id]


async def delete_with_cli(
    ctx: sources.Ctx, agent: str, path: str, session_id: str, command: str
) -> Outcome:
    """Codex: `codex --no-daemon delete --force <id>` in the home that owns the rollout
    (codex-session-delete.ts:28-66). OpenCode 2: `opencode session delete <id>` pointed at the
    row's database (opencode-session-delete.ts:20-52)."""
    env = dict(os.environ)
    if agent == "codex":
        name = os.path.basename(path)
        if not (name.startswith("rollout-") and name.endswith((".jsonl", ".jsonl.zst"))):
            return _rejected("invalid-path")
        if not CODEX_ID.match(session_id):
            return _rejected("invalid-path")
        resolved = os.path.abspath(path)
        owner = next(
            (
                h
                for h in ctx.codex_homes
                if any(_inside(str(h / d), resolved) for d in ("sessions", "archived_sessions"))
                or any(
                    _inside(os.path.realpath(h / d), os.path.realpath(resolved))
                    for d in ("sessions", "archived_sessions")
                )
            ),
            None,
        )
        if owner is None:
            return _rejected("path-outside-known-roots")
        env["CODEX_HOME"] = str(owner)
    else:
        found = sq.split(path, "opencode2")
        if found is None or not OPENCODE_ID.match(session_id) or found[1] != session_id:
            return _rejected("invalid-path")
        db = os.path.abspath(found[0])
        if db not in {os.path.abspath(p) for p in sources.opencode_databases(ctx)}:
            return _rejected("path-outside-known-roots")
        env["OPENCODE_DB"] = db
    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            *cli_delete_argv(agent, session_id),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as e:
        return Outcome("failed", None, f"could not run {command}: {e.strerror or e}")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), CLI_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        return Outcome("failed", None, "Session delete command timed out.")
    text = (out or b"")[-65536:].decode("utf-8", "replace")
    if proc.returncode == 0:
        return Outcome("deleted", removed=(path,))
    # classifySessionDeleteResult (session-delete-command.ts:225-250): already gone is deleted
    if "No active or archived session found matching" in text or "Session not found" in text:
        return Outcome("deleted", removed=(path,))
    last = text.strip().splitlines()[-1][:300] if text.strip() else f"exit {proc.returncode}"
    return Outcome("failed", None, last)

"""How a chat's standing instructions reach each ACP agent (contracts v2.14, docs/10-p5.html
section 2). ACP has no system prompt, so every agent has its own place for one, and orca delivers
each agent's its own way (tmp/orca/src/main/acp/launch/acp-instructions.ts:85-282, cited per row).
v2.12 put the text in front of the first message for every agent; that is now only the fallback
for a delivery that cannot be made (an inline config pepo cannot read, an agy that does not take
session metadata).

Two kinds, as in orca (givenEachStart / keptWithSession, :85-93):
- each start: the agent rebuilds its prompt whenever its process starts, so every start passes it;
- kept: the agent keeps it with the session, so only a new session passes it.

Where the text goes:
- session metadata on session/new: Grok `rules`, Kiro `kiro.steering`, Antigravity
  `antigravity.systemPrompt.append` (only when its initialize answer says it takes one);
- a file named on the command line: OMP and Auggie `--append-system-prompt=<file>`, Droid and Qoder
  CN `--append-system-prompt-file <file>`, DSH a `--patch` that mounts a prompt section;
- the environment: OpenCode 1.x, Kilo and MiMo an inline config that lists the file under
  `instructions`; OpenCode 2 a config folder whose AGENTS.md ends with the text; Copilot a folder in
  COPILOT_CUSTOM_INSTRUCTIONS_DIRS;
- a file in the chat's folder that only this agent reads: Hermes `.hermes.md`, Kimi
  `.kimi-code/AGENTS.md`, Goose `.goosehints`, Gemini `GEMINI.md`, Qwen `QWEN.md`, Cline
  `.cline/rules/pepo.md`, Devin `AGENTS.local.md`, CodeBuddy `CODEBUDDY.local.md`. pepo's own file
  starts with a line saying so and is replaced whole; a file the person wrote keeps their text and
  gets pepo's part between markers (acp-folder-context-file.ts:19-47). A symlink is left alone;
- Cursor: a rule file placed in the folder while the session opens and taken out again
  (tmp/orca/src/main/cursor/cursor-opening-rule.ts:70-110).

pepo's files live under $PEPO_HOME/acp-instructions/<chat>, readable by the owner only, and go
when the chat's process is released.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BLOCK_START = "<!-- pepo:begin -->"
BLOCK_END = "<!-- pepo:end -->"
_BLOCK_MARK = re.compile(r"^<!-- pepo:(begin|end) -->\r?$", re.MULTILINE)


def header(agent_name: str) -> str:
    return (
        f"<!-- pepo writes this file for {agent_name} chats in this folder; edits are replaced. -->"
    )


@dataclass
class Delivery:
    """What one start adds. `fallback` True: nothing could be delivered, the text goes ahead of
    the first message as before."""

    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    session_meta: dict[str, Any] | None = None  # `_meta` of session/new
    # whether the agent takes session_meta, read from its initialize answer; None: it does
    takes_meta: Callable[[dict[str, Any]], bool] | None = None
    around_open: Callable[[], Callable[[], None]] | None = None  # place, returns what removes
    release: Callable[[], None] | None = None
    fallback: bool = False


@dataclass(frozen=True)
class Context:
    agent: str
    text: str
    cwd: str
    env: dict[str, str]
    home: Path  # $PEPO_HOME
    key: str  # the chat this start belongs to
    version: str | None = None
    fresh: bool = True  # a new session, not a reopened one

    @property
    def folder(self) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", self.key) or "chat"
        return self.home / "acp-instructions" / safe

    def file(self) -> str:
        """The text as a file of pepo's own (writeAcpInstructionsFile, :301-313)."""
        path = self.folder / "instructions.md"
        _write_private(path, self.text)
        return str(path)

    def release(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------- folder files


def _block_range(existing: str) -> tuple[int, int] | None:
    """acp-folder-context-file.ts:36-45: only markers alone on their lines, and the last begin
    that an end follows, so a stray marker the person wrote cannot swallow their text."""
    marks = list(_BLOCK_MARK.finditer(existing))
    for i in range(len(marks) - 2, -1, -1):
        if marks[i].group(1) == "begin" and marks[i + 1].group(1) == "end":
            return marks[i].start(), marks[i + 1].end()
    return None


def with_text(existing: str | None, raw: str, agent_name: str) -> str:
    """acp-folder-context-file.ts:21-34 (withOrcaText)."""
    text = re.sub(r"<!--\s*pepo:(begin|end)\s*-->", "", raw)
    if existing is None or existing.startswith(header(agent_name)):
        return f"{header(agent_name)}\n\n{text}\n"
    block = f"{BLOCK_START}\n{text}\n{BLOCK_END}"
    span = _block_range(existing)
    if span:
        return existing[: span[0]] + block + existing[span[1] :]
    return f"{existing.rstrip()}\n\n{block}\n"


def without_text(existing: str, agent_name: str) -> str | None:
    """acp-folder-context-file.ts:104-124: None deletes the file (it was pepo's own)."""
    if existing.startswith(header(agent_name)):
        return None
    span = _block_range(existing)
    if not span:
        return existing
    start, end = span
    if existing[end : end + 1] == "\n":
        end += 1
    if existing[:start].endswith("\n\n") and (end == len(existing) or existing[end] == "\n"):
        start -= 1
    return existing[:start] + existing[end:]


def write_folder_file(cwd: str, rel: str, agent_name: str, text: str) -> bool:
    """acp-folder-context-file.ts:51-78. False when nothing was written: a linked folder on the
    way, a symlink, or a file that is not UTF-8 stays the person's."""
    root = Path(os.path.realpath(cwd))
    target = root / rel
    at = root
    for part in Path(rel).parent.parts:
        at = at / part
        if at.is_symlink():
            return False
    if target.is_symlink():
        return False
    try:
        existing = target.read_text(encoding="utf-8") if target.exists() else None
    except (OSError, UnicodeDecodeError):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_private(target, with_text(existing, text, agent_name))
    return True


def remove_folder_file(cwd: str, rel: str, agent_name: str) -> None:
    """acp-folder-context-file.ts:83-99."""
    target = Path(os.path.realpath(cwd)) / rel
    if target.is_symlink() or not target.is_file():
        return
    try:
        existing = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    left = without_text(existing, agent_name)
    if left is None:
        target.unlink(missing_ok=True)
    elif left != existing:
        _write_private(target, left)


# agent -> (file in the chat's folder, the name in the file's first line, kept with the session,
# extra environment). acp-instructions.ts:196-252.
FOLDER_FILES: dict[str, tuple[str, str, bool, dict[str, str]]] = {
    "hermes": (".hermes.md", "Hermes", True, {}),
    "kimi": (os.path.join(".kimi-code", "AGENTS.md"), "Kimi", True, {}),
    "goose": (".goosehints", "Goose", False, {}),
    # Gemini reads GEMINI.md only in a trusted folder, so the launch trusts it (:218-221)
    "gemini": ("GEMINI.md", "Gemini", False, {"GEMINI_CLI_TRUST_WORKSPACE": "true"}),
    "qwen-code": ("QWEN.md", "Qwen Code", False, {}),
    "cline": (os.path.join(".cline", "rules", "pepo.md"), "Cline", False, {}),
    "devin": ("AGENTS.local.md", "Devin", True, {}),
    "codebuddy": ("CODEBUDDY.local.md", "CodeBuddy", False, {}),
}


# ---------------------------------------------------------------------------- per agent


def _inline_config(variable: str, ctx: Context) -> Delivery:
    """OpenCode 1.x and its forks: the file joins the person's own inline `instructions`, never
    replacing them (opencode-inline-config.ts:20-30). An inline config pepo cannot read: fallback."""
    raw = ctx.env.get(variable) or os.environ.get(variable)
    try:
        config = json.loads(raw) if raw and raw.strip() else {}
    except ValueError:
        return Delivery(fallback=True)
    listed = config.get("instructions") if isinstance(config, dict) else None
    if not isinstance(config, dict) or (listed is not None and not isinstance(listed, list)):
        return Delivery(fallback=True)
    merged = {**config, "instructions": [*(listed or []), ctx.file()]}
    return Delivery(env={variable: json.dumps(merged)}, release=ctx.release)


def _opencode_config_dir(ctx: Context) -> Delivery:
    """OpenCode 2 ignores inline instructions: they follow the person's own global AGENTS.md in a
    config folder that links the rest of theirs (acp-instructions.ts:149-167)."""
    source = Path(
        ctx.env.get("OPENCODE_CONFIG_DIR")
        or os.environ.get("OPENCODE_CONFIG_DIR")
        or Path(
            ctx.env.get("XDG_CONFIG_HOME")
            or os.environ.get("XDG_CONFIG_HOME")
            or Path(ctx.env.get("HOME") or os.path.expanduser("~")) / ".config"
        )
        / "opencode"
    )
    folder = ctx.folder / "opencode-config"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True, mode=0o700)
    own = ""
    if source.is_dir():
        for entry in source.iterdir():
            if entry.name == "AGENTS.md":
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    own = entry.read_text(encoding="utf-8")
                continue
            os.symlink(entry, folder / entry.name)
    _write_private(folder / "AGENTS.md", (own.rstrip() + "\n\n" if own.strip() else "") + ctx.text)
    return Delivery(env={"OPENCODE_CONFIG_DIR": str(folder)}, release=ctx.release)


def _major(version: str | None) -> int | None:
    head = (version or "").strip().lstrip("vV").split(".")[0]
    return int(head) if head.isdigit() else None


def _copilot(ctx: Context) -> Delivery:
    """acp-instructions.ts:254-265: only an instructions file applies at once. The list is
    comma-separated, so a folder with a comma in its path would go unread: fallback."""
    folder = ctx.folder / "copilot"
    path = folder / ".github" / "instructions" / "pepo.instructions.md"
    _write_private(path, f'---\napplyTo: "**"\n---\n{ctx.text}\n')
    if "," in str(folder):
        return Delivery(fallback=True, release=ctx.release)
    inherited = (
        ctx.env.get("COPILOT_CUSTOM_INSTRUCTIONS_DIRS")
        or os.environ.get("COPILOT_CUSTOM_INSTRUCTIONS_DIRS")
        or ""
    ).strip()
    dirs = f"{inherited},{folder}" if inherited else str(folder)
    return Delivery(env={"COPILOT_CUSTOM_INSTRUCTIONS_DIRS": dirs}, release=ctx.release)


def _dsh(ctx: Context) -> Delivery:
    """acp-instructions.ts:269-282: a per-launch Cordis patch mounts a system prompt section;
    `interpolate: false` keeps `{{...}}` in the text literal. No workspace file is touched."""
    folder = ctx.folder / "dsh"
    plugin = folder / "pepo-instructions.mjs"
    patch = folder / "pepo-instructions.patch.json"
    _write_private(
        plugin,
        "export const inject = ['systemPrompt']\nexport function apply(ctx) {\n"
        "  ctx.systemPrompt.section({ name: 'pepo-instructions', order: 900,"
        f" text: {json.dumps(ctx.text)}, interpolate: false }})\n}}\n",
    )
    _write_private(
        patch, json.dumps([{"insert": [{"id": "pepo-instructions", "name": str(plugin)}]}])
    )
    return Delivery(args=["--patch", str(patch)], release=ctx.release)


def _cursor(ctx: Context) -> Delivery:
    """cursor-opening-rule.ts:70-110: Cursor reads its folder's rules once per process, at its
    first session open, and keeps none with the session, so every open places the rule and takes
    it out again. The file is created exclusively and removed only if it is still pepo's bytes."""
    body = (
        "---\ndescription: pepo's standing instructions for this chat\nalwaysApply: true\n---\n"
        f"{ctx.text}\n"
    )

    def place() -> Callable[[], None]:
        cursor_dir = Path(ctx.cwd) / ".cursor"
        rules = cursor_dir / "rules"
        made = [d for d in (cursor_dir, rules) if not d.exists()]
        rules.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(body.encode()).hexdigest()[:16]
        path = rules / f"pepo-standing-instructions-{digest}-{uuid.uuid4().hex}.mdc"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)

        def remove() -> None:
            with contextlib.suppress(OSError):
                if path.read_text(encoding="utf-8") == body:
                    path.unlink()
            for folder in reversed(made):
                with contextlib.suppress(OSError):
                    folder.rmdir()

        return remove

    return Delivery(around_open=place)


def _agy_takes_prompt(init: dict[str, Any]) -> bool:
    """acp-instructions.ts:101-112 (antigravityTakesSystemPrompt)."""
    meta = (init.get("agentCapabilities") or {}).get("_meta") or {}
    try:
        return meta["antigravity"]["systemPrompt"]["append"] is True
    except (KeyError, TypeError):
        return False


# agents whose instructions are kept with the session: a reopened one is not given them again
KEPT = frozenset({"grok", "antigravity", "kiro", "hermes", "kimi", "devin"})


def deliver(ctx: Context) -> Delivery:
    """The delivery for one start of `ctx.agent`. Delivery(fallback=True) when this agent has no
    place for instructions that pepo could fill here; Delivery() when a reopened session already
    has them."""
    agent = ctx.agent
    if agent in KEPT and not ctx.fresh:
        return Delivery()
    if agent == "grok":  # :97-99
        return Delivery(session_meta={"rules": ctx.text})
    if agent == "kiro":  # :176-178
        steering = [{"name": "pepo", "inclusion": "always", "content": ctx.text}]
        return Delivery(session_meta={"kiro": {"steering": steering}})
    if agent == "antigravity":  # :114-126
        # agy also reads the folder's GEMINI.md, where a chat that ran on Gemini before left
        # pepo's copy of these instructions
        with contextlib.suppress(OSError):
            remove_folder_file(ctx.cwd, "GEMINI.md", "Gemini")
        return Delivery(
            session_meta={"antigravity": {"systemPrompt": {"append": ctx.text}}},
            takes_meta=_agy_takes_prompt,
        )
    if agent in ("omp", "aug"):  # :171-173
        return Delivery(args=[f"--append-system-prompt={ctx.file()}"], release=ctx.release)
    if agent in ("droid", "qoder-cn"):  # :181-185
        return Delivery(args=["--append-system-prompt-file", ctx.file()], release=ctx.release)
    if agent == "opencode2" or (agent == "opencode" and (_major(ctx.version) or 1) >= 2):
        return _opencode_config_dir(ctx)
    if agent == "opencode":  # :138
        return _inline_config("OPENCODE_CONFIG_CONTENT", ctx)
    if agent == "kilo":  # :140-142
        return _inline_config("KILO_CONFIG_CONTENT", ctx)
    if agent == "mimo-code":  # :143-145
        return _inline_config("MIMOCODE_CONFIG_CONTENT", ctx)
    if agent == "copilot":
        return _copilot(ctx)
    if agent == "dsh":
        return _dsh(ctx)
    if agent == "cursor":
        return _cursor(ctx)
    if agent in FOLDER_FILES:
        rel, name, _kept, env = FOLDER_FILES[agent]
        if not write_folder_file(ctx.cwd, rel, name, ctx.text):
            return Delivery(fallback=True)
        return Delivery(env=dict(env))
    return Delivery(fallback=True)


def remove(agent: str, cwd: str) -> None:
    """Take pepo's text back out of the chat's folder (a chat that is deleted)."""
    if agent in FOLDER_FILES:
        rel, name, _kept, _env = FOLDER_FILES[agent]
        with contextlib.suppress(OSError):
            remove_folder_file(cwd, rel, name)

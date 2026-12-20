"""A bot's home folder: what it is (SOUL.md), what it remembers (MEMORY.md, memory/) and the files
that point its agent at both. Layout as orca's, so an orca bot folder can be copied over:

    <PEPO_HOME>/bots/<folder>/
        SOUL.md        the owner's: identity and purpose (seeded once, never overwritten)
        MEMORY.md      the owner's and the bot's: one line per fact (seeded once)
        memory/        longer notes, memory/<topic>.md
        AGENTS.md      pepo's: rewritten whenever it differs
        CLAUDE.md      pepo's: "@AGENTS.md"
        bot.json       pepo's: a copy of the record (id, name, agent, members)

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md):
  tmp/orca/src/main/bots/bot-home.ts:139-251, tmp/orca/src/shared/bots/bot-folder-name.ts,
  tmp/orca/src/shared/bot-soul.ts:3-5, tmp/orca/src/shared/bot-memory-lines.ts:24-25.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
from pathlib import Path

from pepo.contracts.models import Bot

# orca: tmp/orca/src/shared/bots/bot-folder-name.ts:2
_WINDOWS_RESERVED_NAME = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$")

# orca: tmp/orca/src/shared/bot-memory-lines.ts:24
BOT_MEMORY_SEED_INTRO = "One line per fact, newest first. Longer notes go in memory/<topic>.md."
# orca: tmp/orca/src/main/bots/bot-home.ts:212
BOT_MEMORY_SEED = f"# Memory\n\n{BOT_MEMORY_SEED_INTRO}\n"

# orca: tmp/orca/src/main/bots/bot-home.ts:153 (POSIX shells only: pepo runs on macOS and Linux)
BOT_SHELL_QUOTING = "write an apostrophe as `'\\''`"

GENERATED = ("AGENTS.md", "CLAUDE.md", "bot.json")
SEEDED = ("SOUL.md", "MEMORY.md")


class BotFolderNotOwned(Exception):
    """The folder's bot.json names another bot (orca: 'bot_folder_not_owned')."""


def folder_name(bot_name: str) -> str:
    """A folder name every supported filesystem accepts.
    # orca: tmp/orca/src/shared/bots/bot-folder-name.ts:5-18"""
    text = unicodedata.normalize("NFKD", bot_name).lower()
    # NFKD leaves an accent as a combining mark; drop it so it doesn't split the word.
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:40].rstrip("-")
    if not slug:
        return "bot"
    return f"{slug}-bot" if _WINDOWS_RESERVED_NAME.match(slug) else slug


def starter_soul(name: str) -> str:
    """# orca: tmp/orca/src/shared/bot-soul.ts:3-5"""
    return (
        f"# {name}\n\n"
        f"Describe {name} here: what it is for, how it talks, and what it must never do.\n"
    )


def reserve_folder(bots_root: Path, slug: str) -> str:
    """Reserve `<bots root>/<slug>` (else `<slug>-2`, ...): a fresh directory no other bot shares.
    # orca: tmp/orca/src/main/bots/bot-home-workspace.ts:69-90 (reserveDirectory)"""
    bots_root.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        name = slug if n == 1 else f"{slug}-{n}"
        try:
            (bots_root / name).mkdir()
            return name
        except FileExistsError:
            n += 1


def generated_files(bot: Bot) -> dict[str, str]:
    """pepo owns these and rewrites them whenever they differ.
    # orca: tmp/orca/src/main/bots/bot-home.ts:156-198"""
    agents_md = "\n".join(
        [
            f"# {bot.name}",
            "",
            f"You are {bot.name}, a bot that runs in pepo. This folder is your home.",
            "",
            "- SOUL.md says who you are and how you work. Change it only when your owner asks.",
            "- MEMORY.md is your memory: one line per fact, details in memory/<topic>.md.",
            "- Keep it current: date new lines, never store secrets.",
            "",
            "pepo writes this file, CLAUDE.md and bot.json; edits to them are replaced.",
            "",
        ]
    )
    record = {
        "id": bot.id,
        "name": bot.name,
        "agent": bot.agent,
        "members": [m.model_dump(mode="json", exclude_none=True) for m in bot.members],
    }
    return {
        "AGENTS.md": agents_md,
        "CLAUDE.md": "@AGENTS.md\n",
        "bot.json": json.dumps(record, indent=2, ensure_ascii=False) + "\n",
    }


def seeded_files(bot: Bot, soul: str | None = None) -> dict[str, str]:
    """The user's own; written only when missing, so a re-created bot keeps its soul and memory.
    # orca: tmp/orca/src/main/bots/bot-home.ts:200-210"""
    text = soul.strip() + "\n" if soul and soul.strip() else starter_soul(bot.name)
    return {"SOUL.md": text, "MEMORY.md": BOT_MEMORY_SEED}


def assert_owns_home(folder: Path, bot_id: str) -> None:
    """Refuse a home whose bot.json names another bot; a missing one is this bot's.
    # orca: tmp/orca/src/main/bots/bot-home.ts:235-251"""
    try:
        record = json.loads((folder / "bot.json").read_text())
    except (OSError, ValueError):
        return
    other = record.get("id") if isinstance(record, dict) else None
    if isinstance(other, str) and other != bot_id:
        raise BotFolderNotOwned(str(folder))


def write_bot_home(folder: Path, bot: Bot, soul: str | None = None) -> None:
    """Safe to repeat: seeded files are never overwritten and generated ones are written only on
    change. # orca: tmp/orca/src/main/bots/bot-home.ts:215-232"""
    assert_owns_home(folder, bot.id)
    (folder / "memory").mkdir(parents=True, exist_ok=True)
    for name, text in seeded_files(bot, soul).items():
        try:
            with open(folder / name, "x", encoding="utf-8") as f:
                f.write(text)
        except FileExistsError:
            pass
    for name, text in generated_files(bot).items():
        path = folder / name
        try:
            if path.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            pass
        tmp = path.with_name(f".{name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)


def read_home_files(folder: Path) -> tuple[str | None, str | None]:
    """(SOUL.md, MEMORY.md); None for a file that is missing or unreadable."""

    def read(name: str) -> str | None:
        try:
            return (folder / name).read_text(encoding="utf-8")
        except OSError:
            return None

    return read("SOUL.md"), read("MEMORY.md")


def remove_home(folder: Path, bot_id: str) -> None:
    """Delete the folder, soul and memory included (`pepo bot delete --purge`). Refuses a folder
    another bot owns. # orca: tmp/orca/src/main/bots/bot-controller.ts:305-307,325-328"""
    assert_owns_home(folder, bot_id)
    shutil.rmtree(folder, ignore_errors=True)

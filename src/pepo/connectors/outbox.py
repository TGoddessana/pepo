"""Posts waiting to go out (contracts.connectors.OutboxEntry): one JSON file each under
PEPO_HOME/connectors/outbox/ (dir 0700, files 0600), written atomically before the first try and
removed once the service took the post. A daemon start finds the files left there and sends them
once their connector is connected, so a restart never loses an answer.

orca keeps turn ends in an owner-only file until its cloud accepts them
(tmp/orca/src/main/connector-cloud/connector-turn-outbox-file.ts:1-3, connector-turn-events.ts:115);
pepo has no cloud and posts to the service itself, so the file holds the post.

This module only reads and writes the files and computes retry times; the hub decides when to try.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import tempfile
from pathlib import Path

from pepo.contracts.connectors import OUTBOX_MAX_AGE_MS, OUTBOX_RETRY_DELAYS_MS, OutboxEntry

log = logging.getLogger("pepo.connectors.outbox")


def new_entry_id() -> str:
    return f"out_{secrets.token_hex(6)}"


def retry_delay_ms(attempts: int) -> int:
    """Wait before try number attempts+1: the table, then its last value forever (10 min)."""
    if attempts <= 0:
        return 0
    return OUTBOX_RETRY_DELAYS_MS[min(attempts, len(OUTBOX_RETRY_DELAYS_MS)) - 1]


def too_old(entry: OutboxEntry, now: int) -> bool:
    return now - entry.created_at > OUTBOX_MAX_AGE_MS


class Outbox:
    def __init__(self, directory: Path):
        self.dir = Path(directory)

    def _ensure_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        with contextlib.suppress(OSError):
            os.chmod(self.dir.parent, 0o700)

    def path_of(self, entry_id: str) -> Path:
        return self.dir / f"{entry_id}.json"

    def write(self, entry: OutboxEntry) -> None:
        self._ensure_dir()
        fd, tmp = tempfile.mkstemp(prefix=".out-", suffix=".tmp", dir=self.dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(entry.model_dump_json())
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path_of(entry.id))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def remove(self, entry_id: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path_of(entry_id).unlink()

    def get(self, entry_id: str) -> OutboxEntry | None:
        try:
            return OutboxEntry.model_validate_json(self.path_of(entry_id).read_text())
        except FileNotFoundError:
            return None

    def entries(self) -> list[OutboxEntry]:
        """Every entry on disk, oldest first. A file that does not parse is moved aside
        (<name>.bad) and logged, so it neither blocks the rest nor is lost."""
        if not self.dir.is_dir():
            return []
        out: list[OutboxEntry] = []
        for p in sorted(self.dir.glob("out_*.json")):
            try:
                out.append(OutboxEntry.model_validate_json(p.read_text()))
            except FileNotFoundError:
                continue
            except (ValueError, json.JSONDecodeError):
                log.warning("outbox file %s does not parse; moved aside", p.name)
                with contextlib.suppress(OSError):
                    p.rename(p.with_suffix(".bad"))
        out.sort(key=lambda e: (e.created_at, e.id))
        return out

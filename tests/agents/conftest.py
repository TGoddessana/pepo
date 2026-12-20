from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from typing import Any

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Worktree
from pepo.contracts.testing import FakeDaemon
from tests.pty._server import MiniServer, short_socket_dir


class FakeWorkspace:
    def __init__(self, daemon: FakeDaemon, root):
        self.worktrees: dict[str, Worktree] = {}
        self.daemon = daemon
        self.root = root

    def add(self, wid: str, name: str) -> Worktree:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        wt = Worktree(
            id=wid,
            project_id="prj_test",
            name=name,
            path=str(path),
            branch=name,
            created_at=now_ms(),
        )
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO projects(id, name, path, created_at) VALUES (?,?,?,?)",
                ("prj_test", "test", str(self.root), now_ms()),
            )
            c.execute(
                "INSERT INTO worktrees(id, project_id, name, path, branch, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (wid, "prj_test", name, str(path), name, now_ms()),
            )
        self.worktrees[wid] = wt
        return wt

    def get_worktree(self, worktree_id: str) -> Worktree | None:
        return self.worktrees.get(worktree_id)


@dataclass
class FakeAttention:
    sources: dict[str, Any] = field(default_factory=dict)
    changes: int = 0
    records: list[dict[str, Any]] = field(default_factory=list)

    def add_source(self, name, fn):
        self.sources[name] = fn

    def changed(self):
        self.changes += 1

    def record(self, *, kind, subject, title, body=None, notify=True):
        self.records.append(
            {"kind": kind, "subject": subject, "title": title, "body": body, "notify": notify}
        )

    def entries(self):
        return [e for fn in self.sources.values() for e in fn()]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    d = FakeDaemon.open(tmp_path)
    ws = FakeWorkspace(d, tmp_path / "wt")
    ws.add("wt_main", "wk-main")
    att = FakeAttention()
    d.register_service("workspace", ws)
    d.register_service("attention", att)
    await d.setup_modules("pty", "agents")
    mgr = d.service("agents")
    mgr.done_quiet_ms = 0
    srv = await MiniServer(d, d.paths.socket).start()
    yield d, mgr, att, srv
    mgr.shutdown()
    await d.service("pty").shutdown()
    await srv.close()
    shutil.rmtree(sock, ignore_errors=True)

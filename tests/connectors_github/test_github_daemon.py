"""Lane M on a FakeDaemon: a bot made through bot.create, a connectors row, cursors and seen keys
in connector_cursors. A daemon restart is a new connector on the same database: nothing is
delivered twice, nothing that came while it was down is lost."""

from __future__ import annotations

import json

import pytest

from pepo.bots.core_testing import FakeChatService
from pepo.connectors.github import make
from pepo.contracts.connectors import ConnectorConfig
from pepo.contracts.ids import now_ms
from pepo.contracts.testing import FakeDaemon

from .conftest import REPO
from .fake_ctx import SqlContext


@pytest.fixture
async def daemon(tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.register_service("chat", FakeChatService(d))
    await d.setup_modules("bots")
    yield d
    d.store.conn.close()


def add_connector(d: FakeDaemon, bot: dict, settings: dict) -> ConnectorConfig:
    t = now_ms()
    cfg = ConnectorConfig(
        id="conn_aaaaaaaaaaaa",
        bot_id=bot["id"],
        kind="github",
        settings=settings,
        created_at=t,
        updated_at=t,
    )
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO connectors(id,bot_id,kind,settings,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (cfg.id, cfg.bot_id, cfg.kind, json.dumps(settings), t, t),
        )
    return cfg


async def test_cursor_survives_restart(daemon, gh):
    bot = (await daemon.invoke("bot.create", {"name": "Scout Bot"})).model_dump(mode="json")
    cfg = add_connector(daemon, bot, {"repos": [REPO]})

    def ctx() -> SqlContext:
        return SqlContext(config=cfg.model_copy(deep=True), bot_name=bot["name"],
                          conn=daemon.store.conn)  # fmt: skip

    issue = gh.add_issue(REPO, "Crash", user="maya")
    gh.add_label(REPO, issue["number"], "bot:scout-bot", actor="maya")
    first = ctx()
    conn = make(first)
    conn.POST_SPACING_S = 0
    await conn.poll_once()
    gh.add_comment(REPO, 1, "@scout-bot more logs", user="maya")
    await conn.poll_once()
    comment_id = str(gh.repos[REPO].comments[0]["id"])
    assert [m.message_id for m in first.delivered] == ["labeled:1", comment_id]
    await conn.post(first.delivered[0].place, "On it.")
    assert gh.posted()[-1]["body"] == "On it.\n\nasked by maya via Scout Bot"
    await conn.stop()

    # While pepo is down: one new mention, one new label.
    gh.add_comment(REPO, 1, "@scout-bot still broken", user="lee")
    second_issue = gh.add_issue(REPO, "Slow", user="kim")
    gh.add_label(REPO, second_issue["number"], "bot:scout-bot", actor="kim")

    again = ctx()
    conn2 = make(again)
    await conn2.poll_once()
    assert [(m.person.id, m.text) for m in again.delivered] == [
        ("kim", "Slow"),
        ("lee", "@scout-bot still broken"),
    ]  # the pepo-posted "On it." and the first two are not delivered again
    rows = daemon.store.conn.execute(
        "SELECT name FROM connector_cursors WHERE connector_id=?", (cfg.id,)
    ).fetchall()
    names = {r[0] for r in rows}
    assert f"event_id:{REPO}" in names and f"comments_since:{REPO}" in names
    assert "seen:label:acme/web#1" in names
    # Deleting the connector drops its cursors (ON DELETE CASCADE).
    with daemon.store.tx() as c:
        c.execute("DELETE FROM connectors WHERE id=?", (cfg.id,))
    left = daemon.store.conn.execute("SELECT COUNT(*) FROM connector_cursors").fetchone()[0]
    assert left == 0


async def test_bot_name_comes_from_the_bots_row_through_the_hub(daemon, gh):
    """Lane K's HubContext has no bot_name; the connector finds it through ctx.hub.daemon.store,
    so the default label / mention and the "via <Bot>" line use the bot's real name."""
    from types import SimpleNamespace

    bot = (await daemon.invoke("bot.create", {"name": "Scout Bot"})).model_dump(mode="json")
    cfg = add_connector(daemon, bot, {"repos": [REPO]})
    ctx = SqlContext(config=cfg.model_copy(deep=True), bot_name=None, conn=daemon.store.conn)
    ctx.hub = SimpleNamespace(daemon=daemon)  # type: ignore[attr-defined]
    conn = make(ctx)
    conn.POST_SPACING_S = 0
    assert conn.label == "bot:scout-bot" and conn.mention == "@scout-bot"
    gh.add_issue(REPO, "Crash", user="maya")
    await conn.poll_once()
    gh.add_comment(REPO, 1, "@scout-bot please look", user="maya")
    await conn.poll_once()
    assert [m.text for m in ctx.delivered] == ["@scout-bot please look"]
    await conn.post(ctx.delivered[0].place, "On it.")
    assert gh.posted()[-1]["body"] == "On it.\n\nasked by maya via Scout Bot"

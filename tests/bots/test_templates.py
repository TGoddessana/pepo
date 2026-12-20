"""Lane N: the 24 built-in templates (orca's catalog as data) and bot.create from one."""

from __future__ import annotations

import pytest

from pepo.bots import templates
from pepo.bots.core_testing import FakeChatService
from pepo.cli.bot_core import soul_description
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon


def test_catalog_has_orcas_24_in_order():
    tps = templates.list_templates()
    assert len(tps) == templates.TEMPLATE_COUNT == 24
    ids = [t.id for t in tps]
    assert len(set(ids)) == 24
    assert ids[:3] == ["pr-review", "bug-investigation", "dependency-updates"]
    assert ids[-1] == "meeting-prep"
    assert {t.category for t in tps} == set(templates.CATEGORIES)
    for t in tps:
        assert t.name and t.description and t.watches and t.does and t.reports
        text = t.model_dump_json()
        assert "orca" not in text.lower() and chr(0x2014) not in text and chr(0x2013) not in text
        for s in t.schedules:
            assert len(s.cron.split()) == 5
    assert templates.get_template("pr-review").events[0].event == "review_requested"
    assert templates.get_template("nope") is None


def test_soul_seed_follows_orcas_proposal_soul():
    t = templates.get_template("release")
    soul = templates.template_soul("Release bot", t)
    assert soul.startswith(f"# Release bot\n\n{t.description}\n\n## How I work\n\n")
    assert f"- Watches: {t.watches}" in soul and f"- Does: {t.does}" in soul
    assert "- Automations to set up once my owner agrees: " in soul
    assert "- Started from the Release readiness template." in soul
    assert soul.rstrip().endswith("I start by reading and reporting only.")
    assert soul_description(soul) == t.description  # `pepo bot list` shows its purpose


def test_free_name():
    assert templates.free_name("Standup", ["scout"]) == "Standup"
    assert templates.free_name("Standup", ["standup", "Standup 2"]) == "Standup 3"


@pytest.fixture
async def d(tmp_path):
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("chat", FakeChatService(daemon))
    await daemon.setup_modules("bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc

    await bots_rpc.shutdown(daemon)
    daemon.store.conn.close()


async def test_create_from_a_template_fills_name_and_soul_and_keeps_the_id(d):
    bot = await d.invoke("bot.create", {"name": "", "template": "pr-review"})
    assert bot.name == "Pull request review" and bot.template_id == "pr-review"
    soul = (d.paths.bot_home(bot.folder) / "SOUL.md").read_text()
    assert soul == templates.template_soul(
        "Pull request review", templates.get_template("pr-review")
    )
    again = await d.invoke("bot.create", {"name": "", "template": "pr-review"})
    assert again.name == "Pull request review 2"
    mine = await d.invoke(
        "bot.create", {"name": "reviewer", "template": "pr-review", "soul": "My own words."}
    )
    assert (d.paths.bot_home(mine.folder) / "SOUL.md").read_text() == "My own words.\n"
    got = (await d.invoke("bot.get", {"bot": "reviewer"}))["bot"]
    assert got["template_id"] == "pr-review"
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.create", {"name": "x", "template": "nope"})
    assert ei.value.code == ErrorCode.INVALID_PARAMS


async def test_template_list_and_get(d):
    res = await d.invoke("bot.template.list", {})
    assert len(res.templates) == 24 and all(t.soul is None for t in res.templates)
    one = await d.invoke("bot.template.get", {"id": "standup"})
    assert one.category == "personal" and one.soul.startswith("# Daily standup notes\n")
    # v2.6 Comes with fields, from catalog.json
    pr = next(t for t in res.templates if t.id == "pr-review")
    assert pr.watches.startswith("Pull requests waiting on your review") and pr.does and pr.reports
    assert pr.first_chat.startswith("Asks which repos") and pr.connectors == ["github"]
    assert pr.schedules == [] and pr.events == [
        "When you\u2019re asked to review a pull request: review it and post here"
    ]
    assert len(pr.example) == 2
    dep = next(t for t in res.templates if t.id == "dependency-updates")
    assert dep.schedules and all(": " in s for s in dep.schedules)
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.template.get", {"id": "nope"})
    assert ei.value.code == ErrorCode.NOT_FOUND


async def test_settings_patches_through_bot_update(d):
    await d.invoke("bot.create", {"name": "scout"})
    off = await d.invoke("bot.update", {"bot": "scout", "look_around": {"on": False}})
    assert off.look_around.on is False and off.look_around.since is None
    on = await d.invoke(
        "bot.update", {"bot": "scout", "look_around": {"on": True, "every": "mornings"}}
    )
    assert on.look_around.on and on.look_around.since and on.look_around.every == "mornings"
    tu = await d.invoke("bot.update", {"bot": "scout", "tidy_up": {"at": "22:15"}})
    assert tu.tidy_up.at == "22:15" and tu.look_around.every == "mornings"
    d.service("bots").ctl.stamp_run(on.id, "look_around", 77)
    got = (await d.invoke("bot.get", {"bot": "scout"}))["bot"]
    assert got["look_around"]["last_at"] == 77 and got["look_around"]["every"] == "mornings"
    # a bot changes neither for itself
    bc = (await d.invoke("bot.chat.open", {"bot": "scout"})).bot_chat
    with pytest.raises(RpcError):
        await d.invoke(
            "bot.update", {"bot": "scout", "look_around": {"on": False}}, caller=f"bot-chat:{bc.id}"
        )

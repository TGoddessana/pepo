"""Lane N: who may ask a bot, access requests, approve / deny, Needs you rows (FakeDaemon, the
fake ChatService and a fake connectors hub; no network)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from pepo.bots.access import AccessManager, asked_by_header
from pepo.bots.core_testing import FakeChatService
from pepo.contracts.connectors import IncomingMessage, Person, Place
from pepo.contracts.models import BotMember
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from tests.chat.conftest import FakeAttention


class PolicyChat(FakeChatService):
    """FakeChatService that also takes tool_policy (contracts v2.3) and stores it."""

    async def start(self, *, tool_policy: str = "default", **kw: Any) -> Any:  # type: ignore[override]
        chat = await super().start(**kw)
        self.starts[-1]["tool_policy"] = tool_policy
        with self.daemon.store.tx() as c:
            c.execute("UPDATE chat_sessions SET tool_policy=? WHERE id=?", (tool_policy, chat.id))
        return chat


@dataclass
class FakeHub:
    """Stands in for lane K's service("connectors"): records what it was handed."""

    delivered: list[IncomingMessage] = field(default_factory=list)

    async def deliver(self, msg: IncomingMessage) -> str:
        self.delivered.append(msg)
        return "started"


@pytest.fixture
async def d(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    daemon = FakeDaemon.open(tmp_path)
    att = FakeAttention()
    daemon.register_service("attention", att)
    chat = PolicyChat(daemon)
    daemon.register_service("chat", chat)
    await daemon.setup_modules("bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc

    await bots_rpc.shutdown(daemon)
    daemon.store.conn.close()


MAYA = Person(kind="slack", id="U123", name="Maya")
PLACE = Place(
    connector_id="conn_1",
    kind="slack",
    workspace="T1",
    channel="C9",
    thread="1700.1",
    label="#eng",
)


async def ask(d: FakeDaemon, bot_id: str, text: str, person: Person = MAYA) -> Any:
    return await d.service("access").request(
        bot_id=bot_id, connector_id="conn_1", person=person, place=PLACE, text=text
    )


async def test_check_reads_members_by_kind_and_id(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    mgr: AccessManager = d.service("access")
    assert not mgr.check(bot.id, MAYA)
    await d.invoke("bot.update", {"bot": "scout", "members": [{"kind": "slack", "id": "U123"}]})
    assert mgr.check(bot.id, MAYA)
    assert not mgr.check(bot.id, Person(kind="discord", id="U123"))  # same id, other service
    await d.invoke("bot.update", {"bot": "scout", "members": [{"kind": "discord", "id": "42"}]})
    assert mgr.check(bot.id, Person(kind="discord", id="42"))  # BotMember.kind has discord
    assert not mgr.check("bot_missing", MAYA)


async def test_request_is_one_pending_row_per_person_and_shows_in_needs_you(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    att: FakeAttention = d.service("attention")
    first = await ask(d, bot.id, "look at the payment bug")
    again = await ask(d, bot.id, "please, it is urgent")
    assert again.id == first.id and again.count == 2 and again.text == "please, it is urgent"
    other = await ask(d, bot.id, "hi", Person(kind="github", id="octocat"))
    assert other.id != first.id
    assert [e["request"]["count"] for e in d.events_of("bot.access.changed")] == [1, 2, 1]
    # the owner hears about each new request once (Activity), not about repeats
    assert [r["subject"] for r in att.records] == [f"access:{first.id}", f"access:{other.id}"]
    entries = {e.ref: e for e in att.entries() if e.kind == "access"}
    e = entries[first.id]
    assert e.key == f"access:{first.id}" and e.title == "Maya asked scout for access"
    assert e.source == "Slack" and e.bot_id == bot.id and e.detail == "please, it is urgent"
    assert entries[other.id].title == "octocat asked scout for access"
    assert entries[other.id].source == "GitHub"


async def test_approve_adds_the_member_and_hands_the_message_to_the_hub(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    hub = FakeHub()
    d.register_service("connectors", hub)
    req = await ask(d, bot.id, "look at the payment bug")
    out = await d.invoke("bot.access.approve", {"request_id": req.id})
    assert out.status == "approved" and out.decided_at is not None
    got = await d.invoke("bot.get", {"bot": "scout"})
    assert got["bot"]["members"] == [{"kind": "slack", "id": "U123", "name": "Maya"}]
    assert d.service("access").check(bot.id, MAYA)
    [msg] = hub.delivered
    assert msg.text == "look at the payment bug" and msg.place == PLACE and msg.person == MAYA
    assert msg.bot_id == bot.id and msg.connector_id == "conn_1"
    assert msg.message_id == f"access:{req.id}"
    # gone from Needs you
    assert not [e for e in d.service("attention").entries() if e.kind == "access"]
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.access.deny", {"request_id": req.id})
    assert ei.value.code == ErrorCode.BAD_STATE


async def test_approve_without_hub_wakes_the_home_chat_with_asked_by(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    chat: PolicyChat = d.service("chat")
    req = await ask(d, bot.id, "look at the payment bug")
    await d.invoke("bot.access.approve", {"request_id": req.id})
    [(chat_id, text, author)] = chat.sends
    assert text.startswith(asked_by_header(req)) and text.endswith("look at the payment bug")
    assert "asked by Maya via Slack in #eng" in text
    assert author == "Maya via Slack"
    home = (await d.invoke("bot.get", {"bot": "scout"}))["chats"][0]
    assert home["kind"] == "home" and home["chat_session_id"] == chat_id


async def test_approve_without_deliver_and_a_listed_person_only_closes(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    await d.invoke("bot.update", {"bot": "scout", "members": [{"kind": "slack", "id": "U123"}]})
    req = await ask(d, bot.id, "hello")
    out = await d.invoke("bot.access.approve", {"request_id": req.id, "deliver": False})
    assert out.status == "approved"
    got = (await d.invoke("bot.get", {"bot": "scout"}))["bot"]
    assert len(got["members"]) == 1  # already listed: not added twice
    assert d.service("chat").sends == []


async def test_approve_refuses_a_full_bot_and_deny_closes(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    members = [BotMember(kind="local", id=f"p{i}").model_dump() for i in range(200)]
    await d.invoke("bot.update", {"bot": "scout", "members": members})
    req = await ask(d, bot.id, "hello")
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.access.approve", {"request_id": req.id})
    assert ei.value.data["code"] == "full"
    out = await d.invoke("bot.access.deny", {"request_id": req.id})
    assert out.status == "denied"
    # a new ask after a denial is a new request
    again = await ask(d, bot.id, "hello?")
    assert again.id != req.id and again.status == "pending"
    listed = await d.invoke("bot.access.list", {"status": None})
    assert {r.status for r in listed.requests} == {"pending", "denied"}
    pending = await d.invoke("bot.access.list", {})
    assert [r.id for r in pending.requests] == [again.id]


async def test_only_the_owner_decides_and_a_bot_lists_only_its_own(d):
    scout = await d.invoke("bot.create", {"name": "scout"})
    nova = await d.invoke("bot.create", {"name": "nova"})
    req = await ask(d, scout.id, "hello")
    await ask(d, nova.id, "hi nova")
    opened = await d.invoke("bot.chat.open", {"bot": "scout"})
    caller = f"bot-chat:{opened.bot_chat.id}"
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.access.approve", {"request_id": req.id}, caller=caller)
    assert ei.value.code == ErrorCode.REFUSED
    mine = await d.invoke("bot.access.list", {}, caller=caller)
    assert [r.bot_id for r in mine.requests] == [scout.id]
    with pytest.raises(RpcError):
        await d.invoke("bot.access.list", {"bot": "nova"}, caller=caller)
    with pytest.raises(RpcError):
        await d.invoke("bot.access.list", {}, caller="terminal:t1")


async def test_deleting_the_bot_drops_its_requests(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    await ask(d, bot.id, "hello")
    assert d.service("access").needs_you()
    await d.invoke("bot.delete", {"bot": "scout"})
    assert d.service("access").needs_you() == []


async def test_cli_access_members_settings_and_templates(tmp_path):
    """`pepo bot access|members|look-around|tidy-up|templates` against a real daemon socket."""
    from pepo.daemon.testing import running_daemon
    from tests.bots.test_core_daemon import pepo

    async with running_daemon(tmp_path, modules=["store", "bots"]) as (daemon, _sock):
        daemon.register_service("chat", PolicyChat(daemon))
        code, _, err = await pepo("bot", "create", "--name", "scout")
        assert code == 0, err
        bot_id = daemon.service("bots").get_bot("scout").id
        req = await ask(daemon, bot_id, "look at the payment bug")  # type: ignore[arg-type]
        code, out, err = await pepo("bot", "access", "--plain")
        assert code == 0, err
        assert f"{req.id}  pending  Maya (slack:U123) in #eng" in out
        code, out, err = await pepo("bot", "access", "approve", req.id, "--no-deliver", "--plain")
        assert code == 0, err
        assert "approved" in out
        code, out, err = await pepo("bot", "members", "--bot", "scout", "--plain")
        assert out.strip() == "slack:U123  Maya"
        code, out, err = await pepo("bot", "members", "add", "github:octocat", "--bot", "scout")
        assert code == 0, err
        code, out, err = await pepo("bot", "members", "remove", "slack:U123", "--bot", "scout")
        assert code == 0, err
        assert [m.id for m in daemon.service("bots").get_bot("scout").members] == ["octocat"]
        code, out, err = await pepo(
            "bot", "look-around", "set", "--bot", "scout", "--off", "--focus", "CI", "--plain"
        )
        assert code == 0, err
        assert "look around off" in out
        code, out, err = await pepo("bot", "tidy-up", "set", "--bot", "scout", "--at", "22:30")
        assert code == 0, err
        code, out, err = await pepo("bot", "tidy-up", "--bot", "scout", "--plain")
        assert "tidy up on, nightly at 22:30" in out
        # --bot given before the action is kept (argparse sub-defaults must not reset it)
        code, out, err = await pepo("bot", "members", "--bot", "scout", "list", "--plain")
        assert code == 0, err
        assert out.strip() == "github:octocat"
        code, out, err = await pepo("bot", "tidy-up", "--bot", "scout", "set", "--at", "21:00")
        assert code == 0, err
        assert daemon.service("bots").get_bot("scout").tidy_up.at == "21:00"
        code, out, err = await pepo("bot", "access", "--bot", "scout", "list", "--plain")
        assert code == 0, err
        code, out, err = await pepo("bot", "templates", "--plain")
        assert code == 0, err
        assert out.count("\n    ") == 24 and "pr-review" in out
        code, out, err = await pepo("bot", "templates", "show", "standup", "--plain")
        assert out.startswith("# Daily standup notes")
        code, out, err = await pepo("bot", "create", "--template", "standup", "--plain")
        assert code == 0, err
        assert "created Daily standup notes" in out

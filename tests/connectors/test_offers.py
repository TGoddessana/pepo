"""v2.7: a bot offers to connect a service in its chat; the owner's answer goes back to the bot."""

from __future__ import annotations

import pytest

from pepo.connectors import offers
from pepo.contracts.connectors import ConnectorStatus
from pepo.contracts.rpc import RpcError
from tests.bots.conftest import v26  # noqa: F401  (the fixture)


class Hub:
    """The parts of ConnectorHub an offer asks for."""

    def __init__(self) -> None:
        self.configs: list = []
        self.states: dict[str, str] = {}

    def loader(self, kind):
        return None if kind == "discord" else object()

    def list(self, bot_id=None):
        return [c for c in self.configs if c.bot_id == bot_id]

    def status_of(self, cid):
        state = self.states.get(cid)
        return state and ConnectorStatus(
            connector_id=cid, bot_id="b", kind="slack", state=state, since=1
        )


@pytest.fixture
async def bot(v26):  # noqa: F811
    d = v26
    b = (await d.invoke("bot.create", {"name": "scout"})).model_dump(mode="json")
    bc = (await d.invoke("bot.chat.open", {"bot": b["id"]})).bot_chat
    hub = Hub()
    d.register_service("connectors", hub)
    d.service("attention").add_source("connector_offers", lambda: offers.needs_you(d))
    return d, hub, b, bc


def wakes(d, monkeypatch) -> list:
    out: list = []

    async def wake(bot_id, text, **kw):
        out.append((bot_id, text, kw))

    monkeypatch.setattr(d.service("bots"), "wake", wake)
    return out


async def offer(d, bc, kind="slack"):
    return await d.invoke("connectors.offer", {"kind": kind}, caller=f"bot-chat:{bc.id}")


async def test_offer_shows_once_and_needs_the_owner(bot, monkeypatch):
    d, _hub, b, bc = bot
    told = wakes(d, monkeypatch)
    res = await offer(d, bc)
    assert res.state == "offered"
    assert (await offer(d, bc)).offer_id == res.offer_id  # no second card
    (entry,) = [e for e in d.service("attention").entries if e.kind == "connector"]
    assert (entry.title, entry.bot_id, entry.chat_id) == (
        "Connect Slack",
        b["id"],
        bc.chat_session_id,
    )
    with pytest.raises(RpcError, match="not connected yet"):
        await d.invoke(
            "connectors.resolve-offer", {"offer_id": res.offer_id, "outcome": "connected"}
        )
    await d.invoke("connectors.resolve-offer", {"offer_id": res.offer_id, "outcome": "skipped"})
    assert offers.open_offers(d.store.conn) == []
    ((bot_id, text, kw),) = told
    assert bot_id == b["id"] and "skipped connecting Slack" in text
    assert kw["bot_chat_id"] == bc.id and kw["display"]["source"]["kind"] == "setup"
    with pytest.raises(RpcError, match="closed already"):
        await d.invoke("connectors.resolve-offer", {"offer_id": res.offer_id, "outcome": "skipped"})


async def test_connected_tells_the_bot_and_a_connected_service_is_not_offered(bot, monkeypatch):
    d, hub, b, bc = bot
    told = wakes(d, monkeypatch)
    res = await offer(d, bc)

    class Cfg:
        id, bot_id, kind = "conn_1", b["id"], "slack"

    hub.configs, hub.states = [Cfg], {"conn_1": "needs_token"}
    await d.invoke("connectors.resolve-offer", {"offer_id": res.offer_id, "outcome": "skipped"})
    again = await offer(d, bc)  # half set up: the card gets its id, to finish it
    assert offers.open_offers(d.store.conn)[0]["connector_id"] == "conn_1"
    hub.states["conn_1"] = "connected"
    await d.invoke("connectors.resolve-offer", {"offer_id": again.offer_id, "outcome": "connected"})
    assert "connected Slack" in told[-1][1]
    assert (await offer(d, bc)).state == "connected"
    assert offers.open_offers(d.store.conn) == []


async def test_who_may_offer_and_answer(bot):
    d, _hub, _b, bc = bot
    with pytest.raises(RpcError, match="from a bot's own chat"):
        await d.invoke("connectors.offer", {"kind": "slack"})
    with pytest.raises(RpcError, match="not available yet"):
        await offer(d, bc, "discord")
    res = await offer(d, bc)
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke(
            "connectors.resolve-offer",
            {"offer_id": res.offer_id, "outcome": "skipped"},
            caller=f"bot-chat:{bc.id}",
        )

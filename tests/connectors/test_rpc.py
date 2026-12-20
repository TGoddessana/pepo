"""connectors.* through FakeDaemon.invoke with the real setup(): who may call what, settings that
look like secrets, remove deletes tokens, threads; and the daemon log formatter's redaction."""

from __future__ import annotations

import logging

import pytest

from pepo.connectors.hub import ConnectorHub
from pepo.contracts.rpc import RpcError
from pepo.daemon.process import RedactingFormatter

from .conftest import FakeKinds, make_bot, message, wait_until

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


async def test_rpc_add_list_update_set_token_remove(d):
    await d.setup_modules("connectors")
    bot_id = await make_bot(d)
    cfg = await d.invoke(
        "connectors.add",
        {"bot": "scout", "kind": "slack", "label": "acme", "settings": {"channels": ["C1"]}},
    )
    assert cfg.bot_id == bot_id and cfg.id.startswith("conn_") and len(cfg.id) == 17
    res = await d.invoke("connectors.list", {"bot": "scout"})
    assert [c.id for c in res.connectors] == [cfg.id]
    assert res.statuses[0].state == "needs_token"
    assert d.events_of("connector.changed")[0]["connector"]["id"] == cfg.id

    with pytest.raises(RpcError) as e:
        await d.invoke(
            "connectors.update", {"connector_id": cfg.id, "settings": {"bot_token": "xoxb-1"}}
        )
    assert "looks like a secret" in e.value.message
    with pytest.raises(RpcError):
        await d.invoke(
            "connectors.add",
            {"bot": "scout", "kind": "linear", "settings": {"api_key": "lin_api_x"}},
        )
    with pytest.raises(RpcError) as e:
        await d.invoke(
            "connectors.set-token", {"connector_id": cfg.id, "key": "api_key", "value": "v"}
        )
    assert "bot_token, app_token" in e.value.message

    upd = await d.invoke(
        "connectors.update",
        {"connector_id": cfg.id, "label": "acme ws", "settings": {"owner_id": "UOWN"}},
    )
    assert upd.label == "acme ws" and upd.settings == {"channels": ["C1"], "owner_id": "UOWN"}

    st = await d.invoke(
        "connectors.set-token",
        {"connector_id": cfg.id, "key": "bot_token", "value": "xoxb-secret-value-123456"},
    )
    assert st.has_tokens is False and "xoxb" not in st.model_dump_json()
    hub = d.service("connectors")
    assert hub.tokens.get(cfg.id, "bot_token") == "xoxb-secret-value-123456"

    await d.invoke("connectors.remove", {"connector_id": cfg.id})
    assert hub.tokens.get(cfg.id, "bot_token") is None
    assert (await d.invoke("connectors.list", {})).connectors == []
    assert d.events_of("connector.changed")[-1]["removed"] is True
    with pytest.raises(RpcError):
        await d.invoke("connectors.test", {"connector_id": cfg.id})


async def test_only_the_owner_writes(d):
    await d.setup_modules("connectors")
    await make_bot(d)
    opened = await d.invoke("bot.chat.open", {"bot": "scout"})
    as_bot = f"bot-chat:{opened.bot_chat.id}"
    with pytest.raises(RpcError) as e:
        await d.invoke("connectors.add", {"bot": "scout", "kind": "slack"}, caller=as_bot)
    assert e.value.data["code"] == "not_owner"
    cfg = await d.invoke("connectors.add", {"bot": "scout", "kind": "slack"})
    for method, params in [
        ("connectors.update", {"connector_id": cfg.id, "enabled": False}),
        ("connectors.remove", {"connector_id": cfg.id}),
        ("connectors.set-token", {"connector_id": cfg.id, "key": "bot_token", "value": "x"}),
    ]:
        with pytest.raises(RpcError):
            await d.invoke(method, params, caller=as_bot)
    # reads are fine
    assert (await d.invoke("connectors.list", {}, caller=as_bot)).connectors
    assert (await d.invoke("connectors.outbox", {}, caller=as_bot)).entries == []


async def test_threads_lists_linked_chats(d):
    kinds = FakeKinds()
    hub = ConnectorHub(d, loader=kinds)
    d.register_service("connectors", hub)
    await hub.start()
    bot_id = await make_bot(d, members=["slack:U123"])
    cfg = await hub.add(bot_id=bot_id, kind="github", label=None, settings={})
    m = message(cfg.id, bot_id, text="!say ok")
    assert await hub.deliver(m) == "started"
    res = await d.invoke("connectors.threads", {"bot": "scout"})
    assert [t.key for t in res.threads] == [m.place.key]
    await wait_until(lambda: kinds.of(cfg.id).posts)
    st = await d.invoke("connectors.test", {"connector_id": cfg.id})
    assert st.detail == "fake ok"


def test_the_daemon_log_formatter_masks_tokens():
    fmt = RedactingFormatter("%(levelname)s %(message)s")
    try:
        raise ValueError("auth failed for xoxb-12345678-abcdefgh")
    except ValueError:
        import sys

        rec = logging.LogRecord(
            "pepo.x",
            logging.ERROR,
            __file__,
            1,
            "token %s and Authorization: Bearer %s",
            ("xapp-1-A111-2222-abcdef", "lin_api_abcdefghijklmnopqrstuvwxyz"),
            sys.exc_info(),
        )
    out = fmt.format(rec)
    assert "xoxb-12345678" not in out and "xapp-1-A111" not in out
    assert "lin_api_abcdefghij" not in out
    assert "token *** and Authorization: Bearer ***" in out
    assert "ValueError: auth failed for ***" in out

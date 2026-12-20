"""Group rooms end to end in-process: reservation, delivery, history windows, hand-offs, Stop.

Runs on contracts.testing.FakeDaemon with the fake ChatService / BotService from
pepo.bots.groups_testing (Protocols in contracts/runtime.py). The tests only use the Protocol
surface plus FakeChat.finish() to end a turn, so they can be rerun with lane E's fake chat.
Behavior pinned to orca: tmp/orca/src/main/bots/bot-group-{delivery,turn-reservation,
mention-handoffs,stop}.ts and bot-group-final-reply.test.ts.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import pepo.bots.groups_rpc as groups_rpc
from pepo.bots.groups import SERVICE, GroupRuntime
from pepo.bots.groups_testing import FakeBots, FakeChat
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import GROUP_HISTORY_MAX_CHARS
from pepo.contracts.testing import FakeDaemon


class Env:
    def __init__(self, d: FakeDaemon, chat: FakeChat, bots: FakeBots):
        self.d, self.chat, self.bots = d, chat, bots

    @property
    def rt(self) -> GroupRuntime:
        return self.d.service(SERVICE)

    async def call(self, method: str, params: dict | None = None, caller: str = "owner"):
        res = await self.d.invoke(method, params or {}, caller=caller)
        await self.settle()
        return res

    async def settle(self) -> None:
        for _ in range(5):
            await self.rt.idle()
            await self.chat.idle()

    def chat_of(self, group_id: str, bot_name: str) -> str:
        bid = self.bots.get_bot(bot_name).id
        g = self.rt.db.get(group_id)
        m = next(m for m in g.members if m.bot_id == bid)
        assert m.chat_session_id, f"{bot_name} has no member chat yet"
        return m.chat_session_id

    def turns(self, group_id: str) -> dict[str, str]:
        names = {b.id: b.name for b in self.bots.list_bots()}
        return {names[m.bot_id]: m.turn for m in self.rt.db.get(group_id).members}

    def lines(self, group_id: str) -> list[tuple[str, str, list[str]]]:
        names = {b.id: b.name for b in self.bots.list_bots()}
        return [
            (names.get(m.bot_id or "", m.author), m.text, [names[x] for x in m.mentions])
            for m in self.rt.db.messages(group_id, 200)
        ]

    async def finish(self, group_id: str, bot: str, reply, outcome: str = "success") -> None:
        await self.chat.finish(self.chat_of(group_id, bot), reply, outcome)
        await self.settle()


@pytest.fixture
async def env(tmp_path):
    d = FakeDaemon.open(tmp_path)
    chat = FakeChat(d)
    bots = FakeBots(d, chat)
    d.register_service("chat", chat)
    d.register_service("bots", bots)
    await groups_rpc.setup(d)
    for name in ("scout", "reviewer", "digest"):
        bots.add(name)
    yield Env(d, chat, bots)
    await groups_rpc.shutdown(d)


async def make_room(env: Env, mode: str = "mentions", **kw) -> str:
    g = await env.call(
        "bot.group.create",
        {"name": "release", "bots": ["scout", "reviewer", "digest"], "reply_mode": mode, **kw},
    )
    return g.id


def context_of(body: str) -> list[dict]:
    start = body.index("<quoted_room_history>\n") + len("<quoted_room_history>\n")
    end = body.index("\n</quoted_room_history>")
    raw = body[start:end]
    assert len(raw) <= GROUP_HISTORY_MAX_CHARS
    return json.loads(raw)


# ---------------------------------------------------------------- create / list / members


async def test_create_list_and_members(env):
    gid = await make_room(env)
    res = await env.call("bot.group.list")
    assert [g.name for g in res.groups] == ["release"]
    assert [m.turn for m in res.groups[0].members] == ["idle"] * 3
    with pytest.raises(RpcError) as e:
        await env.call("bot.group.create", {"name": "RELEASE", "bots": ["scout"]})
    assert e.value.code == ErrorCode.CONFLICT
    with pytest.raises(RpcError) as e:
        await env.call("bot.group.create", {"name": "x", "bots": ["nobody"]})
    assert e.value.code == ErrorCode.NOT_FOUND
    with pytest.raises(RpcError):
        await env.call(
            "bot.group.create", {"name": "y", "bots": ["scout"], "default_bot": "digest"}
        )
    g = await env.call("bot.group.create", {"name": "z", "bots": ["digest"], "reply_mode": "bot"})
    assert g.default_bot_id == env.bots.get_bot("digest").id

    res = await env.call("bot.group.members", {"group_id": "release", "remove": ["digest"]})
    assert len(res.group.members) == 2
    res = await env.call("bot.group.members", {"group_id": gid, "add": ["digest"]})
    assert len(res.group.members) == 3


async def test_writes_are_the_owners(env):
    gid = await make_room(env)
    for method, params in [
        ("bot.group.post", {"group_id": gid, "text": "hi"}),
        ("bot.group.stop", {"group_id": gid}),
        ("bot.group.members", {"group_id": gid, "add": ["scout"]}),
        ("bot.group.create", {"name": "x", "bots": ["scout"]}),
    ]:
        with pytest.raises(RpcError) as e:
            await env.call(method, params, caller="bot-chat:bc_1")
        assert e.value.code == ErrorCode.REFUSED
    await env.call("bot.group.members", {"group_id": gid}, caller="bot-chat:bc_1")


# ---------------------------------------------------------------- audience and delivery


async def test_post_without_mention_in_mentions_mode_wakes_nobody(env):
    gid = await make_room(env)
    res = await env.call("bot.group.post", {"group_id": gid, "text": "status, anyone?"})
    assert res.woke == [] and env.chat.sent == []
    assert env.d.events_of("bot.group.message")[-1]["message"]["text"] == "status, anyone?"


async def test_post_refuses_an_unknown_leading_mention(env):
    gid = await make_room(env)
    with pytest.raises(RpcError) as e:
        await env.call("bot.group.post", {"group_id": gid, "text": "@carol go"})
    assert e.value.code == ErrorCode.REFUSED and e.value.data["code"] == "groupMentionUnavailable"
    assert env.rt.db.messages(gid) == []


async def test_reply_mode_all_wakes_every_member_in_parallel(env):
    gid = await make_room(env, "all")
    res = await env.call("bot.group.post", {"group_id": gid, "text": "standup"})
    assert len(res.woke) == 3
    assert env.turns(gid) == {"scout": "working", "reviewer": "working", "digest": "working"}
    assert {c for c, _, _ in env.chat.sent} == {
        env.chat_of(gid, n) for n in ("scout", "reviewer", "digest")
    }


async def test_reply_mode_bot_wakes_the_default_bot(env):
    gid = await make_room(env, "bot", default_bot="reviewer")
    res = await env.call("bot.group.post", {"group_id": gid, "text": "thoughts?"})
    assert res.woke == [env.bots.get_bot("reviewer").id]


async def test_delivery_uses_the_member_chat_and_the_group_preamble(env):
    gid = await make_room(env)
    res = await env.call("bot.group.post", {"group_id": gid, "text": "@scout cut a hotfix"})
    scout = env.bots.get_bot("scout").id
    assert res.woke == [scout]
    assert env.bots.ensured == [(scout, "chat", "group:release")]
    chat_id = env.chat_of(gid, "scout")
    (body,) = env.chat.texts_to(chat_id)
    assert body.startswith('You are responding in the shared group "release" as "scout".')
    assert "pepo orchestration send --to bot:<name> --type question|handoff" in body
    assert body.endswith(
        f"Original human instruction (room message {res.message.seq}):\n@scout cut a hotfix"
    )
    assert context_of(body) == []
    # v2.6: the room shows the human's words, not the room's instructions
    assert env.chat.displays[-1] == {
        "display_text": "@scout cut a hotfix",
        "source": {"kind": "group", "label": "release"},
    }
    g = env.rt.db.get(gid)
    member = next(m for m in g.members if m.bot_id == scout)
    assert member.turn == "working" and member.seen_through_seq == res.message.seq
    # a second turn reuses the same member chat
    await env.finish(gid, "scout", "on it")
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout and now?"})
    assert len(env.bots.ensured) == 1 and len(env.chat.texts_to(chat_id)) == 2


async def test_paused_bots_are_skipped(env):
    gid = await make_room(env)
    env.bots.set_paused("reviewer", True)
    res = await env.call("bot.group.post", {"group_id": gid, "text": "@scout @reviewer go"})
    assert res.woke == [env.bots.get_bot("scout").id]
    assert env.turns(gid)["reviewer"] == "idle"


# ---------------------------------------------------------------- reservation


async def test_one_reserved_turn_per_target(env):
    gid = await make_room(env)
    # two posts before delivery runs: one turn, serving the newer post, the older in history
    r1 = await env.d.invoke("bot.group.post", {"group_id": gid, "text": "@scout first"})
    r2 = await env.d.invoke("bot.group.post", {"group_id": gid, "text": "@scout second"})
    assert env.turns(gid)["scout"] == "reserved"
    await env.settle()
    chat_id = env.chat_of(gid, "scout")
    (body,) = env.chat.texts_to(chat_id)
    assert body.endswith(f"(room message {r2.message.seq}):\n@scout second")
    assert [x["text"] for x in context_of(body)] == ["@scout first"]
    assert r1.woke == r2.woke

    # while it works, later wakes fold into one queued turn
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout third"})
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout fourth"})
    assert len(env.chat.texts_to(chat_id)) == 1 and env.turns(gid)["scout"] == "working"
    await env.finish(gid, "scout", "done with second")
    bodies = env.chat.texts_to(chat_id)
    assert len(bodies) == 2 and bodies[1].endswith("@scout fourth")
    assert [x["text"] for x in context_of(bodies[1])] == ["@scout third"]


# ---------------------------------------------------------------- unseen history window


async def test_history_is_what_the_member_has_not_seen_without_its_own_lines(env):
    gid = await make_room(env, "all")
    await env.call("bot.group.post", {"group_id": gid, "text": "standup"})
    await env.finish(gid, "scout", "scout: shipped")
    await env.finish(gid, "reviewer", "reviewer: reviewing")
    await env.finish(gid, "digest", "digest: summary")
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout next?"})
    body = env.chat.texts_to(env.chat_of(gid, "scout"))[-1]
    ctx = context_of(body)
    assert [x["text"] for x in ctx] == ["reviewer: reviewing", "digest: summary"]
    assert ctx[0]["author"] == {
        "kind": "bot",
        "id": env.bots.get_bot("reviewer").id,
        "name": "reviewer",
    }


async def test_history_window_keeps_the_newest_40_lines(env):
    gid = await make_room(env)
    for i in range(60):
        env.rt.db.append(gid, "owner", f"note {i}")
    res = await env.call("bot.group.post", {"group_id": gid, "text": "@digest sum up"})
    ctx = context_of(env.chat.texts_to(env.chat_of(gid, "digest"))[0])
    # the newest 40 lines up to the post, the post itself being the instruction
    assert [x["text"] for x in ctx] == [f"note {i}" for i in range(21, 60)]
    assert res.woke


async def test_history_window_keeps_under_24000_chars_dropping_the_oldest(env):
    gid = await make_room(env)
    for i in range(10):
        env.rt.db.append(gid, "owner", f"{i}" + "x" * 5_000)
    await env.call("bot.group.post", {"group_id": gid, "text": "@digest sum up"})
    body = env.chat.texts_to(env.chat_of(gid, "digest"))[0]
    ctx = context_of(body)  # asserts the 24000 budget
    assert [x["text"][0] for x in ctx] == ["6", "7", "8", "9"]


# ---------------------------------------------------------------- hand-offs


async def test_a_reply_mentioning_a_member_hands_off(env):
    gid = await make_room(env)
    post = await env.call("bot.group.post", {"group_id": gid, "text": "@scout fix the bug"})
    await env.finish(gid, "scout", "PR is up, checks green. @reviewer over to you.")
    reviewer = env.bots.get_bot("reviewer").id
    assert env.lines(gid)[-1] == (
        "scout",
        "PR is up, checks green. @reviewer over to you.",
        ["reviewer"],
    )
    assert env.turns(gid) == {"scout": "idle", "reviewer": "working", "digest": "idle"}
    (body,) = env.chat.texts_to(env.chat_of(gid, "reviewer"))
    assert body.endswith(
        "scout mentioned you with @reviewer in its reply, asking you to take a turn.\n\n"
        f"Original human instruction (room message {post.message.seq}):\n@scout fix the bug"
    )
    ctx = context_of(body)
    assert [x["text"] for x in ctx] == [
        "@scout fix the bug",
        "PR is up, checks green. @reviewer over to you.",
    ]
    ev = env.d.events_of("bot.group.message")[-1]
    assert ev["message"]["mentions"] == [reviewer]
    turns = {m["bot_id"]: m["turn"] for m in ev["group"]["members"]}
    assert turns[reviewer] == "reserved"  # published right after reservation


async def test_hand_offs_ignore_code_blocks_and_quotes(env):
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout how to ping?"})
    await env.finish(
        gid,
        "scout",
        'Run:\n```\npepo bot group post --text "@reviewer hi"\n```\n> @digest said\n\n'
        'Or type "@reviewer" or `@digest`.',
    )
    assert env.lines(gid)[-1][2] == []
    assert env.turns(gid) == {"scout": "idle", "reviewer": "idle", "digest": "idle"}


async def test_only_the_final_text_after_the_last_tool_call_is_the_reply(env):
    # orca: tmp/orca/src/main/bots/bot-group-final-reply.test.ts:113-127
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout check the item"})
    await env.finish(
        gid,
        "scout",
        [
            ("assistant_text", {"text": "@reviewer let me check"}),
            ("tool_use", {"tool_use_id": "t1", "name": "Read", "input": {}}),
            ("assistant_text", {"text": "done"}),
        ],
    )
    assert env.lines(gid)[-1] == ("scout", "done", [])
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout again"})
    await env.finish(
        gid,
        "scout",
        [
            ("assistant_text", {"text": "Looking @reviewer"}),
            ("tool_use", {"tool_use_id": "t2", "name": "Read", "input": {}}),
        ],
    )
    assert env.lines(gid)[-1][1] == "@scout again"  # tool-only turn: no room line
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout third"})
    await env.finish(gid, "scout", "Partial @reviewer", outcome="failure")
    assert env.lines(gid)[-1][1] == "@scout third"
    assert env.turns(gid) == {"scout": "idle", "reviewer": "idle", "digest": "idle"}


async def test_hand_off_skips_paused_and_removed_members(env):
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout go"})
    env.bots.set_paused("reviewer", True)
    await env.finish(gid, "scout", "@reviewer and @digest, yours")
    assert env.lines(gid)[-1][2] == ["digest"]


async def test_mention_chains_continue_until_nobody_is_named(env):
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout start"})
    await env.finish(gid, "scout", "@reviewer you")
    await env.finish(gid, "reviewer", "@scout back to you")  # no depth limit, as in orca
    await env.finish(gid, "scout", "all done")
    assert [x[2] for x in env.lines(gid)] == [["scout"], ["reviewer"], ["scout"], []]


async def test_failed_delivery_says_so_and_frees_the_member(env):
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout warm up"})
    await env.finish(gid, "scout", "ok")
    env.chat.fail_send.add(env.chat_of(gid, "scout"))
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout go"})
    assert env.lines(gid)[-1][0] == "pepo" and "could not take its turn" in env.lines(gid)[-1][1]
    assert env.turns(gid)["scout"] == "idle"


async def test_a_failed_delivery_does_not_count_as_seen(env):
    # orca: tmp/orca/src/shared/bots/bot-group.ts:166-170 (a turn with an error is not where the
    # member's unseen history starts), so the next turn still carries what the failed one missed.
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout warm up"})
    await env.finish(gid, "scout", "ok")
    chat_id = env.chat_of(gid, "scout")
    env.chat.fail_send.add(chat_id)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout go"})
    env.chat.fail_send.discard(chat_id)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout retry"})
    body = env.chat.texts_to(chat_id)[-1]
    assert [x["text"] for x in context_of(body)] == ["@scout go"]


# ---------------------------------------------------------------- Stop


async def test_stop_cuts_a_chain_even_when_the_reply_arrives_later(env):
    gid = await make_room(env)
    env.chat.interrupt_ends_turn = False  # the turn finishes on its own after the Stop
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout start"})
    await env.call("bot.group.stop", {"group_id": gid})
    assert env.chat.interrupted == [env.chat_of(gid, "scout")]
    await env.finish(gid, "scout", "@reviewer please review")
    assert env.lines(gid)[-1] == ("scout", "@reviewer please review", [])
    assert env.turns(gid) == {"scout": "idle", "reviewer": "idle", "digest": "idle"}
    # a new post starts a new chain
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout again"})
    await env.finish(gid, "scout", "@reviewer now")
    assert env.lines(gid)[-1][2] == ["reviewer"]


async def test_stop_interrupts_working_and_drops_reserved_and_queued_turns(env):
    gid = await make_room(env)
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout one"})
    await env.call("bot.group.post", {"group_id": gid, "text": "@scout two"})  # queued
    await env.d.invoke("bot.group.post", {"group_id": gid, "text": "@reviewer hi"})  # reserved
    assert env.turns(gid) == {"scout": "working", "reviewer": "reserved", "digest": "idle"}
    await env.call("bot.group.stop", {"group_id": gid})
    assert env.turns(gid) == {"scout": "idle", "reviewer": "idle", "digest": "idle"}
    assert env.lines(gid)[-1] == ("pepo", "Stopped.", [])
    scout_chat = env.chat_of(gid, "scout")
    assert len(env.chat.texts_to(scout_chat)) == 1  # the queued turn never ran
    assert env.chat.interrupted == [scout_chat]
    g = env.rt.db.get(gid)
    assert {m.stopped_through_seq for m in g.members} == {env.rt.db.latest_seq(gid) - 1}


async def test_stop_one_member_leaves_the_others_running(env):
    gid = await make_room(env, "all")
    await env.call("bot.group.post", {"group_id": gid, "text": "hi all"})
    assert set(env.turns(gid).values()) == {"working"}
    await env.call("bot.group.stop", {"group_id": gid, "bot": "scout"})  # GroupStopParams.bot
    assert env.turns(gid) == {"scout": "idle", "reviewer": "working", "digest": "working"}
    assert env.chat.interrupted == [env.chat_of(gid, "scout")]


async def test_stop_and_repost_during_first_chat_creation_keeps_one_member_chat(env):
    # Stop and a new post while the member's chat is still being created leave two delivery
    # tasks for the member; both must use one chat, or the turn ends on a chat the room does not
    # know and the member stays "working" forever.
    gid = await make_room(env)
    gate = asyncio.Event()
    real = env.bots.ensure_chat

    async def slow_ensure_chat(bot_id, *, kind="home", title=None):
        await gate.wait()
        return await real(bot_id, kind=kind, title=title)

    env.bots.ensure_chat = slow_ensure_chat
    await env.d.invoke("bot.group.post", {"group_id": gid, "text": "@scout one"})
    await asyncio.sleep(0)
    await env.d.invoke("bot.group.stop", {"group_id": gid})
    await env.d.invoke("bot.group.post", {"group_id": gid, "text": "@scout two"})
    await asyncio.sleep(0)
    gate.set()
    await env.settle()
    assert len(env.bots.ensured) == 1
    chat_id = env.chat_of(gid, "scout")
    assert [c for c, _, _ in env.chat.sent] == [chat_id]
    await env.finish(gid, "scout", "done")
    assert env.turns(gid)["scout"] == "idle"
    assert env.lines(gid)[-1] == ("scout", "done", [])

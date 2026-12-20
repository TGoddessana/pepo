"""Group room: two fake-transport bots. The owner's post "@alpha ..." gives alpha a turn; alpha's
final reply names @beta, which gives beta a turn (hand-off). After `pepo bot group stop`, a reply
naming @beta no longer hands off.

The fake transport runs directive lines from its turn body, and the body carries the owner's post
verbatim. The directive that makes alpha mention @beta sits inside a fenced code block, so the
post itself addresses only alpha (code is not an address) while alpha's fake still runs it.
"""

from __future__ import annotations

import time

import pytest

from .harness import PepoE2E, wait_for

FENCE = "```"


@pytest.fixture
def room(make_world) -> tuple[PepoE2E, dict]:
    w = make_world()
    for name in ("alpha", "beta"):
        w.cli(
            "bot",
            "create",
            name,
            "--agent",
            "fake",
            "--permission-mode",
            "bypassPermissions",
            "--purpose",
            f"{name} the bot.",
        )
    g = w.cli_json("bot", "group", "create", "--name", "release", "--bot", "alpha,beta", "--json")
    return w, g


def members(w: PepoE2E, gid: str) -> dict:
    return w.call("bot.group.members", {"group_id": gid})


def bot_ids(w: PepoE2E) -> dict[str, str]:
    return {b["name"]: b["id"] for b in w.call("bot.list")["bots"]}


def lines(w: PepoE2E, gid: str) -> list[tuple[str, str]]:
    names = {v: k for k, v in bot_ids(w).items()}
    return [
        (names.get(m.get("bot_id"), m["author"]), m["text"]) for m in members(w, gid)["messages"]
    ]


def test_mention_hands_off_and_stop_ends_the_chain(room):
    w, g = room
    ids = bot_ids(w)
    assert {m["bot_id"] for m in g["members"]} == set(ids.values())

    post = "\n".join(
        [
            "@alpha cut the hotfix, then get it reviewed.",
            FENCE,
            "!say PR #881 is up. @beta over to you.",
            FENCE,
        ]
    )
    res = w.cli_json("bot", "group", "post", "--group", "release", "--text", post, "--json")
    assert res["woke"] == [ids["alpha"]], res

    def said(who: str, n: int = 1):
        got = [t for b, t in lines(w, g["id"]) if b == who]
        return got if len(got) >= n else None

    try:
        a_lines = wait_for(lambda: said("alpha"), what="alpha's room line")
        b_lines = wait_for(lambda: said("beta"), what="beta's turn from the hand-off")
    except AssertionError as e:
        raise AssertionError(f"{e}\nroom: {lines(w, g['id'])}") from None
    assert a_lines == ["PR #881 is up. @beta over to you."]
    msgs = members(w, g["id"])["messages"]
    a_msg = next(m for m in msgs if m.get("bot_id") == ids["alpha"])
    assert a_msg["mentions"] == [ids["beta"]]
    # beta's turn body says who handed off
    beta_chat = next(
        m["chat_session_id"]
        for m in members(w, g["id"])["group"]["members"]
        if m["bot_id"] == ids["beta"]
    )
    first = next(
        e
        for e in w.call("chat.history", {"chat_id": beta_chat})["events"]
        if e["kind"] == "user_message"
    )
    assert "alpha mentioned you with @beta" in first["data"]["text"]
    # beta's own reply names only itself: no further hand-off
    assert len(b_lines) == 1

    wait_for(
        lambda: {m["turn"] for m in members(w, g["id"])["group"]["members"]} == {"idle"},
        what="both members idle",
    )

    # a second chain, stopped while alpha is still working: no hand-off to beta
    post2 = "\n".join(
        [
            "@alpha one more.",
            FENCE,
            "!sleep 1.5",
            "!say Second PR. @beta again please.",
            FENCE,
        ]
    )
    w.cli("bot", "group", "post", "--group", "release", "--text", post2)
    wait_for(
        lambda: any(
            m["bot_id"] == ids["alpha"] and m["turn"] == "working"
            for m in members(w, g["id"])["group"]["members"]
        ),
        what="alpha working on the second post",
    )
    w.cli("bot", "group", "stop", "--group", "release")
    time.sleep(2.0)  # past alpha's sleep: a missed stop would hand off by now
    after = lines(w, g["id"])
    assert [t for b, t in after if b == "beta"] == b_lines, after
    assert {m["turn"] for m in members(w, g["id"])["group"]["members"]} == {"idle"}
    out = w.cli("bot", "group", "members", "--group", "release", "--messages").stdout
    assert "Stopped." in out, out

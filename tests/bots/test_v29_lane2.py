"""v2.9 lane 2 (docs/08 section 5): bots and their chats keep the permission the bot has, whatever
Settings > Agents says (docs/08 scene 6)."""

from __future__ import annotations

from pepo.settings import update_settings

from .test_core import env, make  # noqa: F401


async def test_a_bot_asks_when_the_page_says_full_access(env):  # noqa: F811
    d, chat = env
    update_settings(
        d.paths,
        {
            "agent_permission_default": "full-access",
            "agent_permission_overrides": {"claude": "full-access"},
        },
    )
    bot = await make(d, "scout")  # a new bot asks (default)
    assert bot["permission_mode"] == "default"
    await d.service("bots").ensure_chat(bot["id"])
    assert chat.starts[0]["permission_mode"] == "default"
    other = await make(d, "ranger", permission_mode="acceptEdits")
    await d.service("bots").ensure_chat(other["id"])
    assert chat.starts[1]["permission_mode"] == "acceptEdits"

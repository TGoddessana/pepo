"""Lane E TUI plugin: the "agent-session" and "bot-chat" center views (target = chat session id
for both; bot-chat shows the bot name from ChatSession.title in its header)."""

from __future__ import annotations

from pepo.tui import ext


def register() -> None:
    from pepo.tui.widgets.chat_view import ChatView

    ext.register_view("agent-session", lambda ctx: ChatView(ctx, kind="agent-session"))
    ext.register_view("bot-chat", lambda ctx: ChatView(ctx, kind="bot-chat"))

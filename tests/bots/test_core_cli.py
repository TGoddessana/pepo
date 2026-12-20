"""Lane F CLI parsing (no daemon)."""

from __future__ import annotations

from pepo.cli.main import main


def test_bot_chat_without_action_prints_chat_help(capsys):
    assert main(["bot", "chat"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: pepo bot chat ")
    assert "{open,send}" in out or "<action>" in out

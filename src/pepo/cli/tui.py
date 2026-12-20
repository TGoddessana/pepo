"""`pepo tui demo`: the app on fixed demo data, no daemon (screenshots, trying the UI)."""

from __future__ import annotations

import argparse


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser("tui", help="TUI extras (demo)")
    tsub = p.add_subparsers(dest="tui_cmd", metavar="<what>", required=True)
    q = tsub.add_parser("demo", help="the app on demo data (no daemon)")
    q.add_argument("--no-bots", action="store_true", help="no bots yet (the New bot intro)")
    q.set_defaults(func=_cmd_demo)


def _cmd_demo(args: argparse.Namespace) -> int:
    from pepo.tui import fake_bots, fake_p5_data
    from pepo.tui.app import PepoApp
    from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data

    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_bots.install(client, now_ms=DEMO_NOW, bots_on=not getattr(args, "no_bots", False))
    fake_p5_data.install(client, now_ms=DEMO_NOW)  # usage, sessions, accounts, MCP (docs/11)
    PepoApp(
        client=client,
        now=lambda: DEMO_NOW,
        start_daemon=False,
        attach=FakeAttachFactory(),
    ).run()
    return 0

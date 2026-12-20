"""`pepo bot connectors [--offer <kind>]`: a bot sees what it is connected to and offers its owner
to connect one more (orca: `orca bot connectors`, `--offer`). The owner's own commands are
`pepo connectors ...`."""

from __future__ import annotations

import argparse

from pepo.cli._common import call, drop_none, out
from pepo.contracts.connectors import CONNECTOR_KINDS, KIND_LABEL

KINDS = [k for k in CONNECTOR_KINDS if k != "discord"]


def _connectors(args: argparse.Namespace) -> int:
    if args.offer:
        res = call("connectors.offer", {"kind": args.offer})
        if args.json:
            out(res)
        elif res["state"] == "connected":
            print(f"{KIND_LABEL[args.offer]} is already connected")
        else:
            print(
                f"pepo shows your owner a Connect card for {KIND_LABEL[args.offer]} in this chat. "
                "End your turn now with one short line on what you need it for; you get a message "
                "here when they connect or skip it."
            )
        return 0
    res = call("connectors.list", drop_none({"bot": args.bot or "self"}))
    if args.json:
        out(res)
        return 0
    states = {s["connector_id"]: s for s in res.get("statuses", [])}
    for kind in KINDS:
        mine = [c for c in res.get("connectors", []) if c["kind"] == kind]
        if not mine:
            print(f"{KIND_LABEL[kind]}: not connected")
        for c in mine:
            st = states.get(c["id"]) or {}
            label = f" ({c['label']})" if c.get("label") else ""
            detail = f": {st['detail']}" if st.get("detail") else ""
            print(f"{KIND_LABEL[kind]}{label}: {st.get('state') or 'off'}{detail}")
    return 0


def register_bot(bsub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = bsub.add_parser("connectors", help="what this bot is connected to; offer one more")
    p.add_argument("--bot", help="a bot's name or id (default: the bot whose chat this is)")
    p.add_argument("--offer", choices=KINDS, help="show your owner a Connect card in this chat")
    p.add_argument("--json", action="store_true", help="print the daemon's JSON answer")
    p.set_defaults(func=_connectors)

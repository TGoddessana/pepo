"""Flags every orchestration command shares, and the checks made before anything is sent."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

from .output import Failure

# ids as `pepo.contracts.ids.new_id("request")` makes them
REQUEST_ID = re.compile(r"req_[0-9A-Za-z]+")


class CommandParser(argparse.ArgumentParser):
    """One command's parser. It keeps the words it was given (the recovery text prints the same
    command again) and takes no shortened flags: orca has none, and a guessed flag could mean
    another one (`--dispatch` on send)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> Any:  # type: ignore[override]
        given = list(sys.argv[1:] if args is None else args)
        ns, extra = super().parse_known_args(given, namespace)
        ns.command_line = [*self.prog.split(), *given]
        return ns, extra


def hide_choice(parser: argparse.ArgumentParser, name: str) -> None:
    """argparse names every command when one is mistyped; leave the hidden one out."""
    plain = parser.error

    def error(message: str) -> Any:
        return plain(re.sub(rf"'?\b{name}\b'?, ", "", message))

    parser.error = error  # type: ignore[method-assign]


def invalid(message: str) -> Failure:
    return Failure("invalid_argument", message)


# ------------------------------------------------------------------ declaring flags


def common(p: argparse.ArgumentParser, func: Any, *, mutates: bool = False) -> None:
    p.add_argument("--json", action="store_true", help="the same fields as JSON")
    p.add_argument("--full", action="store_true", help="print the whole record")
    if mutates:
        p.add_argument(
            "--retry-request",
            metavar="<id>",
            help="only after a lost answer: the request id it printed",
        )
    # orca's identity flags: pepo binds the caller from PEPO_CALLER and its token (docs/07
    # section 2), so these are accepted and ignored
    for flag in ("--from", "--environment", "--pairing-code", "--dispatch-capability"):
        p.add_argument(flag, dest="ignored_" + flag[2:].replace("-", "_"), help=argparse.SUPPRESS)
    p.set_defaults(func=run_command(func))


def remote(p: argparse.ArgumentParser, *flags: str) -> None:
    """orca flags for workers and mail on another computer. They are refused, never ignored: the
    work would start here instead."""
    for flag in flags:
        takes_value = flag != "--include-remote"
        kw: dict[str, Any] = {} if takes_value else {"action": "store_true"}
        p.add_argument(
            flag, dest="remote_" + flag[2:].replace("-", "_"), help=argparse.SUPPRESS, **kw
        )


def refuse_remote(a: argparse.Namespace) -> None:
    for key, value in vars(a).items():
        if key.startswith("remote_") and value not in (None, False):
            flag = "--" + key.removeprefix("remote_").replace("_", "-")
            raise Failure(
                "unsupported",
                f"{flag} is for workers on another computer. This pepo has no remote workers yet;"
                " they come later. Nothing was sent.",
            )


def run_command(func: Any) -> Any:
    """Wrap a command: shared refusals first, and every Failure printed one way."""

    def command(a: argparse.Namespace) -> int:
        try:
            refuse_remote(a)
            return func(a) or 0
        except Failure as f:
            f.report(as_json=a.json)
            raise SystemExit(f.exit_code) from None

    return command


# ------------------------------------------------------------------ reading values


def read_text(a: argparse.Namespace, name: str, *, required: bool = False) -> str | None:
    """`--<name> <text>` or `--<name>-file <path|->`, never both.
    # tmp/orca/src/cli/arguments/command-body-input.ts:44-71"""
    value, path = getattr(a, name), getattr(a, f"{name}_file")
    if value is not None and path is not None:
        raise invalid(f"Use either --{name} or --{name}-file, not both.")
    if path is None:
        if value is None and required:
            raise invalid(f"Missing --{name} or --{name}-file.")
        return value
    if path == "-":
        return sys.stdin.read()
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        why = e.strerror if isinstance(e, OSError) and e.strerror else str(e)
        raise invalid(f"Could not read {path}: {why}.") from None


def json_list(value: str | None, flag: str, what: str, example: str) -> list[str] | None:
    if value is None:
        return None
    try:
        got = json.loads(value)
    except ValueError:
        got = None
    if not isinstance(got, list) or not all(isinstance(x, str) and x.strip() for x in got):
        raise invalid(f"Invalid {flag}: must be a JSON array of {what}, e.g. '{example}'.")
    return got


def task_deps(value: str | None) -> list[str] | None:
    # tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/start/admission/task-deps-argument.ts:4-20
    return json_list(value, "--deps", "task IDs", '["task_1"]')


def positive_int(text: str) -> int:
    """# tmp/orca/src/cli/orchestration/numeric-flags.ts:4-23"""
    if not re.fullmatch(r"[0-9]+", text) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive whole number: {text!r}")
    return int(text)


def bare_id(kind: str) -> Any:
    """An id flag also takes the mail form of the same thing (`dispatch:dsp_1` for --dispatch)."""

    def parse(text: str) -> str:
        value = text.strip().removeprefix(f"{kind}:")
        if not value:
            raise argparse.ArgumentTypeError(f"empty {kind} id")
        return value

    return parse


def retry_request_id(a: argparse.Namespace) -> str | None:
    """A damaged id must not become a new request: that could apply the change twice.
    # tmp/orca/src/cli/orchestration/recovery/retry-request-flag.ts:8-19"""
    value = a.retry_request
    if value is not None and not REQUEST_ID.fullmatch(value):
        raise invalid(
            "--retry-request must be the id pepo reported for the original request (req_...);"
            " pass it exactly as printed, or omit the flag to start a new request."
        )
    return value

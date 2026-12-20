"""Scene 18 (docs/07 section 8): every `pepo ...` command that a guide, a preamble, a mail or a
message names is parsed by the real argument parser. A command or an option that does not exist
fails here, by name.

A code block must be a whole command. A command inside a sentence may leave out required options
(`pepo orchestration send`), but what it does name must exist. Placeholders get sample values,
`a|b` and `[...]` in an example mean "either" and "may be left out": each form is tried.
"""

from __future__ import annotations

import argparse
import ast
import itertools
import re
import shlex
from collections.abc import Iterator
from pathlib import Path

import pytest

import pepo
from pepo.bots import groups_context, look_around, policy, preamble, tidy_up
from pepo.cli.main import build_parser
from pepo.contracts.connectors import IncomingMessage, Person, Place
from pepo.contracts.models import BotGroupMessage, Message
from pepo.orchestration import text as orch_text
from pepo.skills import library

SRC = Path(pepo.__file__).parent
SAMPLE = "1"  # works as a name, an id and a number


# ------------------------------------------------------------------ the real parser


class NotParsed(Exception):
    pass


def _walk(p: argparse.ArgumentParser) -> Iterator[argparse.ArgumentParser]:
    yield p
    for action in p._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _walk(child)


def _parser(*, whole: bool) -> argparse.ArgumentParser:
    """build_parser() that raises; shortened flags do not count. whole=False: nothing is required,
    so an unknown option is still found when a required one is left out."""
    root = build_parser()

    def error(message: str):
        raise NotParsed(message)

    for p in _walk(root):
        p.error = error  # type: ignore[method-assign]
        p.allow_abbrev = False
        if not whole:
            for action in p._actions:
                action.required = False
            for group in p._mutually_exclusive_groups:
                group.required = False
    return root


STRICT, LOOSE = _parser(whole=True), _parser(whole=False)


def _children(*path: str) -> dict[str, argparse.ArgumentParser]:
    p = STRICT
    for name in path:
        p = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction)).choices[name]
    subs = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
    return dict(subs[0].choices) if subs else {}


GROUPS = _children()
ORCHESTRATION = _children("orchestration")
EVERY_OPTION = {o for p in _walk(STRICT) for a in p._actions for o in a.option_strings}


# ------------------------------------------------------------------ examples -> argv


def _split_top(s: str, sep: str) -> list[str]:
    """Split at `sep` outside <...>."""
    out, depth, cur = [], 0, ""
    for ch in s:
        depth += (ch == "<") - (ch == ">")
        if ch == sep and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [*out, cur]


def _fill(s: str) -> list[str]:
    """Every form of `s` with its <placeholders> filled in."""
    m = re.search(r"<(?=[A-Za-z'\"])", s)
    if m is None:
        return [s]
    depth = 0
    for i in range(m.start(), len(s)):
        depth += (s[i] == "<") - (s[i] == ">")
        if depth == 0:
            break
    else:
        raise NotParsed(f"a placeholder never ends: {s!r}")
    inner, rest = s[m.start() + 1 : i], _fill(s[i + 1 :])
    choices = [c.strip() for c in _split_top(inner, "|")]
    # <slack|telegram>, <terminal:<id> | bot:<name>>: one of these; <path|-> and <id|new> too
    if len(choices) == 1 or any(" " in c for c in choices):
        filled = [SAMPLE]
    else:
        filled = [
            f if "<" in c or re.fullmatch(r"[a-z_-]+", c) and c not in ("id", "path") else SAMPLE
            for c in choices
            for f in _fill(c)
        ]
    return [s[: m.start()] + f + r for f in filled for r in rest]


def _outside_quotes(s: str) -> Iterator[tuple[int, str]]:
    quote = ""
    for i, ch in enumerate(s):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        else:
            yield i, ch


def argvs(example: str) -> list[list[str]]:
    out = []
    for s in _fill(" ".join(example.split())):
        # the shell's part of a line: redirects, `&`, a following command
        stops = [
            i
            for i, ch in _outside_quotes(s)
            if ch in "&;>" or ch == "|" and s[i - 1 : i + 2].strip() != s[i - 1 : i + 2]
        ]
        s = re.sub(r"\s\d?$", "", s[: stops[0]]) if stops else s
        brackets = {i for i, ch in _outside_quotes(s) if ch in "[]"}
        s = "".join(ch for i, ch in enumerate(s) if i not in brackets)
        bars = {i for i, ch in _outside_quotes(s) if ch == "|"}
        s = "".join("\0" if i in bars else ch for i, ch in enumerate(s))
        # a bare ... stands for more options; '...' is a value
        dots = {
            i + k for i, ch in _outside_quotes(s) if s[i : i + 4].strip() == "..." for k in range(3)
        }
        words = shlex.split("".join(ch for i, ch in enumerate(s) if i not in dots))
        out += [list(x) for x in itertools.product(*(w.split("\0") for w in words))]
    return out


def _parse(parser: argparse.ArgumentParser, words: list[str], example: str) -> None:
    try:
        parser.parse_args(words)
        return
    except NotParsed as e:
        # a placeholder for one of a few fixed values: `--offer <service>`, `pepo <command>`
        # (newer Pythons quote the choices: choose from 'rpc', ...)
        m = re.match(
            rf"argument ([-<\w>]+): invalid choice: '{SAMPLE}' \(choose from '?(\w+)", str(e)
        )
        if m is None:
            raise
        option, first = m.groups()
        if option.startswith("--") and f"{option} <" in example:
            words = [first if words[i - 1] == option else w for i, w in enumerate(words)]
        elif option in example:
            words, parser = words[: words.index(SAMPLE)], LOOSE
        else:
            raise
    parser.parse_args(words)


def problems(example: str, *, whole: bool) -> list[str]:
    """What the real parser says against `example`, in each of its forms."""
    found = []
    more = any(example[i : i + 4].strip() == "..." for i, _ in _outside_quotes(example))
    parser = STRICT if whole and not more else LOOSE
    for argv in argvs(example):
        assert argv[0] == "pepo", example
        try:
            _parse(parser, [w for w in argv[1:] if w not in ("--help", "-h")], example)
        except NotParsed as e:
            # a sentence may name an option without its value; the option itself exists
            if whole or "expected one argument" not in str(e):
                found.append(f"{shlex.join(argv)}: {e}")
        except SystemExit as e:
            found.append(f"{shlex.join(argv)}: exits {e.code}")
    return found


# ------------------------------------------------------------------ text -> examples

FENCE = re.compile(r"^[ \t]*```\w*\n(.*?)^[ \t]*```", re.S | re.M)
CODE = re.compile(r"`([^`]+)`")


def blocks(text: str) -> list[str]:
    """Commands that are a line of a code block."""
    return [
        line.strip()
        for block in FENCE.findall(text)
        for line in block.splitlines()
        if line.strip().startswith("pepo ")
    ]


def mentions(text: str) -> list[str]:
    """`code` in sentences."""
    return [" ".join(c.split()) for c in CODE.findall(FENCE.sub("", text))]


# a command without backticks, as `next` gives it: the command and its options
BARE = re.compile(
    r"pepo orchestration [a-z-]+(?: --[a-z-]+(?: (?!--)(?:\"[^\"]*\"|'[^']*'|\S+))?)*"
)


def is_command(code: str) -> bool:
    return re.match(r"pepo [a-z<]", code) is not None


def check(name: str, text: str, *, least: int) -> None:
    """Every command in `text` parses; `least` guards against an extraction that finds nothing."""
    whole = blocks(text)
    part = [c for c in mentions(text) if is_command(c)]
    assert len(whole) + len(part) >= least, f"{name}: only {len(whole)} + {len(part)} commands"
    bad = [p for c in whole for p in problems(c, whole=True)]
    bad += [p for c in part for p in problems(c, whole=False)]
    assert not bad, f"{name} names commands pepo does not have:\n" + "\n".join(bad)


# ------------------------------------------------------------------ the checker itself


@pytest.mark.parametrize(
    "example",
    [
        "pepo orchestration worker-strat --task <task_id>",
        "pepo orchestration worker-start --task <task_id> --chat <id>",
        "pepo orchestration worker-start --task <task_id> --surface window",
        "pepo orchestration send --to bot:<name> --type question|demand --subject 'x'",
        "pepo orchestration send --to bot:<name>",  # a whole command needs --subject
        "pepo orchestration worker-start --item <path>/x --task 1",
        "pepo orchestration task-list --rea",  # a shortened flag
        "pepo bot chatz",
        "pepo orchestration worker-retain --dispatch <id>",
    ],
)
def test_a_command_that_does_not_exist_is_found(example):
    assert problems(example, whole=True)


def test_examples_become_argv():
    assert argvs('pepo a --x "<a b>" [--t q|w] >"$d/w1.out" 2>"$d/w1.err" & p1=$!') == [
        ["pepo", "a", "--x", "1", "--t", "q"],
        ["pepo", "a", "--x", "1", "--t", "w"],
    ]
    assert argvs("pepo s --to <terminal:<id> | bot:<name>> --deps '[\"<t>\"]' ...") == [
        ["pepo", "s", "--to", "terminal:1", "--deps", '["1"]'],
        ["pepo", "s", "--to", "bot:1", "--deps", '["1"]'],
    ]
    assert argvs("pepo bot list|show") == [["pepo", "bot", "list"], ["pepo", "bot", "show"]]
    assert problems("pepo orchestration send --to x", whole=False) == []
    assert problems("pepo orchestration send --tow x", whole=False)


# ------------------------------------------------------------------ guides

SKILL_FILES = {
    "pepo-cli/SKILL.md": 3,
    "pepo-cli/GUIDE.md": 40,
    "pepo-orchestration/SKILL.md": 2,
    "pepo-orchestration/GUIDE.md": 10,
    "pepo-orchestration/references/coordinator-loop.md": 11,
    "pepo-orchestration/references/messaging-and-gates.md": 8,
    "pepo-orchestration/references/parallel-start.md": 3,
    "pepo-orchestration/references/recovery-and-cleanup.md": 13,
    "pepo-orchestration/references/worker-teardown.md": 2,
}


def test_every_skill_file_is_checked():
    files = {str(p.relative_to(library.DATA)) for p in library.DATA.rglob("*.md")}
    assert files == set(SKILL_FILES)


@pytest.mark.parametrize("name", SKILL_FILES)
def test_skill_files(name):
    text = (library.DATA / name).read_text()
    check(name, text, least=SKILL_FILES[name])
    # a guide also says `worker-read --dispatch <id>` or `--keep-open` for short
    short = [c for c in mentions(text) if not is_command(c)]
    bad = []
    for c in short:
        first = re.split(r"[\s|]", c)[0]
        if first in ORCHESTRATION and "orchestration" in name:
            bad += problems(f"pepo orchestration {c}", whole=False)
        elif first in GROUPS and " " in c:
            bad += problems(f"pepo {c}", whole=False)
        elif first.startswith("--") and first.split("=")[0] not in EVERY_OPTION:
            bad.append(c)
    assert not bad, bad


def test_guides_cover_what_docs_07_asks():
    guide = library.guide("pepo-orchestration", full=True)
    for words in (
        "follow-up Task",
        "--keep-open",
        "--interrupt",
        "pepo orchestration deny --dispatch",
        "--retry-of <dispatch_id>",
        "pepo orchestration gate-create",
        "pepo orchestration worker-read",
        "pepo terminal send",
        "In a bot chat, run each `pepo` command as its own Bash call",
        "--retry-request",
    ):
        assert words in guide, words
    assert "| `pepo orchestration` |" in library.guide("pepo-cli")


def test_approve_is_never_told_outside_mail(capsys):
    """Only the mail about a prompt names it, and only when the user's setting is on."""
    for p in library.DATA.rglob("*.md"):
        assert not re.search(r"orchestration approve|`approve", p.read_text()), p
    for agent in ("claude", "codex"):
        assert "orchestration approve" not in bot_preamble(agent)
    with pytest.raises(SystemExit):
        build_parser().parse_args(["orchestration", "--help"])
    assert not re.search(r"^\s+approve\b", capsys.readouterr().out, re.M)
    with pytest.raises(SystemExit):
        build_parser().parse_args(["orchestration", "aprove"])
    err = capsys.readouterr().err
    assert "deny" in err and not re.search(r"\bapprove\b", err)
    assert "approve" in ORCHESTRATION


# ------------------------------------------------------------------ preambles


def bot_preamble(agent: str) -> str:
    return preamble.build_bot_preamble(name="scout", agent=agent, soul=None, memory=None)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_bot_preamble(agent):
    check(f"bot preamble ({agent})", bot_preamble(agent), least=30)


def test_bot_first_run():
    check("first run", preamble.first_run_message(), least=2)


@pytest.mark.parametrize("unread", [False, True])
@pytest.mark.parametrize("chat", [False, True])
def test_worker_preamble(chat, unread):
    text = orch_text.build_dispatch_preamble(
        task_id="task_1", dispatch_id="dsp_1", task_spec="do it", chat=chat, unread_mail=unread
    )
    assert len(blocks(text)) == (3 if chat else 4)
    check("worker preamble", text, least=4 if chat else 5)


def test_stop_texts_and_mail():
    for reason in orch_text.WORKER_STOP_SUBJECTS:
        text = orch_text.describe_stop(
            reason, task_id="task_1", dispatch_id="dsp_1", last_output="x"
        )
        check(f"stop text ({reason})", text, least=0 if reason == "start-failed" else 1)
    check("mail pointer", orch_text.format_message_pointer(1, ["msg_1"]), least=1)
    msg = Message(
        id="msg_1", seq=1, from_handle="terminal:t", to_handle="chat:c", subject="s", created_at=1
    )
    reply = re.search(r"\[Reply: (pepo .*)\]", orch_text.format_message_banner(msg))
    assert reply and problems(reply.group(1), whole=True) == []


def test_group_turn_and_connector_prompts():
    original = BotGroupMessage.model_construct(seq=1, text="hi")
    body = groups_context.turn_body(
        room_name="r", bot_name="scout", context="c", original=original, handoff_from="ana"
    )
    check("group turn", body, least=1)
    from pepo.connectors.prompt import build_prompt

    for kind in ("slack", "telegram", "linear", "github"):
        msg = IncomingMessage(
            place=Place(connector_id="c", kind=kind, channel="C1"),
            person=Person(kind=kind, id="U1"),
            text="hello",
            connector_id="c",
            bot_id="bot_1",
            message_id="1",
            at=1,
        )
        for owner in (True, False):  # names no command today; any it gets is checked
            check(f"{kind} prompt", build_prompt(msg, owner=owner), least=0)


# ------------------------------------------------------------------ every other string


def _names_pepo(value: ast.expr) -> bool:
    return isinstance(value, ast.Name) and value.id in ("CLI", "PEPO_CLI", "PEPO", "cli")


def literals(path: Path) -> Iterator[tuple[int, str]]:
    """The string literals of a module, without docstrings; f-string values get the sample."""
    tree = ast.parse(path.read_text())
    inner: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            inner.add(id(node.value))
        elif isinstance(node, ast.JoinedStr):
            inner |= {id(v) for v in node.values}
    for node in ast.walk(tree):
        if id(node) in inner:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            yield (
                node.lineno,
                "".join(
                    str(v.value)
                    if isinstance(v, ast.Constant)
                    else "pepo"
                    if isinstance(v, ast.FormattedValue) and _names_pepo(v.value)
                    else SAMPLE
                    for v in node.values
                ),
            )


def test_every_command_in_a_message_of_pepo():
    """Errors, `next` hints, help, item mail, prompts: any literal in src/pepo that puts a command
    in backticks, or gives one bare (`next="pepo orchestration ..."`)."""
    found: dict[str, int] = {}
    bad = []
    for path in sorted(SRC.rglob("*.py")):
        name = str(path.relative_to(SRC))
        if name == "orchestration/text.py":
            continue  # its options come in as one value ({ids}); the tests above call it
        for line, value in literals(path):
            commands = [c for c in mentions(value) if is_command(c)]
            commands += [m.rstrip(".,;:") for m in BARE.findall(CODE.sub("", value))]
            for c in commands:
                if c.startswith("pepo tui reflow"):
                    continue  # doctor quotes an old hook that fails, so that it can be removed
                found[name] = found.get(name, 0) + 1
                bad += [f"{name}:{line}: {p}" for p in problems(c, whole=False)]
    assert not bad, "\n".join(bad)
    assert sum(found.values()) >= 100, found
    for name in (
        "bots/items.py",
        "bots/items_mail.py",
        "bots/look_around.py",
        "bots/preamble.py",
        "bots/tidy_up.py",
        "cli/orchestration/transport.py",
        "orchestration/gates.py",
        "orchestration/receipts.py",
        "orchestration/runs.py",
        "orchestration/settlement.py",
    ):
        assert found.get(name), f"no command found in {name}"
    assert policy and look_around and tidy_up  # imported so a rename of these fails here


# ------------------------------------------------------------------ the checks after parsing


def _orchestration_examples() -> list[str]:
    sources = [p.read_text() for p in library.DATA.rglob("*.md")]
    sources += [
        orch_text.build_dispatch_preamble(
            task_id="task_1", dispatch_id="dsp_1", task_spec="do it", chat=False
        )
    ]
    return [c for s in sources for c in blocks(s) if c.startswith("pepo orchestration ")]


def test_whole_examples_get_as_far_as_the_daemon(tmp_path, monkeypatch, capsys):
    """An example can parse and still be refused (`--effort` without `--model`). Every whole one
    must pass the CLI's own checks and reach the call."""
    from pepo.cli import project, worktree
    from pepo.cli.main import main
    from pepo.cli.orchestration import transport

    class Sent(Exception):
        pass

    def rpc(method, params, timeout):
        if method == "orchestration.run-current":
            return {"run": {"id": "run_1"}}
        raise Sent(method)

    monkeypatch.setattr(transport, "rpc", rpc)
    monkeypatch.setattr(project, "resolve_project", lambda ref: {"id": ref})
    monkeypatch.setattr(worktree, "resolve_worktree", lambda ref: {"id": ref})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PEPO_WORKTREE_ID", "wt_here")  # `--worktree current` in a pepo terminal
    for name in ("1", "w1.md", "w2.md"):
        (tmp_path / name).write_text("text")
    sent: dict[str, int] = {}
    for example in _orchestration_examples():
        for argv in argvs(example):
            # `1` stands for a request id too, which has a fixed shape
            words = [
                "req_1" if i and argv[i - 1] == "--retry-request" else w for i, w in enumerate(argv)
            ]
            try:
                main(words[1:])
            except Sent as e:
                sent[str(e)] = sent.get(str(e), 0) + 1
            except SystemExit:
                pytest.fail(f"{example}\n{capsys.readouterr().err}")
            else:
                pytest.fail(f"{example}: sent nothing")
    assert sum(sent.values()) >= 35 and len(sent) >= 14, sent

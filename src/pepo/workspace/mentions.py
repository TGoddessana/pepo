"""@mention completion for pull request comments (contracts v2.14, docs/09-p4.html "PR 페이지").
v2.11 left it out. orca's comment box offers people as soon as an `@` is typed
(tmp/orca/src/renderer/src/components/pull-request-page/mentions/: query.ts, options.ts,
textarea.tsx, and components/github/github-mention-option-filter.ts). The rules here are orca's;
the terminal form is a list opened with Tab while the caret sits in a mention.

- where a mention starts (query.ts:3-13): an `@` at the start, or after white space, an opening
  bracket or a comma (also the CJK and Arabic ones), followed by letters, marks, digits, `_` or
  `-` up to the caret. Names outside ASCII count, so `@김철` and `@josé` find people by name;
- who is offered (options.ts:10-63), in this order and once each: the pull request's author, the
  people who commented or reviewed, the participants, then everyone who can be assigned in the
  repository. `ghost` (a deleted account) is never offered;
- the match (github-mention-option-filter.ts:19-37): the typed text anywhere in the login or the
  name, compared in NFC and lower case, eight people at most; a query over 2 KiB matches nobody;
- what is inserted (textarea.tsx:57-70): `@login`, and a space unless white space follows.
"""

from __future__ import annotations

import unicodedata
from typing import Any

OPTION_LIMIT = 8  # GITHUB_MENTION_OPTION_LIMIT
QUERY_MAX_BYTES = 2 * 1024  # GITHUB_MENTION_QUERY_MAX_BYTES
_COMMAS = ",、，،"
SOURCES = ("author", "commenter", "participant", "team")


def _query_char(ch: str) -> bool:
    return ch in "_-" or unicodedata.category(ch)[0] in "LMN"


def _boundary(ch: str) -> bool:
    return ch.isspace() or ch in _COMMAS or unicodedata.category(ch) == "Ps"


def find_query(value: str, caret: int) -> tuple[int, str] | None:
    """(the index of the `@`, what is typed after it) when the caret sits in a mention."""
    before = value[: max(0, caret)]
    i = len(before)
    while i > 0 and _query_char(before[i - 1]):
        i -= 1
    if i == 0 or before[i - 1] != "@":
        return None
    at = i - 1
    if at > 0 and not _boundary(before[at - 1]):
        return None
    return at, before[i:]


def _fold(text: str | None) -> str:
    return unicodedata.normalize("NFC", text or "").lower()


def filter_options(
    options: list[dict[str, Any]], query: str, limit: int = OPTION_LIMIT
) -> list[dict[str, Any]]:
    if query and len(query.encode()) > QUERY_MAX_BYTES:
        return []
    wanted = _fold(query)
    if not wanted:
        return options[:limit]
    return [
        o for o in options if wanted in _fold(o.get("login")) or wanted in _fold(o.get("name"))
    ][:limit]


def build_options(
    pr: dict[str, Any], participants: list[dict[str, Any]], assignable: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Everyone who can be mentioned on this pull request, each once, in orca's order."""
    seen: dict[str, dict[str, Any]] = {}

    def add(login: Any, source: str, name: Any = None) -> None:
        if not isinstance(login, str) or not login or login == "ghost":
            return
        known = seen.get(login.lower())
        if known is not None:
            if not known.get("name") and isinstance(name, str) and name:
                known["name"] = name
            return
        seen[login.lower()] = {
            "login": login,
            "name": name if isinstance(name, str) and name else None,
            "source": source,
        }

    author = pr.get("author")
    add(
        author.get("login") if isinstance(author, dict) else author,
        "author",
        author.get("name") if isinstance(author, dict) else None,
    )
    for item in [*(pr.get("comments") or []), *(pr.get("reviews") or [])]:
        who = item.get("author") if isinstance(item, dict) else None
        add(
            who.get("login") if isinstance(who, dict) else who,
            "commenter",
            who.get("name") if isinstance(who, dict) else None,
        )
    for user in participants:
        add(user.get("login"), "participant", user.get("name"))
    for user in assignable:
        add(user.get("login"), "team", user.get("name"))
    return list(seen.values())


def insert(value: str, caret: int, at: int, login: str) -> tuple[str, int]:
    """The text with the mention completed, and where the caret goes."""
    after = value[caret:]
    suffix = "" if after[:1].isspace() else " "
    inserted = f"@{login}{suffix}"
    return value[:at] + inserted + after, at + len(inserted)


async def options(gh: Any, wt: Any, pr: dict[str, Any]) -> dict[str, Any]:
    """workspace.review action "mentions"."""
    import json

    participants: list[dict[str, Any]] = []
    number = pr.get("number")
    if number:
        try:
            raw = await gh(wt, "pr", "view", str(number), "--json", "participants")
            participants = [
                p for p in json.loads(raw or "{}").get("participants") or [] if isinstance(p, dict)
            ]
        except Exception:
            participants = []  # an older gh without the field: the other sources still answer
    assignable: list[dict[str, Any]] = []
    try:
        raw = await gh(
            wt,
            "api",
            "repos/{owner}/{repo}/assignees?per_page=100",
            "--paginate",
            "--jq",
            ".[] | {login: .login, name: .name}",
        )
        for line in (raw or "").splitlines():
            if line.strip():
                row = json.loads(line)
                if isinstance(row, dict):
                    assignable.append(row)
    except Exception:
        assignable = []
    return {"options": build_options(pr, participants, assignable)}

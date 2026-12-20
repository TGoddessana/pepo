"""A fake Linear GraphQL API on 127.0.0.1 for tests (P3 lane M).

    async with FakeLinear(api_key="lin_api_...") as lin:      # random port
        monkeypatch.setenv("PEPO_LINEAR_API_URL", lin.url)
        issue = lin.add_issue("ENG", "Crash on save", creator="maya")
        lin.add_label(issue, "bot:scout", actor="maya")
        lin.add_comment(issue, "@scout please look", user="maya")
        lin.posted()                                          # comments made with commentCreate

It answers the operations pepo sends, matched by operation name: Viewer, UpdatedIssues,
LabeledIssues, NewComments, CommentCreate. Filters it understands: updatedAt.gt, team.key.in,
labels.name.eqIgnoreCase, state.type.nin, and for comments issue.team.key.in. Nodes come back
whole (no field selection). Times are ISO with milliseconds from a clock that never goes back.
A wrong Authorization header gets Linear's AUTHENTICATION_ERROR; fail_next() fails one call.
"""

from __future__ import annotations

import itertools
import re
import time
from datetime import UTC, datetime
from typing import Any

from aiohttp import web

ORG = {"id": "org-acme", "name": "Acme", "urlKey": "acme"}


def _iso(ms: int) -> str:
    return (
        datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"
    )


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


class FakeLinear:
    def __init__(self, api_key: str = "lin_api_" + "x" * 40, viewer: str = "owner"):
        self.api_key = api_key
        self.users: dict[str, dict[str, Any]] = {}
        self.viewer = self.add_user(viewer)
        self.issues: dict[str, dict[str, Any]] = {}
        self.comments: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []
        self.calls: list[str] = []  # operation names, in order
        self.page_size = 50
        self._fail: list[tuple[str, int, dict[str, Any]]] = []
        self._ids = itertools.count(1)
        self._numbers: dict[str, int] = {}
        self._clock = int(time.time() * 1000)
        self._answered = 0
        self._runner: web.AppRunner | None = None
        self.url = ""

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> FakeLinear:
        app = web.Application()
        app.router.add_post("/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f"http://127.0.0.1:{port}/graphql"
        return self

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    async def __aenter__(self) -> FakeLinear:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    def env(self) -> dict[str, str]:
        return {"PEPO_LINEAR_API_URL": self.url}

    # ------------------------------------------------------------- state helpers

    def now(self) -> str:
        """Real time, unique per item, never back, and always after the last answered request:
        a client that read "now" before a call never sees a later item in the same millisecond.
        Waits a moment rather than stamp anything in the future."""
        t = max(int(time.time() * 1000), self._clock + 1, self._answered + 1)
        while int(time.time() * 1000) < t:
            time.sleep(0.0005)
        self._clock = t
        return _iso(t)

    def add_user(self, handle: str) -> dict[str, Any]:
        if handle not in self.users:
            self.users[handle] = {
                "id": f"user-{handle}",
                "name": handle.title(),
                "displayName": handle,
            }
        return self.users[handle]

    def add_issue(
        self,
        team: str,
        title: str,
        description: str = "",
        *,
        creator: str = "maya",
        labels: list[str] | None = None,
        state: tuple[str, str] = ("Todo", "unstarted"),
    ) -> dict[str, Any]:
        n = self._numbers.get(team, 0) + 1
        self._numbers[team] = n
        stamp = self.now()
        ident = f"{team}-{n}"
        issue = {
            "id": f"iss-{next(self._ids)}",
            "identifier": ident,
            "title": title,
            "description": description,
            "url": f"https://linear.app/{ORG['urlKey']}/issue/{ident}",
            "createdAt": stamp,
            "updatedAt": stamp,
            "creator": self.add_user(creator),
            "team": {"id": f"team-{team}", "key": team},
            "state": {"name": state[0], "type": state[1]},
            "labels": {"nodes": [{"name": x} for x in labels or []]},
            "history": {"nodes": []},
        }
        self.issues[issue["id"]] = issue
        return issue

    def _history(self, issue: dict[str, Any], actor: str, **change: Any) -> dict[str, Any]:
        stamp = self.now()
        issue["updatedAt"] = stamp
        h = {
            "createdAt": stamp,
            "actor": self.add_user(actor),
            "fromState": None,
            "toState": None,
            "toAssignee": None,
            "addedLabels": [],
            **change,
        }
        issue["history"]["nodes"].insert(0, h)  # newest first, like Linear
        return h

    def add_label(self, issue: dict[str, Any], label: str, *, actor: str = "maya") -> None:
        if all(x["name"] != label for x in issue["labels"]["nodes"]):
            issue["labels"]["nodes"].append({"name": label})
        self._history(issue, actor, addedLabels=[{"name": label}])

    def move(
        self, issue: dict[str, Any], name: str, kind: str = "started", *, actor: str = "maya"
    ) -> None:
        old = issue["state"]
        issue["state"] = {"name": name, "type": kind}
        self._history(issue, actor, fromState={"name": old["name"]}, toState={"name": name})

    def assign(self, issue: dict[str, Any], user: str, *, actor: str = "maya") -> None:
        self._history(issue, actor, toAssignee=self.add_user(user))

    def add_comment(self, issue: dict[str, Any], body: str, *, user: str | None = "maya") -> dict:
        stamp = self.now()
        issue["updatedAt"] = stamp
        c = {
            "id": f"cmt-{next(self._ids)}",
            "body": body,
            "url": f"{issue['url']}#comment-{len(self.comments)}",
            "createdAt": stamp,
            "updatedAt": stamp,
            "user": self.add_user(user) if user else None,
            "issue": {k: issue[k] for k in ("id", "identifier", "title", "url", "team")},
        }
        self.comments.append(c)
        return c

    def edit_comment(self, c: dict[str, Any], body: str) -> None:
        c["body"] = body
        c["updatedAt"] = self.now()

    def posted(self) -> list[dict[str, Any]]:
        return list(self.posts)

    def fail_next(
        self, op: str, status: int = 400, code: str = "RATELIMITED", message: str = ""
    ) -> None:
        """The next call of operation `op` fails with Linear's error shape."""
        err = {"message": message or code.lower(), "extensions": {"code": code}}
        self._fail.append((op, status, err))

    # ------------------------------------------------------------- GraphQL

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        query = body.get("query") or ""
        op = body.get("operationName")
        if not op:
            m = re.search(r"(?:query|mutation)\s+(\w+)", query)
            op = m.group(1) if m else ""
        self.calls.append(op)
        self._answered = int(time.time() * 1000)
        for i, (name, status, err) in enumerate(self._fail):
            if name == op:
                del self._fail[i]
                return web.json_response({"errors": [err]}, status=status)
        if request.headers.get("Authorization") != self.api_key:
            err = {
                "message": "Authentication required, not authenticated",
                "extensions": {"code": "AUTHENTICATION_ERROR"},
            }
            return web.json_response({"errors": [err]}, status=400)
        v = body.get("variables") or {}
        if op == "Viewer":
            return web.json_response({"data": {"viewer": {**self.viewer, "organization": ORG}}})
        if op in ("UpdatedIssues", "LabeledIssues"):
            items = [i for i in self.issues.values() if self._issue_ok(i, v.get("filter") or {})]
            items.sort(key=lambda i: i["updatedAt"], reverse=True)
            return web.json_response({"data": {"issues": self._page(items, v.get("after"))}})
        if op == "NewComments":
            filt = v.get("filter") or {}
            items = [c for c in self.comments if self._comment_ok(c, filt)]
            items.sort(key=lambda c: c["updatedAt"], reverse=True)
            return web.json_response({"data": {"comments": self._page(items, v.get("after"))}})
        if op in ("BoardIssue", "BoardTeamStates", "BoardIssueUpdate"):
            return web.json_response(self._board(op, v))
        if op == "CommentCreate":
            inp = v.get("input") or {}
            issue = self.issues.get(inp.get("issueId", ""))
            if issue is None:
                err = {
                    "message": "Entity not found: Issue",
                    "extensions": {"code": "INVALID_INPUT"},
                }
                return web.json_response({"errors": [err]}, status=400)
            c = self.add_comment(issue, inp.get("body") or "", user=self.viewer["displayName"])
            self.posts.append({"issue": issue["identifier"], "body": c["body"], "id": c["id"]})
            ok = {"success": True, "comment": {"id": c["id"], "url": c["url"]}}
            return web.json_response({"data": {"commentCreate": ok}})
        err = {"message": f"unknown operation {op}", "extensions": {"code": "GRAPHQL_VALIDATION"}}
        return web.json_response({"errors": [err]}, status=400)

    # ------------------------------------------------------------- workspace board (P4)

    def states_of(self, team: str) -> list[dict[str, Any]]:
        """A team's workflow states. Tests may replace or extend the list (same name twice)."""
        if not hasattr(self, "team_states"):
            self.team_states: dict[str, list[dict[str, Any]]] = {}
            self.updates: list[tuple[str, str]] = []
        if team not in self.team_states:
            self.team_states[team] = [
                {"id": f"state-{team}-{n}", "name": name, "type": kind}
                for n, (name, kind) in enumerate(
                    [
                        ("Todo", "unstarted"),
                        ("In Progress", "started"),
                        ("In Review", "started"),
                        ("Done", "completed"),
                    ]
                )
            ]
        return self.team_states[team]

    def _board(self, op: str, v: dict[str, Any]) -> dict[str, Any]:
        wanted = str(v.get("id") or "")
        if op == "BoardTeamStates":
            team = wanted.removeprefix("team-")
            return {"data": {"team": {"states": {"nodes": self.states_of(team)}}}}
        issue = next(
            (
                i
                for i in self.issues.values()
                if wanted in (i["id"], i["identifier"]) or wanted.upper() == i["identifier"]
            ),
            None,
        )
        if issue is None:
            return {"data": {"issue": None} if op == "BoardIssue" else {"issueUpdate": None}}
        states = self.states_of(issue["team"]["key"])
        if op == "BoardIssueUpdate":
            state = next(
                (s for s in states if s["id"] == (v.get("input") or {}).get("stateId")), None
            )
            if state is None:
                return {"data": {"issueUpdate": {"success": False, "issue": None}}}
            issue["state"] = {"name": state["name"], "type": state["type"]}
            issue["updatedAt"] = self.now()
            self.updates.append((issue["identifier"], state["name"]))
        current = next(
            (s for s in states if s["name"] == issue["state"]["name"]),
            {"id": "state-unknown", **issue["state"]},
        )
        shown = {**issue, "state": current}
        if op == "BoardIssueUpdate":
            return {"data": {"issueUpdate": {"success": True, "issue": shown}}}
        return {"data": {"issue": shown}}

    def _issue_ok(self, issue: dict[str, Any], f: dict[str, Any]) -> bool:
        if gt := (f.get("updatedAt") or {}).get("gt"):
            if _ms(issue["updatedAt"]) <= _ms(gt):
                return False
        if keys := ((f.get("team") or {}).get("key") or {}).get("in"):
            if issue["team"]["key"] not in keys:
                return False
        if want := ((f.get("labels") or {}).get("name") or {}).get("eqIgnoreCase"):
            names = {x["name"].lower() for x in issue["labels"]["nodes"]}
            if want.lower() not in names:
                return False
        if nin := ((f.get("state") or {}).get("type") or {}).get("nin"):
            if issue["state"]["type"] in nin:
                return False
        return True

    def _comment_ok(self, c: dict[str, Any], f: dict[str, Any]) -> bool:
        if gt := (f.get("updatedAt") or {}).get("gt"):
            if _ms(c["updatedAt"]) <= _ms(gt):
                return False
        keys = (((f.get("issue") or {}).get("team") or {}).get("key") or {}).get("in")
        return not keys or c["issue"]["team"]["key"] in keys

    def _page(self, items: list[dict[str, Any]], after: str | None) -> dict[str, Any]:
        start = int(after) if after else 0
        chunk = items[start : start + self.page_size]
        more = start + self.page_size < len(items)
        return {
            "nodes": chunk,
            "pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page_size)},
        }

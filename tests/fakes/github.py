"""A fake GitHub REST API on 127.0.0.1 for tests (P3 lane M). The connector never talks HTTP
itself: it runs `gh api`, and tests point PEPO_GH_BIN at tools/fake-gh, which forwards to this
server (env PEPO_FAKE_GH_URL).

    async with FakeGitHub(login="owner") as gh:        # starts on a random port
        monkeypatch.setenv(...) for k, v in gh.env().items()
        gh.add_repo("acme/web")
        issue = gh.add_issue("acme/web", "Crash on save", user="maya")
        gh.add_label("acme/web", issue["number"], "bot:scout", actor="maya")
        gh.add_comment("acme/web", 1, "@scout please look", user="maya")
        gh.posted("acme/web")                           # comments created through the API

Only the endpoints lane M uses: user, notifications, repos/{o}/{r}/issues (list, one),
issues/{n}/events, issues/events, issues/comments (list, one), issues/{n}/comments (POST),
pulls/comments. Times are whole seconds like GitHub's, from a clock that never goes back.
fail_next() makes the next matching request fail the way GitHub does (rate limit, 404 ...).
"""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web

FAKE_GH = Path(__file__).resolve().parents[2] / "tools" / "fake-gh"
API = "https://api.github.com"
WEB = "https://github.com"


def _iso(sec: int) -> str:
    return datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sec(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


@dataclass
class _Repo:
    name: str
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    comments: list[dict[str, Any]] = field(default_factory=list)
    review_comments: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    next_number: int = 1


class FakeGitHub:
    def __init__(self, login: str = "owner"):
        self.login = login
        self.signed_in = True
        self.repos: dict[str, _Repo] = {}
        self.notifications: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []  # (method, path with query)
        self.posts: list[dict[str, Any]] = []  # comments created through the API
        self._fail: list[tuple[str, int, str]] = []
        self._ids = itertools.count(1000)
        self._clock = int(time.time())
        self._runner: web.AppRunner | None = None
        self.url = ""

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> FakeGitHub:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    async def __aenter__(self) -> FakeGitHub:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    def env(self) -> dict[str, str]:
        """What a connector (or a daemon) needs to reach this server."""
        return {"PEPO_GH_BIN": str(FAKE_GH), "PEPO_FAKE_GH_URL": self.url}

    # ------------------------------------------------------------- state helpers

    def now(self) -> str:
        self._clock = max(self._clock + 1, int(time.time()))
        return _iso(self._clock)

    def add_repo(self, name: str) -> _Repo:
        return self.repos.setdefault(name, _Repo(name))

    def _user(self, login: str, kind: str = "User") -> dict[str, Any]:
        return {"login": login, "id": abs(hash(login)) % 10**8, "type": kind}

    def add_issue(
        self,
        repo: str,
        title: str,
        body: str = "",
        *,
        user: str = "maya",
        labels: list[str] | None = None,
        pr: bool = False,
    ) -> dict[str, Any]:
        r = self.add_repo(repo)
        n = r.next_number
        r.next_number += 1
        stamp = self.now()
        kind = "pull" if pr else "issues"
        issue: dict[str, Any] = {
            "id": next(self._ids),
            "number": n,
            "title": title,
            "body": body,
            "state": "open",
            "user": self._user(user),
            "labels": [{"name": x} for x in labels or []],
            "created_at": stamp,
            "updated_at": stamp,
            "html_url": f"{WEB}/{repo}/{kind}/{n}",
            "url": f"{API}/repos/{repo}/issues/{n}",
        }
        if pr:
            issue["pull_request"] = {"url": f"{API}/repos/{repo}/pulls/{n}"}
        r.issues[n] = issue
        return issue

    def add_event(self, repo: str, number: int, event: str, *, actor: str, **extra: Any) -> dict:
        r = self.repos[repo]
        issue = r.issues[number]
        stamp = self.now()
        issue["updated_at"] = stamp
        ev = {
            "id": next(self._ids),
            "event": event,
            "actor": self._user(actor),
            "created_at": stamp,
            "issue": issue,
            **extra,
        }
        r.events.append(ev)
        return ev

    def add_label(self, repo: str, number: int, label: str, *, actor: str = "maya") -> dict:
        issue = self.repos[repo].issues[number]
        if all(x["name"] != label for x in issue["labels"]):
            issue["labels"].append({"name": label})
        return self.add_event(repo, number, "labeled", actor=actor, label={"name": label})

    def assign(self, repo: str, number: int, assignee: str, *, actor: str = "maya") -> dict:
        return self.add_event(repo, number, "assigned", actor=actor, assignee=self._user(assignee))

    def request_review(self, repo: str, number: int, reviewer: str, *, actor: str = "maya"):
        return self.add_event(
            repo, number, "review_requested", actor=actor, requested_reviewer=self._user(reviewer)
        )

    def merge(self, repo: str, number: int, *, actor: str = "maya") -> None:
        self.repos[repo].issues[number]["state"] = "closed"
        self.add_event(repo, number, "merged", actor=actor)
        self.add_event(repo, number, "closed", actor=actor)

    def close(self, repo: str, number: int, *, actor: str = "maya") -> None:
        self.repos[repo].issues[number]["state"] = "closed"
        self.add_event(repo, number, "closed", actor=actor)

    def add_comment(
        self, repo: str, number: int, body: str, *, user: str = "maya", app: bool = False
    ) -> dict[str, Any]:
        r = self.repos[repo]
        issue = r.issues[number]
        cid = next(self._ids)
        stamp = self.now()
        issue["updated_at"] = stamp
        c = {
            "id": cid,
            "body": body,
            "user": self._user(user, "Bot" if app else "User"),
            "created_at": stamp,
            "updated_at": stamp,
            "issue_url": f"{API}/repos/{repo}/issues/{number}",
            "html_url": f"{issue['html_url']}#issuecomment-{cid}",
            "url": f"{API}/repos/{repo}/issues/comments/{cid}",
        }
        r.comments.append(c)
        return c

    def edit_comment(self, repo: str, cid: int, body: str) -> None:
        for c in self.repos[repo].comments:
            if c["id"] == cid:
                c["body"] = body
                c["updated_at"] = self.now()

    def add_review_comment(
        self, repo: str, number: int, body: str, *, user: str = "maya"
    ) -> dict[str, Any]:
        r = self.repos[repo]
        cid = next(self._ids)
        stamp = self.now()
        c = {
            "id": cid,
            "body": body,
            "user": self._user(user),
            "created_at": stamp,
            "updated_at": stamp,
            "pull_request_url": f"{API}/repos/{repo}/pulls/{number}",
            "html_url": f"{WEB}/{repo}/pull/{number}#discussion_r{cid}",
            "url": f"{API}/repos/{repo}/pulls/comments/{cid}",
        }
        r.review_comments.append(c)
        return c

    def add_notification(
        self,
        repo: str,
        number: int | None,
        reason: str,
        *,
        title: str = "",
        kind: str = "Issue",
        comment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """A notification for the owner. Pass `comment` (from add_comment on that repo) to make
        it the latest comment; the repo need not be one the connector polls."""
        sub_url = None
        if number is not None:
            sub_url = (
                f"{API}/repos/{repo}/{'pulls' if kind == 'PullRequest' else 'issues'}/{number}"
            )
        n = {
            "id": str(next(self._ids)),
            "reason": reason,
            "unread": True,
            "updated_at": self.now(),
            "repository": {"full_name": repo},
            "subject": {
                "title": title,
                "type": kind,
                "url": sub_url,
                "latest_comment_url": comment["url"] if comment else sub_url,
            },
        }
        self.notifications.append(n)
        return n

    def posted(self, repo: str | None = None) -> list[dict[str, Any]]:
        return [p for p in self.posts if repo is None or p["repo"] == repo]

    def fail_next(self, path_contains: str, status: int, message: str) -> None:
        """The next request whose path contains `path_contains` answers `status` with GitHub's
        error body {"message": ...}. 403 + "secondary rate limit" is GitHub's secondary limit."""
        self._fail.append((path_contains, status, message))

    # ------------------------------------------------------------- HTTP

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        path = request.path.strip("/")
        self.requests.append((request.method, request.path_qs))
        for i, (needle, status, message) in enumerate(self._fail):
            if needle in request.path_qs:
                del self._fail[i]
                return web.json_response({"message": message}, status=status)
        if not self.signed_in:
            return web.json_response({"message": "Bad credentials"}, status=401)
        q = request.query
        parts = path.split("/")
        if path == "user":
            return web.json_response(self._user(self.login))
        if path == "notifications":
            since = q.get("since")
            notes = [
                n for n in self.notifications if not since or _sec(n["updated_at"]) >= _sec(since)
            ]
            # GitHub: newest first, paged (default 50 per page for notifications).
            notes = sorted(notes, key=lambda n: (n["updated_at"], n["id"]), reverse=True)
            return self._page(request, notes, default_per=50)
        if len(parts) < 4 or parts[0] != "repos":
            return self._nf()
        repo = f"{parts[1]}/{parts[2]}"
        r = self.repos.get(repo)
        if r is None:
            return self._nf()
        rest = parts[3:]
        if (
            request.method == "POST"
            and len(rest) == 3
            and rest[0] == "issues"
            and rest[2] == "comments"
        ):
            data = await request.json()
            number = int(rest[1])
            if number not in r.issues:
                return self._nf()
            body = data.get("body") or ""
            if not body:
                return web.json_response({"message": "Validation Failed"}, status=422)
            c = self.add_comment(repo, number, body, user=self.login)
            self.posts.append({"repo": repo, "number": number, "body": body, "id": c["id"]})
            return web.json_response(c, status=201)
        if request.method != "GET":
            return self._nf()
        if rest == ["issues"]:
            items = list(r.issues.values())
            if lab := q.get("labels"):
                want = {x.lower() for x in lab.split(",")}
                items = [i for i in items if want <= {x["name"].lower() for x in i["labels"]}]
            state = q.get("state", "open")
            if state != "all":
                items = [i for i in items if i["state"] == state]
            if since := q.get("since"):
                items = [i for i in items if _sec(i["updated_at"]) >= _sec(since)]
            key = "created_at" if q.get("sort", "created") == "created" else "updated_at"
            items.sort(
                key=lambda i: (i[key], i["number"]), reverse=q.get("direction", "desc") == "desc"
            )
            return self._page(request, items)
        if rest == ["issues", "events"]:
            items = sorted(r.events, key=lambda e: e["id"], reverse=True)
            return self._page(request, items)
        if rest == ["issues", "comments"] or rest == ["pulls", "comments"]:
            items = r.comments if rest[0] == "issues" else r.review_comments
            if since := q.get("since"):
                items = [c for c in items if _sec(c["updated_at"]) >= _sec(since)]
            items = sorted(items, key=lambda c: (c["updated_at"], c["id"]))
            return self._page(request, items)
        if len(rest) == 3 and rest[1] == "comments":
            pool = r.comments if rest[0] == "issues" else r.review_comments
            for c in pool:
                if str(c["id"]) == rest[2]:
                    return web.json_response(c)
            return self._nf()
        if len(rest) == 2 and rest[0] == "issues" and rest[1].isdigit():
            issue = r.issues.get(int(rest[1]))
            return web.json_response(issue) if issue else self._nf()
        if len(rest) == 3 and rest[0] == "issues" and rest[2] == "events":
            n = int(rest[1])
            return self._page(request, [e for e in r.events if e["issue"]["number"] == n])
        return self._nf()

    def _nf(self) -> web.Response:
        return web.json_response({"message": "Not Found"}, status=404)

    def _page(
        self, request: web.Request, items: list[dict[str, Any]], default_per: int = 30
    ) -> web.Response:
        per = int(request.query.get("per_page", default_per))
        page = int(request.query.get("page", 1))
        chunk = items[(page - 1) * per : page * per]
        headers = {}
        if page * per < len(items):
            nxt = request.url.update_query(page=str(page + 1))
            headers["Link"] = f'<{nxt}>; rel="next"'
        return web.json_response(chunk, headers=headers)

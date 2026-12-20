"""GitHub connector: polls with the owner's `gh api` and answers as the owner.

orca gets GitHub events from its own GitHub App through Orca Cloud (docs/02 section 4); pepo has
no cloud, so it polls (docs/04 section 7). What it reads each pass, per repo in settings.repos:

- issues/events (newest first, cursor = highest event id): labeled, assigned, review_requested,
  closed, merged, ready_for_review -> events; a `bot:<handle>` label put on an open issue or PR
  -> delivered once, as asked by whoever put the label on;
- issues (newest created first, cursor = highest number): issue_opened / pr_opened events, and a
  new issue whose title or body mentions the bot is delivered;
- issues/comments and pulls/comments (since cursor): comment / review_comment / mentioned events;
  a comment that mentions the bot, or any comment in a thread the bot already owns, is delivered;
- the first pass of a repo also takes every open issue that already has the label.

Plus notifications (participating, since cursor) for repos outside settings.repos: a mention or
a comment on a thread the bot owns is delivered, review requests and assignments become events,
and CI notifications become ci_failed / ci_passed.

The bot writes as the owner, so the owner's own comments come back on the next poll. pepo marks
every comment it posted as seen and skips a body it is still posting. Events whose actor is the
owner are not emitted: on GitHub the bot works as its owner, so they would start it on its own work
(tmp/orca/src/shared/automation-event-triggers.ts:51-56). The owner may still ask the bot by
mention or label; that is a delivery, not an event. (orca lets an owner's pr_opened through when
a rule sets `fromOwner`; contracts v2.3 EventTrigger has no such flag, so pepo drops it too.)
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import urlencode, urlparse

from pepo.contracts.connectors import (
    POST_MAX_CHARS,
    ConnectorContext,
    ConnectorEvent,
    ConnectorPostError,
    ConnectorStatus,
    IncomingMessage,
    Person,
    Place,
)
from pepo.contracts.ids import now_ms

from .gh import GhRunner
from .polling import (
    PollError,
    PollingConnector,
    body_hash,
    iso_ms,
    iso_now,
    split_text,
)

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
EVENT_PAGES = 3  # issue events per repo per pass: up to 300
NEW_ISSUE_PAGES = 5  # new issues and PRs per repo per pass: up to 500
ISSUE_TEXT_MAX = 20_000
# Room kept free in each part for the "asked by" line (asked_by.ASKED_BY_MAX_CHARS + spacing).
ASKED_BY_ROOM = 160


def _num_from_url(url: str | None) -> int | None:
    m = re.search(r"/(?:issues|pulls|pull)/(\d+)(?:$|[/#?])", url or "")
    return int(m.group(1)) if m else None


def _api_path(url: str) -> str:
    """https://api.github.com/repos/o/r/issues/1 -> repos/o/r/issues/1 (GHE: drop /api/v3)."""
    path = urlparse(url).path.lstrip("/")
    return path[len("api/v3/") :] if path.startswith("api/v3/") else path


class GitHubConnector(PollingConnector):
    kind = "github"
    service_label = "GitHub"
    # Secondary limits: content-creating requests at least a second apart.
    POST_SPACING_S = 1.0

    def __init__(self, ctx: ConnectorContext, gh: GhRunner | None = None):
        super().__init__(ctx)
        self.gh = gh or GhRunner()
        self._login_checked = False
        self._inflight: set[str] = set()  # bodies being posted right now
        self._post_lock = asyncio.Lock()
        self._last_post = 0.0

    # ------------------------------------------------------------- helpers

    @property
    def login(self) -> str | None:
        v = self.settings.get("login")
        return str(v) if v else None

    @property
    def self_id(self) -> str | None:
        return self.login

    @property
    def repos(self) -> list[str]:
        raw = self.settings.get("repos") or []
        if isinstance(raw, str):
            raw = [raw]
        return [r.strip() for r in raw if isinstance(r, str) and REPO_RE.match(r.strip())]

    def _place(self, repo: str, number: int, is_pr: bool, url: str | None = None) -> Place:
        return Place(
            connector_id=self.ctx.config.id,
            kind="github",
            workspace=repo,
            channel=f"{'pr' if is_pr else 'issue'}:{number}",
            label=f"{repo}#{number}",
            url=url,
        )

    def _person(self, user: dict[str, Any] | None) -> Person | None:
        login = (user or {}).get("login")
        return Person(kind="github", id=login, name=login) if login else None

    def _emit(
        self,
        event: str,
        *,
        place: Place | None,
        person: Person | None,
        at: int,
        text: str | None = None,
        label: str | None = None,
        url: str | None = None,
        **data: Any,
    ) -> None:
        if person and self.is_owner(person.id):
            return  # tmp/orca/src/shared/automation-event-triggers.ts:51-56
        self.ctx.emit(
            ConnectorEvent(
                source="github",
                event=event,
                connector_id=self.ctx.config.id,
                bot_id=self.ctx.config.bot_id,
                place=place,
                person=person,
                text=text,
                label=label,
                url=url,
                at=at or now_ms(),
                data=data,
            )
        )

    async def _ensure_login(self) -> str:
        if self._login_checked and self.login:
            return self.login
        user = await self.gh.api("user")
        login = (user or {}).get("login") if isinstance(user, dict) else None
        if not login:
            raise PollError("unknown", "gh api user returned no login")
        learned: dict[str, Any] = {"login": login}
        if not self.settings.get("owner_id"):
            learned["owner_id"] = login
        self.learn(**learned)
        self._login_checked = True
        return login

    # ------------------------------------------------------------- poll

    async def _poll(self) -> None:
        await self._ensure_login()
        if not (self.label or self.mention):
            raise PollError("validation", "set a label or mention: the bot's name is unknown")
        for repo in self.repos:
            try:
                await self._poll_repo(repo)
            except PollError as e:
                if e.code not in ("not_found", "forbidden"):
                    raise
                self.warnings.append(f"{repo}: {e.message}")
                self.log.warning("github repo %s skipped: %s", repo, e.message)
        await self._poll_notifications()

    async def _poll_repo(self, repo: str) -> None:
        # Events cursor first, then the label sweep: a label put on between the two is caught by
        # the next pass's events (seen keys stop it twice).
        await self._poll_issue_events(repo)
        if not self.ctx.cursor(f"swept:{repo}"):
            await self._sweep_labeled(repo)
            self.ctx.set_cursor(f"swept:{repo}", "1")
        await self._poll_new_issues(repo)
        await self._poll_comments(repo, review=False)
        await self._poll_comments(repo, review=True)

    async def _sweep_labeled(self, repo: str) -> None:
        if not self.label:
            return
        q = urlencode({"labels": self.label, "state": "open", "per_page": 100})
        issues = await self.gh.api(f"repos/{repo}/issues?{q}", paginate=True) or []
        for issue in sorted(issues, key=lambda i: i.get("number", 0)):
            actor = await self._labeler(repo, issue["number"]) or issue.get("user")
            await self._label_pickup(repo, issue, actor)

    async def _labeler(self, repo: str, number: int) -> dict[str, Any] | None:
        try:
            events = await self.gh.api(
                f"repos/{repo}/issues/{number}/events?per_page=100", paginate=True
            )
        except PollError as e:
            if e.code in ("not_found", "forbidden"):
                return None
            raise
        lab = (self.label or "").lower()
        for ev in reversed(events or []):
            if ev.get("event") == "labeled" and (ev.get("label") or {}).get("name", "").lower() == (
                lab
            ):
                return ev.get("actor")
        return None

    async def _label_pickup(
        self, repo: str, issue: dict[str, Any], actor: dict[str, Any] | None
    ) -> None:
        number = issue.get("number")
        if not number or issue.get("state") == "closed":
            return
        key = f"label:{repo}#{number}"
        if self.ctx.seen(key):
            return
        person = self._person(actor) or self._person(issue.get("user"))
        if not person:
            return
        is_pr = "pull_request" in issue
        place = self._place(repo, number, is_pr, issue.get("html_url"))
        title = issue.get("title") or ""
        body = (issue.get("body") or "")[:ISSUE_TEXT_MAX]
        text = f"{title}\n\n{body}".strip()
        await self.hand_in(
            IncomingMessage(
                connector_id=self.ctx.config.id,
                bot_id=self.ctx.config.bot_id,
                place=place,
                person=person,
                text=text,
                message_id=f"labeled:{number}",
                at=now_ms(),
                mentioned=True,
            )
        )
        self.ctx.mark_seen(key)

    async def _poll_issue_events(self, repo: str) -> None:
        name = f"event_id:{repo}"
        cur = self.ctx.cursor(name)
        last = int(cur) if cur else None
        fresh: list[dict[str, Any]] = []
        for page in range(1, EVENT_PAGES + 1):
            batch = await self.gh.api(f"repos/{repo}/issues/events?per_page=100&page={page}") or []
            fresh += batch
            if last is None or len(batch) < 100 or min(e.get("id", 0) for e in batch) <= last:
                break
        if last is None:
            top = max((e.get("id", 0) for e in fresh), default=0)
            self.ctx.set_cursor(name, str(top))
            return
        fresh = sorted((e for e in fresh if e.get("id", 0) > last), key=lambda e: e["id"])
        merged = {(e.get("issue") or {}).get("number") for e in fresh if e.get("event") == "merged"}
        for ev in fresh:
            await self._issue_event(repo, ev, merged)
            self.ctx.set_cursor(name, str(ev["id"]))

    async def _issue_event(self, repo: str, ev: dict[str, Any], merged: set[Any]) -> None:
        issue = ev.get("issue") or {}
        number = issue.get("number")
        if not number:
            return
        is_pr = "pull_request" in issue
        place = self._place(repo, number, is_pr, issue.get("html_url"))
        person = self._person(ev.get("actor"))
        at = iso_ms(ev.get("created_at"))
        kind = ev.get("event")
        common: dict[str, Any] = {"repo": repo, "number": number, "is_pr": is_pr}
        title = issue.get("title")
        if kind == "labeled":
            label = (ev.get("label") or {}).get("name")
            self._emit(
                "labeled", place=place, person=person, at=at, text=title, label=label, **common
            )
            if label and self.label and label.lower() == self.label.lower():
                await self._label_pickup(repo, issue, ev.get("actor"))
        elif kind == "assigned":
            assignee = (ev.get("assignee") or {}).get("login")
            self._emit("assigned", place=place, person=person, at=at, text=title,
                       assignee=assignee, to_owner=self.is_owner(assignee), **common)  # fmt: skip
        elif kind == "review_requested":
            reviewer = (ev.get("requested_reviewer") or {}).get("login") or (
                ev.get("requested_team") or {}
            ).get("slug")
            self._emit("review_requested", place=place, person=person, at=at, text=title,
                       reviewer=reviewer, to_owner=self.is_owner(reviewer), **common)  # fmt: skip
        elif kind == "merged":
            self._emit("pr_merged", place=place, person=person, at=at, text=title, **common)
        elif kind == "closed" and number not in merged:
            ev_kind = "pr_closed" if is_pr else "issue_closed"
            self._emit(ev_kind, place=place, person=person, at=at, text=title, **common)
        elif kind == "ready_for_review":
            self._emit("pr_ready", place=place, person=person, at=at, text=title, **common)

    async def _poll_new_issues(self, repo: str) -> None:
        name = f"max_number:{repo}"
        cur = self.ctx.cursor(name)
        last = int(cur) if cur else None
        per_page = 50 if last is None else 100
        issues: list[dict[str, Any]] = []
        # Newest first: read pages until one reaches the cursor, so a long stop skips nothing.
        for page in range(1, NEW_ISSUE_PAGES + 1):
            q = urlencode({"state": "all", "sort": "created", "direction": "desc",
                           "per_page": per_page, "page": page})  # fmt: skip
            batch = await self.gh.api(f"repos/{repo}/issues?{q}") or []
            issues += batch
            if (
                last is None
                or len(batch) < per_page
                or min(i.get("number", 0) for i in batch) <= last
            ):
                break
        top = max((i.get("number", 0) for i in issues), default=0)
        if last is None:
            self.ctx.set_cursor(name, str(top))
            return
        for issue in sorted(issues, key=lambda i: i.get("number", 0)):
            number = issue.get("number", 0)
            if number <= last:
                continue
            is_pr = "pull_request" in issue
            place = self._place(repo, number, is_pr, issue.get("html_url"))
            person = self._person(issue.get("user"))
            title = issue.get("title") or ""
            body = issue.get("body") or ""
            self._emit(
                "pr_opened" if is_pr else "issue_opened",
                place=place,
                person=person,
                at=iso_ms(issue.get("created_at")),
                text=f"{title}\n\n{body}".strip(),
                url=issue.get("html_url"),
                repo=repo,
                number=number,
                is_pr=is_pr,
            )
            key = f"issue:{repo}#{number}"
            if person and self.mentions_bot(f"{title}\n{body}") and not self.ctx.seen(key):
                self._emit("mentioned", place=place, person=person, at=now_ms(), text=body,
                           repo=repo, number=number, is_pr=is_pr)  # fmt: skip
                if self.ctx.seen(f"label:{repo}#{number}"):
                    # Opened with the bot's label too: the label pickup already handed it in.
                    self.ctx.mark_seen(key)
                    self.ctx.set_cursor(name, str(number))
                    continue
                await self.hand_in(
                    IncomingMessage(
                        connector_id=self.ctx.config.id,
                        bot_id=self.ctx.config.bot_id,
                        place=place,
                        person=person,
                        text=f"{title}\n\n{body[:ISSUE_TEXT_MAX]}".strip(),
                        message_id=f"opened:{number}",
                        at=iso_ms(issue.get("created_at")) or now_ms(),
                    )
                )
                self.ctx.mark_seen(key)
            self.ctx.set_cursor(name, str(number))

    async def _poll_comments(self, repo: str, *, review: bool) -> None:
        name = f"{'review_' if review else ''}comments_since:{repo}"
        since = self.ctx.cursor(name)
        if not since:
            self.ctx.set_cursor(name, iso_now(ms=False, back_ms=self.FIRST_POLL_SLACK_MS))
            return
        q = urlencode({"since": since, "sort": "updated", "direction": "asc", "per_page": 100})
        path = f"repos/{repo}/{'pulls' if review else 'issues'}/comments?{q}"
        comments = await self.gh.api(path, paginate=True) or []
        since_ms = iso_ms(since)
        newest = since
        comments.sort(key=lambda c: iso_ms(c.get("updated_at")))
        for c in comments:
            if iso_ms(c.get("created_at")) < since_ms:
                newest = max(newest, c.get("updated_at") or newest, key=iso_ms)
                continue  # an edit of an older comment
            url = c.get("pull_request_url") if review else c.get("issue_url")
            number = _num_from_url(url)
            if number is None:
                continue
            is_pr = review or "/pull/" in (c.get("html_url") or "")
            try:
                await self._comment(repo, number, is_pr, c, review=review)
            except PollError:
                self.ctx.set_cursor(name, newest)
                raise
            newest = max(newest, c.get("updated_at") or newest, key=iso_ms)
        if newest != since:
            self.ctx.set_cursor(name, newest)

    async def _comment(
        self, repo: str, number: int, is_pr: bool, c: dict[str, Any], *, review: bool
    ) -> None:
        cid = c.get("id")
        key = f"{'rc' if review else 'comment'}:{cid}"
        if cid is None or self.ctx.seen(key):
            return
        person = self._person(c.get("user"))
        body = c.get("body") or ""
        if not person:
            self.ctx.mark_seen(key)
            return
        if self.is_owner(person.id) and body_hash(body) in self._inflight:
            self.ctx.mark_seen(key)  # pepo is posting this one right now
            return
        place = self._place(repo, number, is_pr, c.get("html_url"))
        at = iso_ms(c.get("created_at")) or now_ms()
        mentioned = self.mentions_bot(body)
        common: dict[str, Any] = {"repo": repo, "number": number, "is_pr": is_pr, "id": cid}
        self._emit("review_comment" if review else "comment", place=place, person=person,
                   at=at, text=body, url=c.get("html_url"), **common)  # fmt: skip
        if mentioned:
            self._emit("mentioned", place=place, person=person, at=at, text=body,
                       url=c.get("html_url"), **common)  # fmt: skip
        is_app = (c.get("user") or {}).get("type") == "Bot"
        if mentioned or (self.ctx.owns_thread(place) and not is_app):
            await self.hand_in(
                IncomingMessage(
                    connector_id=self.ctx.config.id,
                    bot_id=self.ctx.config.bot_id,
                    place=place,
                    person=person,
                    text=body,
                    message_id=str(cid),
                    at=at,
                    mentioned=mentioned,
                )
            )
        self.ctx.mark_seen(key)

    async def _poll_notifications(self) -> None:
        since = self.ctx.cursor("notifications_since")
        if not since:
            self.ctx.set_cursor(
                "notifications_since", iso_now(ms=False, back_ms=self.FIRST_POLL_SLACK_MS)
            )
            return
        q = urlencode({"participating": "true", "since": since, "per_page": 50})
        notes = await self.gh.api(f"notifications?{q}", paginate=True) or []
        newest = since
        mine = {r.lower() for r in self.repos}
        for n in sorted(notes, key=lambda n: iso_ms(n.get("updated_at"))):
            stamp = n.get("updated_at") or ""
            key = f"notif:{n.get('id')}:{stamp}"
            if self.ctx.seen(key):
                continue
            try:
                await self._notification(n, mine)
            except PollError:
                self.ctx.set_cursor("notifications_since", newest)
                raise
            self.ctx.mark_seen(key)
            newest = max(newest, stamp or newest, key=iso_ms)
        if newest != since:
            self.ctx.set_cursor("notifications_since", newest)

    async def _notification(self, n: dict[str, Any], mine: set[str]) -> None:
        repo = (n.get("repository") or {}).get("full_name")
        subject = n.get("subject") or {}
        reason = n.get("reason")
        if not repo:
            return
        at = iso_ms(n.get("updated_at")) or now_ms()
        if reason == "ci_activity":
            # Guess: GitHub titles these "<workflow> workflow run failed/succeeded for <branch>".
            title = subject.get("title") or ""
            low = title.lower()
            event = (
                "ci_failed"
                if "fail" in low
                else "ci_passed"
                if ("succeed" in low or "passed" in low)
                else "ci_finished"
            )
            place = Place(connector_id=self.ctx.config.id, kind="github", workspace=repo,
                          channel="ci", label=f"{repo} CI")  # fmt: skip
            self._emit(event, place=place, person=None, at=at, text=title, repo=repo)
            return
        if repo.lower() in mine:
            return  # the repo pass already reads its comments and events
        number = _num_from_url(subject.get("url"))
        if number is None:
            return
        is_pr = subject.get("type") == "PullRequest"
        place = self._place(repo, number, is_pr)
        common: dict[str, Any] = {"repo": repo, "number": number, "is_pr": is_pr}
        if reason == "review_requested":
            self._emit("review_requested", place=place, person=None, at=at,
                       text=subject.get("title"), to_owner=True, **common)  # fmt: skip
        elif reason == "assign":
            self._emit("assigned", place=place, person=None, at=at,
                       text=subject.get("title"), to_owner=True, **common)  # fmt: skip
        latest = subject.get("latest_comment_url") or ""
        if "/comments/" in latest:
            try:
                comment = await self.gh.api(_api_path(latest))
            except PollError as e:
                if e.code in ("not_found", "forbidden"):
                    return
                raise
            if isinstance(comment, dict):
                review = "/pulls/comments/" in latest
                await self._comment(repo, number, is_pr or review, comment, review=review)

    # ------------------------------------------------------------- write

    async def post(self, place: Place, text: str, *, reply_to: str | None = None) -> str:
        return await self._post_body(place, text, asked_by=True)

    async def notice(self, place: Place, person: Person, text: str) -> None:
        await self._post_body(place, f"@{person.id} {text}", asked_by=False)

    async def _post_body(self, place: Place, text: str, *, asked_by: bool) -> str:
        repo = place.workspace or ""
        kind, _, num = place.channel.partition(":")
        if not REPO_RE.match(repo) or kind not in ("issue", "pr") or not num.isdigit():
            raise ConnectorPostError(f"not a GitHub issue or PR: {place.label}", retryable=False)
        parts = split_text(text, POST_MAX_CHARS["github"] - ASKED_BY_ROOM)
        if asked_by:
            parts[-1] = self.with_asked_by(place, parts[-1])
        ids: list[str] = []
        for part in parts:
            ids.append(await self._post_one(repo, int(num), part))
        return ids[0]

    async def _post_one(self, repo: str, number: int, body: str) -> str:
        h = body_hash(body)
        async with self._post_lock:
            wait = self._last_post + self.POST_SPACING_S - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._inflight.add(h)
            try:
                res = await self.gh.api(
                    f"repos/{repo}/issues/{number}/comments",
                    method="POST",
                    fields={"body": body},
                )
                cid = (res or {}).get("id") if isinstance(res, dict) else None
                if cid is None:
                    raise ConnectorPostError("GitHub returned no comment id", retryable=True)
                self.ctx.mark_seen(f"comment:{cid}")
                return str(cid)
            except PollError as e:
                raise ConnectorPostError(e.message, retryable=e.retryable_post) from None
            finally:
                self._last_post = time.monotonic()
                self._inflight.discard(h)

    async def check(self) -> ConnectorStatus:
        cfg = self.ctx.config
        try:
            self._login_checked = False
            login = await self._ensure_login()
        except PollError as e:
            state = "needs_token" if e.code == "needs_token" else "error"
            return ConnectorStatus(connector_id=cfg.id, bot_id=cfg.bot_id, kind="github",
                                   state=state, detail=e.message, since=now_ms())  # fmt: skip
        return ConnectorStatus(
            connector_id=cfg.id,
            bot_id=cfg.bot_id,
            kind="github",
            state="connected",
            detail=f"signed in to gh as {login}",
            since=now_ms(),
            has_tokens=True,
        )

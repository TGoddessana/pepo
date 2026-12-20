"""Linear connector: polls GraphQL with the owner's personal API key and comments as the owner.

orca gets Linear events from its Linear app through Orca Cloud (docs/02 section 4); pepo polls
(docs/04 section 7). Each pass, for the teams in settings.team_keys (all teams when empty):

- issues updated since the cursor, with their recent history: issue_created, issue_moved,
  labeled and assigned events; an open issue that carries `bot:<handle>` is delivered once, as
  asked by whoever put the label on (else its creator); a new issue that mentions the bot is
  delivered;
- comments updated since the cursor: a comment that mentions the bot (settings.mention, default
  "@<handle>"), or any comment on an issue the bot already owns, is delivered; a mention is
  also a `mentioned` event;
- the first pass also takes every open issue that already has the label.

Cursors are Linear's own updatedAt stamps ("gt"), so a restart neither replays nor skips. Like
GitHub, the bot writes as the owner: pepo marks the comments it posts as seen, and events whose
actor is the owner are not emitted (the owner's events include the bot's own work; same reason as
tmp/orca/src/shared/automation-event-triggers.ts:51-56).
"""

from __future__ import annotations

import asyncio
from typing import Any

from pepo.connectors.github.polling import (
    PollError,
    PollingConnector,
    body_hash,
    iso_ms,
    iso_now,
    ms_iso,
    split_text,
)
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

from .client import (
    COMMENT_CREATE,
    LABELED_ISSUES,
    NEW_COMMENTS,
    UPDATED_ISSUES,
    VIEWER,
    LinearClient,
)

MAX_PAGES = 5  # 250 issues or comments per pass
ISSUE_TEXT_MAX = 20_000
ASKED_BY_ROOM = 160
CLOSED_STATE_TYPES = ("completed", "canceled")


class LinearConnector(PollingConnector):
    kind = "linear"
    service_label = "Linear"

    def __init__(self, ctx: ConnectorContext):
        super().__init__(ctx)
        self._client: LinearClient | None = None
        self._viewer_checked = False
        self._inflight: set[str] = set()
        self._post_lock = asyncio.Lock()

    # ------------------------------------------------------------- helpers

    @property
    def team_keys(self) -> list[str]:
        raw = self.settings.get("team_keys") or []
        if isinstance(raw, str):
            raw = [raw]
        return [k.strip().upper() for k in raw if isinstance(k, str) and k.strip()]

    @property
    def viewer_id(self) -> str | None:
        v = self.settings.get("viewer_id")
        return str(v) if v else None

    @property
    def self_id(self) -> str | None:
        return self.viewer_id

    def _client_or_raise(self) -> LinearClient:
        key = self.ctx.tokens.get(self.ctx.config.id, "api_key")
        if not key:
            if self._client:
                asyncio.ensure_future(self._client.close())
                self._client = None
            raise PollError(
                "needs_token",
                "no Linear API key: pepo connectors set-token <id> api_key",
            )
        url = self.ctx.api_base()
        if self._client is None or self._client._key != key or self._client.url != url:
            if self._client:
                asyncio.ensure_future(self._client.close())
            self._client = LinearClient(url, key)
        return self._client

    async def _q(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._client_or_raise().query(query, variables)

    async def _close(self) -> None:
        if self._client:
            await self._client.close()
            self._client = None

    def _place(self, issue: dict[str, Any]) -> Place:
        return Place(
            connector_id=self.ctx.config.id,
            kind="linear",
            workspace=self.settings.get("org_id"),
            channel=issue["id"],
            label=issue.get("identifier"),
            url=issue.get("url"),
        )

    def _person(self, user: dict[str, Any] | None) -> Person | None:
        if not user or not user.get("id"):
            return None
        return Person(
            kind="linear", id=user["id"], name=user.get("displayName") or user.get("name")
        )

    def _team_filter(self) -> dict[str, Any]:
        keys = self.team_keys
        return {"team": {"key": {"in": keys}}} if keys else {}

    def _emit(
        self,
        event: str,
        issue: dict[str, Any],
        person: Person | None,
        at: int,
        *,
        text: str | None = None,
        label: str | None = None,
        **data: Any,
    ) -> None:
        if person and self.is_owner(person.id):
            return
        self.ctx.emit(
            ConnectorEvent(
                source="linear",
                event=event,
                connector_id=self.ctx.config.id,
                bot_id=self.ctx.config.bot_id,
                place=self._place(issue),
                person=person,
                text=text if text is not None else issue.get("title"),
                label=label,
                url=issue.get("url"),
                at=at or now_ms(),
                data={
                    "issue": issue.get("identifier"),
                    "team": (issue.get("team") or {}).get("key"),
                    **data,
                },
            )
        )

    async def _ensure_viewer(self) -> str:
        if self._viewer_checked and self.viewer_id:
            return self.viewer_id
        data = await self._q(VIEWER)
        viewer = data.get("viewer") or {}
        if not viewer.get("id"):
            raise PollError("unknown", "Linear returned no viewer")
        learned: dict[str, Any] = {"viewer_id": viewer["id"]}
        org = viewer.get("organization") or {}
        if org.get("id"):
            learned["org_id"] = org["id"]
        if not self.settings.get("owner_id"):
            learned["owner_id"] = viewer["id"]
        self.learn(**learned)
        self._viewer_checked = True
        return viewer["id"]

    async def _pages(self, query: str, field: str, filt: dict[str, Any]) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        after = None
        for _ in range(MAX_PAGES):
            data = await self._q(query, {"filter": filt, "after": after})
            conn = data.get(field) or {}
            nodes += conn.get("nodes") or []
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                break
            after = info.get("endCursor")
        return nodes

    # ------------------------------------------------------------- poll

    async def _poll(self) -> None:
        await self._ensure_viewer()
        if not (self.label or self.mention):
            raise PollError("validation", "set a label or mention: the bot's name is unknown")
        first = self.ctx.cursor("issues_since") is None
        if first:
            # Cursors first, then the sweep: anything after the cursor is read next pass.
            stamp = iso_now(back_ms=self.FIRST_POLL_SLACK_MS)
            self.ctx.set_cursor("issues_since", stamp)
            self.ctx.set_cursor("comments_since", stamp)
        if not self.ctx.cursor("swept"):
            await self._sweep_labeled()
            self.ctx.set_cursor("swept", "1")
        if first:
            return
        await self._poll_issues()
        await self._poll_comments()

    async def _sweep_labeled(self) -> None:
        if not self.label:
            return
        filt = {
            "labels": {"name": {"eqIgnoreCase": self.label}},
            "state": {"type": {"nin": list(CLOSED_STATE_TYPES)}},
            **self._team_filter(),
        }
        for issue in await self._pages(LABELED_ISSUES, "issues", filt):
            await self._label_pickup(issue, None)

    def _has_label(self, issue: dict[str, Any]) -> bool:
        lab = (self.label or "").lower()
        names = [
            (n.get("name") or "").lower() for n in (issue.get("labels") or {}).get("nodes", [])
        ]
        return bool(lab) and lab in names

    def _labeler(self, issue: dict[str, Any]) -> dict[str, Any] | None:
        lab = (self.label or "").lower()
        hist = sorted(
            (issue.get("history") or {}).get("nodes") or [],
            key=lambda h: iso_ms(h.get("createdAt")),
            reverse=True,
        )
        for h in hist:
            if any((x.get("name") or "").lower() == lab for x in h.get("addedLabels") or []):
                return h.get("actor")
        return None

    async def _label_pickup(self, issue: dict[str, Any], actor: dict[str, Any] | None) -> None:
        if not self._has_label(issue):
            return
        if ((issue.get("state") or {}).get("type") or "") in CLOSED_STATE_TYPES:
            return
        key = f"label:{issue['id']}"
        if self.ctx.seen(key):
            return
        person = self._person(actor or self._labeler(issue) or issue.get("creator"))
        if not person:
            self.ctx.mark_seen(key)
            return
        desc = (issue.get("description") or "")[:ISSUE_TEXT_MAX]
        await self.hand_in(
            IncomingMessage(
                connector_id=self.ctx.config.id,
                bot_id=self.ctx.config.bot_id,
                place=self._place(issue),
                person=person,
                text=f"{issue.get('title') or ''}\n\n{desc}".strip(),
                message_id=f"labeled:{issue['id']}",
                at=now_ms(),
            )
        )
        self.ctx.mark_seen(key)

    async def _poll_issues(self) -> None:
        since = self.ctx.cursor("issues_since") or iso_now()
        since_ms = iso_ms(since)
        filt = {"updatedAt": {"gt": since}, **self._team_filter()}
        issues = await self._pages(UPDATED_ISSUES, "issues", filt)
        issues.sort(key=lambda i: iso_ms(i.get("updatedAt")))
        for issue in issues:
            try:
                await self._issue(issue, since_ms)
            except PollError:
                raise
            except Exception:
                # Try this issue again next pass: keep the cursor just before it.
                self.ctx.set_cursor("issues_since", ms_iso(iso_ms(issue.get("updatedAt")) - 1))
                raise
            self.ctx.set_cursor("issues_since", issue.get("updatedAt") or since)

    async def _issue(self, issue: dict[str, Any], since_ms: int) -> None:
        created = iso_ms(issue.get("createdAt"))
        creator = self._person(issue.get("creator"))
        if created > since_ms:
            self._emit("issue_created", issue, creator, created,
                       text=f"{issue.get('title') or ''}\n\n{issue.get('description') or ''}".strip())  # fmt: skip
        hist = sorted(
            (h for h in (issue.get("history") or {}).get("nodes") or []
             if iso_ms(h.get("createdAt")) > since_ms),
            key=lambda h: iso_ms(h.get("createdAt")),
        )  # fmt: skip
        label_actor = None
        own = (self.label or "").lower()
        for h in hist:
            actor = self._person(h.get("actor"))
            at = iso_ms(h.get("createdAt"))
            if h.get("toState"):
                self._emit("issue_moved", issue, actor, at,
                           from_state=(h.get("fromState") or {}).get("name"),
                           to_state=h["toState"].get("name"))  # fmt: skip
            for lab in h.get("addedLabels") or []:
                name = lab.get("name")
                self._emit("labeled", issue, actor, at, label=name)
                if name and name.lower() == own:
                    label_actor = h.get("actor")
            if to := h.get("toAssignee"):
                self._emit("assigned", issue, actor, at, assignee=to.get("id"),
                           assignee_name=to.get("displayName") or to.get("name"),
                           to_owner=self.is_owner(to.get("id")))  # fmt: skip
        await self._label_pickup(issue, label_actor)
        desc = issue.get("description") or ""
        key = f"issue:{issue['id']}"
        if created > since_ms and creator and self.mentions_bot(f"{issue.get('title')}\n{desc}"):
            if self.ctx.seen(f"label:{issue['id']}"):
                # Made with the bot's label too: the label pickup above already handed it in.
                if not self.ctx.seen(key):
                    self._emit("mentioned", issue, creator, created, text=desc)
                    self.ctx.mark_seen(key)
            elif not self.ctx.seen(key):
                self._emit("mentioned", issue, creator, created, text=desc)
                await self.hand_in(
                    IncomingMessage(
                        connector_id=self.ctx.config.id,
                        bot_id=self.ctx.config.bot_id,
                        place=self._place(issue),
                        person=creator,
                        text=f"{issue.get('title') or ''}\n\n{desc[:ISSUE_TEXT_MAX]}".strip(),
                        message_id=f"created:{issue['id']}",
                        at=created,
                    )
                )
                self.ctx.mark_seen(key)

    async def _poll_comments(self) -> None:
        since = self.ctx.cursor("comments_since") or iso_now()
        since_ms = iso_ms(since)
        filt: dict[str, Any] = {"updatedAt": {"gt": since}}
        if self.team_keys:
            filt["issue"] = self._team_filter()
        comments = await self._pages(NEW_COMMENTS, "comments", filt)
        comments.sort(key=lambda c: iso_ms(c.get("updatedAt")))
        for c in comments:
            if iso_ms(c.get("createdAt")) > since_ms:  # else an edit of an older comment
                try:
                    await self._comment(c)
                except Exception:
                    self.ctx.set_cursor("comments_since", ms_iso(iso_ms(c.get("updatedAt")) - 1))
                    raise
            self.ctx.set_cursor("comments_since", c.get("updatedAt") or since)

    async def _comment(self, c: dict[str, Any]) -> None:
        key = f"comment:{c.get('id')}"
        issue = c.get("issue") or {}
        if not c.get("id") or not issue.get("id") or self.ctx.seen(key):
            return
        person = self._person(c.get("user"))
        body = c.get("body") or ""
        if not person:  # integrations and apps post without a user
            self.ctx.mark_seen(key)
            return
        if self.is_owner(person.id) and body_hash(body) in self._inflight:
            self.ctx.mark_seen(key)
            return
        at = iso_ms(c.get("createdAt")) or now_ms()
        mentioned = self.mentions_bot(body)
        if mentioned:
            self._emit("mentioned", issue, person, at, text=body, comment_id=c["id"])
        place = self._place(issue)
        if mentioned or self.ctx.owns_thread(place):
            await self.hand_in(
                IncomingMessage(
                    connector_id=self.ctx.config.id,
                    bot_id=self.ctx.config.bot_id,
                    place=place,
                    person=person,
                    text=body,
                    message_id=c["id"],
                    at=at,
                    mentioned=mentioned,
                )
            )
        self.ctx.mark_seen(key)

    # ------------------------------------------------------------- write

    async def post(self, place: Place, text: str, *, reply_to: str | None = None) -> str:
        parts = split_text(text, POST_MAX_CHARS["linear"] - ASKED_BY_ROOM)
        parts[-1] = self.with_asked_by(place, parts[-1])
        ids = [await self._post_one(place, p) for p in parts]
        return ids[0]

    async def notice(self, place: Place, person: Person, text: str) -> None:
        await self._post_one(place, f"@{person.name or person.id} {text}")

    async def _post_one(self, place: Place, body: str) -> str:
        if not place.channel:
            raise ConnectorPostError("no Linear issue to comment on", retryable=False)
        h = body_hash(body)
        async with self._post_lock:
            self._inflight.add(h)
            try:
                data = await self._q(
                    COMMENT_CREATE, {"input": {"issueId": place.channel, "body": body}}
                )
                res = data.get("commentCreate") or {}
                cid = (res.get("comment") or {}).get("id")
                if not res.get("success") or not cid:
                    raise ConnectorPostError("Linear did not create the comment", retryable=True)
                self.ctx.mark_seen(f"comment:{cid}")
                return str(cid)
            except PollError as e:
                raise ConnectorPostError(e.message, retryable=e.retryable_post) from None
            finally:
                self._inflight.discard(h)

    async def check(self) -> ConnectorStatus:
        cfg = self.ctx.config
        has = self.ctx.tokens.has(cfg.id, "api_key")
        try:
            self._viewer_checked = False
            await self._ensure_viewer()
        except PollError as e:
            state = "needs_token" if e.code == "needs_token" else "error"
            return ConnectorStatus(connector_id=cfg.id, bot_id=cfg.bot_id, kind="linear",
                                   state=state, detail=e.message, since=now_ms(),
                                   has_tokens=has)  # fmt: skip
        return ConnectorStatus(
            connector_id=cfg.id,
            bot_id=cfg.bot_id,
            kind="linear",
            state="connected",
            detail="signed in to Linear",
            since=now_ms(),
            has_tokens=has,
        )

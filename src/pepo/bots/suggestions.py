"""Suggestions: what a Look around run found worth doing (table bot_suggestions, v2.3 lane N).

A look run adds them with `pepo bot suggest --title --why --ask [--link]`; the owner starts one
(its `ask` goes to the bot's Home Chat as the owner) or dismisses it. Rules ported from orca (MIT,
see THIRD_PARTY_NOTICES.md), tmp/orca/src/main/bots/bot-look-around-state.ts:
- only a look run may suggest (:77-84 notALook); pepo also lets the owner add one by hand;
- at most SUGGESTION_LIMITS["per_run"] per look, none twice in one look (:163-172);
- a title dismissed in the last 30 days is refused in any wording that keys the same (:173-179);
- anything that looks like a credential is refused (:180-185, contracts.connectors.redact);
- suggested again while still open: it keeps its id and age (:197-206);
- a look that finishes replaces the open list with what it suggested (:148-153, endRun); a failed
  look only adds. pepo deletes the replaced rows (the table has no "replaced" status) and
  publishes bot.suggestion.changed with "removed": true;
- open ones older than 3 days go; started / dismissed ones are kept 30 days for the next look's
  history (:19-26, :103-117).
What makes two suggestions the same: the thing their link names, else their title
(tmp/orca/src/shared/bots/bot-look-around.ts:156-185).
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from pepo.contracts.connectors import SUGGESTION_LIMITS, Suggestion, redact
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError, SuggestionChangedEvent
from pepo.contracts.runtime import DaemonContext

DAY_MS = 24 * 60 * 60_000
DISMISSED_FOR_MS = 30 * DAY_MS  # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:21
OPEN_FOR_MS = 3 * DAY_MS  # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:23
STARTED_RECALL_MS = 14 * DAY_MS  # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:25

# orca: tmp/orca/src/main/bots/bot-look-around-state.ts:77-84
REFUSALS = {
    "not_a_look": "Only a look-around run can suggest next steps.",
    "full": f"You already suggested {SUGGESTION_LIMITS['per_run']} this time. Stop here.",
    "repeated": "Already suggested in this run.",
    "dismissed": "They dismissed this recently. Don't suggest it again, in any wording.",
    "secret": "The request looks like it contains a credential. Leave secrets out of suggestions.",
}

# orca: tmp/orca/src/shared/bots/bot-look-around.ts:224-226
_CREDENTIAL_PARAM = re.compile(
    r"token|secret|passw|api[_-]?key|access[_-]?key|signature|^sig$|auth|credential|session",
    re.IGNORECASE,
)


def new_suggestion_id() -> str:
    return f"sug_{secrets.token_hex(6)}"


def title_key(title: str) -> str:
    """# orca: tmp/orca/src/shared/bots/bot-look-around.ts:182-185"""
    return re.sub(r"\s+", " ", title.lower()).strip()


def _normalized_link(link: str) -> str | None:
    """The thing a link names: lower case, no query or fragment, nothing past a GitHub PR / issue
    number or a Linear issue key. # orca: tmp/orca/src/shared/bots/bot-look-around.ts:156-174"""
    try:
        url = urlsplit(link)
    except ValueError:
        return None
    if not url.scheme or not url.hostname:
        return None
    parts = [p for p in url.path.lower().split("/") if p]
    gh = next((i for i, p in enumerate(parts) if p in ("pull", "issues")), -1)
    lin = parts.index("issue") if "issue" in parts else -1
    if gh != -1 and gh + 1 < len(parts) and parts[gh + 1].isdigit():
        kept = parts[: gh + 2]
    elif lin != -1 and lin + 1 < len(parts):
        kept = parts[: lin + 2]
    else:
        kept = parts
    host = url.hostname.lower().removeprefix("www.")
    return f"{host}/{'/'.join(kept)}"


def suggestion_key(title: str, link: str | None) -> str:
    """# orca: tmp/orca/src/shared/bots/bot-look-around.ts:176-180"""
    norm = _normalized_link(link) if link else None
    return f"link:{norm}" if norm else f"title:{title_key(title)}"


def link_carries_credential(link: str) -> bool:
    """# orca: tmp/orca/src/shared/bots/bot-look-around.ts:228-247"""
    if redact(link) != link:
        return True
    try:
        url = urlsplit(link)
    except ValueError:
        return True
    names = [k for k, _ in parse_qsl(url.query, keep_blank_values=True)]
    names += [k for k, _ in parse_qsl(url.fragment, keep_blank_values=True)]
    return bool(url.username or url.password or any(_CREDENTIAL_PARAM.search(n) for n in names))


def _row(r: sqlite3.Row) -> Suggestion:
    return Suggestion(
        id=r["id"],
        bot_id=r["bot_id"],
        title=r["title"],
        why=r["why"],
        ask=r["ask"],
        link=r["link"],
        status=r["status"],
        created_at=r["created_at"],
        decided_at=r["decided_at"],
    )


def _limit(value: str | None, name: str, *, required: bool) -> str | None:
    text = (value or "").strip()
    if not text:
        if required:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"Missing --{name}")
        return None
    cap = SUGGESTION_LIMITS[name]
    if len(text) > cap:
        raise RpcError(
            ErrorCode.INVALID_PARAMS, f"--{name} is at most {cap} characters ({len(text)} given)"
        )
    return text


@dataclass
class SuggestionStore:
    daemon: DaemonContext
    # look run (bot chat id) -> ids it suggested, so the per-run cap and "replaced" work
    runs: dict[str, list[str]] = field(default_factory=dict)

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def publish(self, s: Suggestion, *, removed: bool = False) -> None:
        payload = SuggestionChangedEvent(suggestion=s).model_dump(mode="json")
        if removed:
            payload["removed"] = True  # see the module docstring (contract request)
        self.daemon.publish("bot.suggestion.changed", payload)

    # ------------------------------------------------------------------ reads

    def get(self, sid: str) -> Suggestion | None:
        r = self.conn.execute("SELECT * FROM bot_suggestions WHERE id=?", (sid,)).fetchone()
        return _row(r) if r else None

    def list(
        self, bot_id: str | None = None, status: str | None = "new", limit: int = 50
    ) -> list[Suggestion]:
        self.prune(now_ms())
        sql, args = "SELECT * FROM bot_suggestions WHERE 1=1", []
        if bot_id:
            sql += " AND bot_id=?"
            args.append(bot_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC, id LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return [_row(r) for r in self.conn.execute(sql, args).fetchall()]

    def history(self, bot_id: str, now: int) -> dict[str, list[str]]:
        """What the next look is told. # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:
        295-309 (lookHistory)"""
        rows = [
            _row(r)
            for r in self.conn.execute(
                "SELECT * FROM bot_suggestions WHERE bot_id=? ORDER BY created_at", (bot_id,)
            ).fetchall()
        ]

        def titles(status: str, within: int) -> list[str]:
            return [
                s.title
                for s in rows
                if s.status == status and now - (s.decided_at or s.created_at) <= within
            ]

        return {
            "open": titles("new", OPEN_FOR_MS),
            "started": titles("started", STARTED_RECALL_MS),
            "dismissed": titles("dismissed", DISMISSED_FOR_MS),
        }

    # ------------------------------------------------------------------ writes

    def prune(self, now: int) -> None:
        """Open ones past OPEN_FOR_MS and resolved ones past DISMISSED_FOR_MS go.
        # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:103-117 (expired)"""
        rows = self.conn.execute(
            "SELECT * FROM bot_suggestions WHERE (status='new' AND created_at < ?)"
            " OR (status!='new' AND COALESCE(decided_at, created_at) < ?)",
            (now - OPEN_FOR_MS, now - DISMISSED_FOR_MS),
        ).fetchall()
        if not rows:
            return
        with self.daemon.store.tx() as c:
            c.executemany("DELETE FROM bot_suggestions WHERE id=?", [(r["id"],) for r in rows])
        for r in rows:
            if r["status"] == "new":
                self.publish(_row(r), removed=True)

    def suggest(
        self,
        bot_id: str,
        *,
        title: str,
        ask: str,
        why: str | None = None,
        link: str | None = None,
        run: str | None = None,
        now: int | None = None,
    ) -> Suggestion:
        """Add one, or update the open one it keys the same as. `run` is the look's bot chat id
        (None: the owner by hand, no per-run cap)."""
        now = now if now is not None else now_ms()
        title_s = _limit(title, "title", required=True) or ""
        ask_s = _limit(ask, "ask", required=True) or ""
        why_s = _limit(why, "why", required=False)
        link_s = (link or "").strip() or None
        if link_s is not None:
            u = urlsplit(link_s)
            if u.scheme not in ("http", "https") or not u.netloc:
                raise RpcError(ErrorCode.INVALID_PARAMS, "--link must be an http(s) URL")
        key = suggestion_key(title_s, link_s)
        self.prune(now)
        if run is not None:
            mine = [s for s in (self.get(i) for i in self.runs.get(run, [])) if s is not None]
            if any(suggestion_key(s.title, s.link) == key for s in mine):
                raise RpcError(ErrorCode.REFUSED, REFUSALS["repeated"], {"code": "repeated"})
            if len(mine) >= SUGGESTION_LIMITS["per_run"]:
                raise RpcError(ErrorCode.REFUSED, REFUSALS["full"], {"code": "full"})
        same = [
            _row(r)
            for r in self.conn.execute(
                "SELECT * FROM bot_suggestions WHERE bot_id=? ORDER BY created_at DESC", (bot_id,)
            ).fetchall()
        ]
        same = [s for s in same if suggestion_key(s.title, s.link) == key]
        if any(
            s.status == "dismissed" and now - (s.decided_at or s.created_at) <= DISMISSED_FOR_MS
            for s in same
        ):
            raise RpcError(ErrorCode.REFUSED, REFUSALS["dismissed"], {"code": "dismissed"})
        text = "\n".join(x for x in (title_s, why_s or "", ask_s) if x)
        if redact(text) != text or (link_s is not None and link_carries_credential(link_s)):
            raise RpcError(ErrorCode.REFUSED, REFUSALS["secret"], {"code": "secret"})
        earlier = next((s for s in same if s.status == "new"), None)
        with self.daemon.store.tx() as c:
            if earlier is not None:
                # Suggested again: it keeps its id and age, so it neither moves nor reads as new.
                c.execute(
                    "UPDATE bot_suggestions SET title=?, why=?, ask=?, link=? WHERE id=?",
                    (title_s, why_s, ask_s, link_s, earlier.id),
                )
                sid = earlier.id
            else:
                sid = new_suggestion_id()
                c.execute(
                    "INSERT INTO bot_suggestions(id, bot_id, title, why, ask, link, status,"
                    " created_at) VALUES (?,?,?,?,?,?,'new',?)",
                    (sid, bot_id, title_s, why_s, ask_s, link_s, now),
                )
        if run is not None:
            self.runs.setdefault(run, []).append(sid)
        s = self.get(sid)
        assert s is not None
        self.publish(s)
        return s

    def resolve(self, sid: str, to: str, now: int | None = None) -> Suggestion:
        """Start or dismiss moves a suggestion out of "new" exactly once.
        # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:224-262 (resolve)"""
        s = self.get(sid)
        if s is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no suggestion {sid}", {"id": sid})
        if s.status != "new":
            raise RpcError(
                ErrorCode.BAD_STATE, f"already {s.status}", {"code": f"already_{s.status}"}
            )
        at = now if now is not None else now_ms()
        with self.daemon.store.tx() as c:
            c.execute("UPDATE bot_suggestions SET status=?, decided_at=? WHERE id=?", (to, at, sid))
        out = s.model_copy(update={"status": to, "decided_at": at})
        self.publish(out)
        return out

    def end_run(self, bot_id: str, run: str, *, ok: bool) -> list[Suggestion]:
        """A finished look replaces the open list with what it suggested; a failed one only adds.
        Returns the replaced ones. # orca: tmp/orca/src/main/bots/bot-look-around-state.ts:
        122-155 (endRun)"""
        kept = set(self.runs.pop(run, []))
        if not ok:
            return []
        rows = [
            _row(r)
            for r in self.conn.execute(
                "SELECT * FROM bot_suggestions WHERE bot_id=? AND status='new'", (bot_id,)
            ).fetchall()
        ]
        gone = [s for s in rows if s.id not in kept]
        if gone:
            with self.daemon.store.tx() as c:
                c.executemany("DELETE FROM bot_suggestions WHERE id=?", [(s.id,) for s in gone])
            for s in gone:
                self.publish(s, removed=True)
        return gone

    def looked_at(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.conn.execute("SELECT id, look_around FROM bots").fetchall():
            try:
                last = json.loads(r["look_around"] or "{}").get("last_at")
            except ValueError:
                last = None
            if isinstance(last, int):
                out[r["id"]] = last
        return out

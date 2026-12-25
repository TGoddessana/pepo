"""Lane M: the GitHub connector against tools/fake-gh + tests/fakes/github.py."""

from __future__ import annotations

import asyncio
import logging

import pytest

from pepo.connectors.github import GitHubConnector, make
from pepo.connectors.github.polling import body_hash
from pepo.contracts.connectors import ConnectorPostError, Place
from tests.waiting import patience

from .conftest import REPO
from .fake_ctx import FakeContext, make_config


def place(n: int, pr: bool = False, cid: str = "conn_github000001") -> Place:
    return Place(
        connector_id=cid,
        kind="github",
        workspace=REPO,
        channel=f"{'pr' if pr else 'issue'}:{n}",
        label=f"{REPO}#{n}",
    )


async def test_make_learns_login_and_owner(gh, ctx):
    c = make(ctx)
    assert isinstance(c, GitHubConnector)
    await c.poll_once()
    assert ctx.learned == {"login": "owner", "owner_id": "owner"}
    st = await c.check()
    assert st.state == "connected" and st.has_tokens and "owner" in (st.detail or "")


async def test_owner_id_kept_when_set(gh):
    ctx = FakeContext(config=make_config("github", {"repos": [REPO], "owner_id": "boss"}))
    await GitHubConnector(ctx).poll_once()
    assert ctx.learned == {"login": "owner"}


async def test_label_pickup_sweep_and_live(gh, ctx, conn):
    old = gh.add_issue(REPO, "Old bug", "Steps", user="maya")
    gh.add_label(REPO, old["number"], "bot:scout", actor="lee")
    closed = gh.add_issue(REPO, "Done", user="maya")
    gh.add_label(REPO, closed["number"], "bot:scout", actor="lee")
    gh.close(REPO, closed["number"])
    await conn.poll_once()  # first pass: sweep takes the open labeled issue only
    assert [m.place.channel for m in ctx.delivered] == ["issue:1"]
    first = ctx.delivered[0]
    assert first.person.id == "lee" and first.text == "Old bug\n\nSteps"
    assert first.place.workspace == REPO and first.place.label == "acme/web#1"
    assert ctx.events == []  # first pass only sets cursors

    pr = gh.add_issue(REPO, "Add cache", user="maya", pr=True)
    gh.add_label(REPO, pr["number"], "Bot:Scout", actor="maya")  # labels match in any case
    gh.add_label(REPO, pr["number"], "needs-review", actor="maya")
    await conn.poll_once()
    assert [m.place.channel for m in ctx.delivered] == ["issue:1", "pr:3"]
    assert ctx.delivered[1].person.id == "maya"
    labeled = [e for e in ctx.events if e.event == "labeled"]
    assert [e.label for e in labeled] == ["Bot:Scout", "needs-review"]
    assert labeled[0].place.channel == "pr:3" and labeled[0].person.id == "maya"

    await conn.poll_once()  # nothing new: no repeat
    assert len(ctx.delivered) == 2


async def test_owner_label_delivers_but_emits_no_event(gh, ctx, conn):
    await conn.poll_once()
    issue = gh.add_issue(REPO, "Mine", user="owner")
    gh.add_label(REPO, issue["number"], "bot:scout", actor="owner")
    await conn.poll_once()
    assert [m.person.id for m in ctx.delivered] == ["owner"]
    assert "labeled" not in ctx.event_kinds() and "issue_opened" not in ctx.event_kinds()


async def test_mention_pickup_comments_reviews_and_new_issues(gh, ctx, conn):
    gh.add_issue(REPO, "Bug", user="maya")
    gh.add_issue(REPO, "Feature", user="maya", pr=True)
    await conn.poll_once()
    gh.add_comment(REPO, 1, "@Scout can you look?", user="maya")
    gh.add_comment(REPO, 1, "ping @scout-bot and me@scout.dev", user="maya")  # not the bot
    gh.add_comment(REPO, 1, "just chatting", user="lee")
    gh.add_review_comment(REPO, 2, "@scout why this?", user="lee")
    gh.add_issue(REPO, "Help", "hey @scout, crash on boot", user="kim")
    await conn.poll_once()
    got = [(m.place.channel, m.person.id, m.text, m.mentioned) for m in ctx.delivered]
    assert got == [
        ("issue:3", "kim", "Help\n\nhey @scout, crash on boot", True),
        ("issue:1", "maya", "@Scout can you look?", True),
        ("pr:2", "lee", "@scout why this?", True),
    ]
    kinds = ctx.event_kinds()
    assert kinds.count("comment") == 3 and kinds.count("review_comment") == 1
    assert kinds.count("mentioned") == 3 and kinds.count("issue_opened") == 1


async def test_owned_thread_gets_replies_without_mention(gh, ctx, conn):
    gh.add_issue(REPO, "Bug", user="maya")
    await conn.poll_once()
    ctx.owned.add(place(1).key)
    gh.add_comment(REPO, 1, "here are the logs", user="maya")
    gh.add_comment(REPO, 1, "CI report", user="ci-bot", app=True)  # apps only with a mention
    await conn.poll_once()
    assert [(m.text, m.mentioned) for m in ctx.delivered] == [("here are the logs", False)]


async def test_own_comment_loop_avoidance(gh, ctx, conn):
    gh.add_issue(REPO, "Bug", user="maya")
    await conn.poll_once()
    ctx.owned.add(place(1).key)
    cid = await conn.post(place(1), "Fixed in @scout's branch")  # mentions itself, owned thread
    assert gh.posted(REPO)[0]["id"] == int(cid)
    await conn.poll_once()
    assert ctx.delivered == [] and "comment" not in ctx.event_kinds()

    # A comment pepo is still posting (poll ran before post() returned) is skipped too.
    conn._inflight.add(body_hash("still posting"))
    gh.add_comment(REPO, 1, "still posting", user="owner")
    # The owner typing on GitHub by hand still reaches the bot.
    gh.add_comment(REPO, 1, "@scout also check the docs", user="owner")
    await conn.poll_once()
    assert [m.text for m in ctx.delivered] == ["@scout also check the docs"]
    assert ctx.events == []  # owner events are never emitted


async def test_edits_of_old_comments_are_not_redelivered(gh, ctx, conn):
    gh.add_issue(REPO, "Bug", user="maya")
    await conn.poll_once()
    c = gh.add_comment(REPO, 1, "@scout first", user="maya")
    await conn.poll_once()
    assert len(ctx.delivered) == 1
    gh.add_comment(REPO, 1, "unrelated", user="lee")  # moves the cursor past the first one
    await conn.poll_once()
    gh.edit_comment(REPO, c["id"], "@scout first (edited)")
    await conn.poll_once()
    assert [m.text for m in ctx.delivered] == ["@scout first"]


async def test_issue_events(gh, ctx, conn):
    i = gh.add_issue(REPO, "Bug", user="maya")
    p = gh.add_issue(REPO, "Feature", user="maya", pr=True)
    await conn.poll_once()
    gh.assign(REPO, i["number"], "owner", actor="maya")
    gh.request_review(REPO, p["number"], "owner", actor="maya")
    gh.add_event(REPO, p["number"], "ready_for_review", actor="maya")
    gh.merge(REPO, p["number"], actor="lee")
    gh.close(REPO, i["number"], actor="lee")
    gh.add_issue(REPO, "Another PR", user="kim", pr=True)
    await conn.poll_once()
    kinds = ctx.event_kinds()
    assert kinds == [
        "assigned",
        "review_requested",
        "pr_ready",
        "pr_merged",
        "issue_closed",
        "pr_opened",
    ]  # the merged PR's "closed" is not a pr_closed
    assigned = ctx.events[0]
    assert assigned.data["to_owner"] is True and assigned.data["assignee"] == "owner"
    assert assigned.source == "github" and assigned.bot_id == ctx.config.bot_id
    assert ctx.events[3].place.channel == "pr:2" and ctx.events[3].person.id == "lee"


async def test_notifications_outside_repos(gh, ctx, conn):
    await conn.poll_once()
    other = "acme/api"
    gh.add_repo(other)
    gh.add_issue(other, "Slow", user="maya")
    c = gh.add_comment(other, 1, "@scout can you profile?", user="maya")
    gh.add_notification(other, 1, "mention", title="Slow", comment=c)
    gh.add_notification(other, 1, "review_requested", title="Slow", kind="PullRequest")
    gh.add_notification(other, None, "ci_activity", title="CI workflow run failed for main")
    gh.add_notification(REPO, None, "ci_activity", title="CI workflow run succeeded for main")
    await conn.poll_once()
    assert [(m.place.workspace, m.place.channel, m.text) for m in ctx.delivered] == [
        (other, "issue:1", "@scout can you profile?")
    ]
    assert ctx.event_kinds() == [
        "comment",
        "mentioned",
        "review_requested",
        "ci_failed",
        "ci_passed",
    ]
    await conn.poll_once()
    assert len(ctx.delivered) == 1 and len(ctx.events) == 5


async def test_post_asked_by_split_and_notice(gh, ctx, conn):
    gh.add_issue(REPO, "Bug", user="maya")
    await conn.poll_once()
    gh.add_comment(REPO, 1, "@scout please fix", user="maya")
    await conn.poll_once()
    await conn.post(place(1), "Done, see #2.")
    assert gh.posted()[-1]["body"] == "Done, see #2.\n\nasked by maya via Scout"

    gh.add_comment(REPO, 1, "@scout thanks, one more", user="owner")  # the owner asks: cleared
    await conn.poll_once()
    await conn.post(place(1), "Sure.")
    assert gh.posted()[-1]["body"] == "Sure."

    long = ("word " * 20_000).strip()
    first = await conn.post(place(1), long)
    parts = gh.posted()[-2:]
    assert str(parts[0]["id"]) == first and all(len(p["body"]) <= 65_000 for p in parts)

    await conn.notice(place(1), ctx.delivered[0].person, "Ask my owner.")
    assert gh.posted()[-1]["body"] == "@maya Ask my owner."


async def test_post_error_mapping(gh, conn):
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(place(99), "hi")
    assert e.value.retryable is False
    gh.add_issue(REPO, "Bug")
    gh.fail_next("/comments", 403, "You have exceeded a secondary rate limit")
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(place(1), "hi")
    assert e.value.retryable is True
    bad = Place(connector_id="c", kind="github", workspace="nope", channel="issue:x")
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(bad, "hi")
    assert e.value.retryable is False


async def test_check_and_loop_status_on_errors(gh, ctx, conn, monkeypatch, tmp_path):
    gh.signed_in = False
    st = await conn.check()
    assert st.state == "needs_token" and "gh auth login" in (st.detail or "")
    monkeypatch.setenv("PEPO_GH_BIN", str(tmp_path / "missing-gh"))
    st = await conn.check()
    assert st.state == "error" and "not found" in (st.detail or "")


async def test_run_loop_delivers_and_stops(gh, ctx, conn, monkeypatch):
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    gh.add_issue(REPO, "Bug", user="maya")
    await conn.start()
    assert ctx.statuses[0] == ("connecting", None)
    for _ in patience():
        if ctx.state == "connected":
            break
        await asyncio.sleep(0.05)
    assert ctx.statuses[-1] == ("connected", "polling every 0.05s")
    gh.add_comment(REPO, 1, "@scout hi", user="maya")
    conn.poke()
    for _ in patience():
        if ctx.delivered:
            break
        await asyncio.sleep(0.05)
    assert [m.text for m in ctx.delivered] == ["@scout hi"]
    await conn.stop()
    assert ctx.state == "off"
    # one "connected" status, not one per pass
    assert ctx.statuses.count(("connected", "polling every 0.05s")) == 1


async def test_loop_rate_limit_and_auth_status(gh, ctx, conn, monkeypatch):
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    gh.fail_next("/user", 403, "API rate limit exceeded for user ID 1")
    await conn.start()
    for _ in patience():
        if ctx.state == "error":
            break
        await asyncio.sleep(0.05)
    await conn.stop()
    state, detail = [s for s in ctx.statuses if s[0] == "error"][0]
    assert "rate limit" in detail and "retrying in 60s" in detail

    gh.signed_in = False
    c2 = GitHubConnector(ctx)
    await c2.start()
    for _ in patience():
        if ctx.state == "needs_token":
            break
        await asyncio.sleep(0.05)
    await c2.stop()
    assert "needs_token" in [s[0] for s in ctx.statuses]


async def test_deliver_failure_keeps_the_comment_for_next_pass(gh, ctx, conn):
    gh.add_issue(REPO, "Bug", user="maya")
    await conn.poll_once()
    gh.add_comment(REPO, 1, "@scout one", user="maya")
    ctx.deliver_error = RuntimeError("hub down")
    with pytest.raises(RuntimeError):
        await conn.poll_once()
    ctx.deliver_error = None
    await conn.poll_once()
    assert [m.text for m in ctx.delivered] == ["@scout one"]


async def test_no_token_in_logs_status_or_errors(gh, ctx, conn, caplog, monkeypatch):
    secret = "ghp_" + "A1b2C3d4E5" * 4
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    caplog.set_level(logging.DEBUG)
    gh.fail_next("/user", 500, f"token {secret} is broken")
    await conn.start()
    for _ in patience():
        if ctx.state == "error":
            break
        await asyncio.sleep(0.05)
    await conn.stop()
    gh.add_issue(REPO, "Bug")
    gh.fail_next("/comments", 500, f"bad {secret}")
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(place(1), "hi")
    blob = caplog.text + repr(ctx.statuses) + str(e.value)
    assert ctx.state == "off" and "***" in blob
    assert secret not in blob


async def test_label_and_mention_need_a_bot_name(gh):
    ctx = FakeContext(config=make_config("github", {"repos": [REPO]}), bot_name=None)
    c = GitHubConnector(ctx)
    from pepo.connectors.github.polling import PollError

    with pytest.raises(PollError) as e:
        await c.poll_once()
    assert e.value.code == "validation"
    ctx2 = FakeContext(
        config=make_config("github", {"repos": [REPO], "label": "triage", "mention": "@helper"}),
        bot_name=None,
    )
    c2 = GitHubConnector(ctx2)
    assert c2.label == "triage" and c2.mention == "@helper"


async def test_owner_id_set_by_hand_still_skips_own_comments(gh):
    ctx = FakeContext(config=make_config("github", {"repos": [REPO], "owner_id": "boss"}))
    c = GitHubConnector(ctx)
    c.POST_SPACING_S = 0
    gh.add_issue(REPO, "Bug", user="maya")
    await c.poll_once()
    c._inflight.add(body_hash("in flight"))
    gh.add_comment(REPO, 1, "in flight @scout", user="owner")
    gh.add_comment(REPO, 1, "in flight", user="owner")
    gh.assign(REPO, 1, "maya", actor="owner")
    await c.poll_once()
    assert [m.text for m in ctx.delivered] == ["in flight @scout"]
    assert ctx.events == []  # the gh login's events count as the owner's


async def test_a_missing_repo_does_not_stop_the_others(gh, monkeypatch):
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    ctx = FakeContext(config=make_config("github", {"repos": ["acme/gone", REPO]}))
    c = GitHubConnector(ctx)
    gh.add_issue(REPO, "Bug", user="maya")
    await c.poll_once()
    assert c.warnings and c.warnings[0].startswith("acme/gone: not found")
    gh.add_comment(REPO, 1, "@scout hi", user="maya")
    await c.start()
    for _ in patience():
        if ctx.delivered and ctx.state == "connected":
            break
        await asyncio.sleep(0.05)
    await c.stop()
    assert [m.text for m in ctx.delivered] == ["@scout hi"]
    connected = [d for s, d in ctx.statuses if s == "connected"]
    assert connected and "acme/gone: not found" in connected[0]


async def test_new_issue_with_label_and_mention_is_delivered_once(gh, ctx, conn):
    await conn.poll_once()
    issue = gh.add_issue(REPO, "Crash", "@scout please look", user="maya")
    gh.add_label(REPO, issue["number"], "bot:scout", actor="maya")
    await conn.poll_once()
    await conn.poll_once()
    assert [m.place.channel for m in ctx.delivered] == ["issue:1"]


async def test_more_new_issues_than_one_page_are_all_read(gh, ctx, conn):
    """After a long stop, more than a page of issues may be new: none is skipped."""
    await conn.poll_once()
    for i in range(60):
        gh.add_issue(REPO, f"Issue {i}", "hey @scout" if i == 0 else "", user="maya")
    await conn.poll_once()
    assert ctx.event_kinds().count("issue_opened") == 60
    assert [m.text for m in ctx.delivered] == ["Issue 0\n\nhey @scout"]


async def test_more_notifications_than_one_page_are_all_read(gh, ctx, conn):
    await conn.poll_once()
    other = "acme/api"
    gh.add_repo(other)
    for _ in range(60):
        gh.add_notification(other, 1, "review_requested", title="Slow", kind="PullRequest")
    await conn.poll_once()
    assert ctx.event_kinds().count("review_requested") == 60

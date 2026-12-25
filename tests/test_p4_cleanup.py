"""P4 gaps in Cleanup and the Board (docs/09): per-project rules, the automatic run and its
report, archive and restore, forced removal, ignore, squash-merge evidence, custom columns,
multi-card actions, combined filters and the two-way Linear sync (against tests/fakes/linear)."""

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from textual.widgets import OptionList

from pepo.contracts import rpc
from pepo.contracts.testing import FakeDaemon
from pepo.settings import read_settings, update_settings
from pepo.store.rpc import read_layout, write_layout
from pepo.tui.screens.board import BoardScreen
from pepo.workspace import cleanup, columns
from tests.fakes.linear import FakeLinear
from tests.git.helpers import isolate_git, make_repo, run
from tests.tui.test_snapshots import make, ready
from tests.waiting import patience

KEY = "lin_api_" + "Q7w8E9r0T1" * 4


@pytest.fixture
async def trees(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    repo = make_repo(tmp_path / "sample", files={"a": "hello\n", ".gitignore": ".env\n"})
    project = await d.invoke("project.add", {"path": str(repo)})
    for name in ("first", "second", "third"):
        await d.invoke("worktree.create", dict(project_id=project.id, name=name, run_setup=False))
    worktrees = (await d.invoke("worktree.list")).worktrees

    async def board(action, client="tui", **params):
        return await d.invoke("workspace.board", dict(action=action, **params), client=client)

    async def scan():
        return {r["id"]: r for r in (await board("scan"))["rows"]}

    yield NS(d=d, repo=repo, project=project, trees=worktrees, board=board, scan=scan, tmp=tmp_path)
    await d.service("workspace").shutdown()
    d.store.conn.close()


def land(w, wt):
    """Give a workspace a commit of its own and squash it into the base: work that provably
    merged. A workspace with no commits beyond its base is "unchanged", never "merged"."""
    Path(wt.path, "work-" + wt.name).write_text("done\n")
    run(Path(wt.path), "add", "-A")
    run(Path(wt.path), "commit", "-m", "work in " + wt.name)
    run(w.repo, "merge", "--squash", wt.branch)
    run(w.repo, "commit", "-m", "squash " + wt.name)


def age(d, wt, days):
    """Make a workspace look untouched for `days`: its record and its git index."""
    then = int((time.time() - days * 86400) * 1000)
    d.store.conn.execute(
        "UPDATE worktrees SET created_at=?, changed_at=0 WHERE id=?", (then, wt.id)
    )
    gitdir = Path(run(Path(wt.path), "rev-parse", "--absolute-git-dir"))
    os.utime(gitdir / "index", (then / 1000, then / 1000))


def test_rules_are_repaired_field_by_field():
    rules = cleanup.normalize_rules(
        dict(merged=True, unchanged_days=99999, inactive_days="x", inactive_action="shred", bots=1)
    )
    assert rules["merged"] and rules["unchanged_days"] == 3650 and rules["inactive_days"] == 30
    assert rules["inactive_action"] == "archive" and rules["bots"] is True
    assert cleanup.normalize_project_policy({"mode": "inherit"}) is None
    assert cleanup.normalize_project_policy({"mode": "off", "rules": {}}) == {"mode": "off"}
    custom = cleanup.normalize_project_policy({"mode": "custom", "rules": {"workers": True}})
    assert custom["rules"]["workers"] and custom["rules"]["keep_ignored"]
    settings = NS(**{k: v.default for k, v in rpc.Settings.model_fields.items()})
    assert cleanup.global_rules(settings) == cleanup.default_rules()
    assert cleanup.resolve(settings, NS(cleanup_policy={"mode": "off"}))[0] == "project-off"
    assert not cleanup.any_rule_on(cleanup.resolve(settings, NS(cleanup_policy={"mode": "off"}))[1])
    assert cleanup.fingerprint("b", "h", True, 86_400_000 * 3 + 5).endswith("|clean|3")


async def test_project_policy_overrides_the_global_rules(trees, tmp_path):
    w = trees
    main, a, b, c = w.trees
    update_settings(w.d.paths, {"cleanup_merged": True})
    assert not any(r["suggested"] for r in (await w.scan()).values())  # nothing of their own yet
    land(w, a)
    land(w, b)
    assert {r["id"] for r in (await w.scan()).values() if r["suggested"]} == {a.id, b.id}
    update = dict(project_id=w.project.id, cleanup_policy={"mode": "off"})
    with pytest.raises(rpc.RpcError):
        await w.d.invoke("project.update", update)  # a person's choice, not an agent's
    saved = await w.d.invoke("project.update", update, client="tui")
    assert saved.cleanup_policy == {"mode": "off"}
    rows = await w.scan()
    assert not any(r["suggested"] for r in rows.values())
    assert rows[a.id]["policy"] == "project-off" and rows[a.id]["token"]  # still removable by hand
    # custom rules: this project deletes unchanged ones after 3 days, and nothing merged
    policy = {"mode": "custom", "rules": {"unchanged": True, "unchanged_days": 3, "bots": False}}
    await w.d.invoke("project.update", dict(update, cleanup_policy=policy), client="tui")
    assert not any(r["suggested"] for r in (await w.scan()).values())
    age(w.d, c, 5)
    rows = await w.scan()
    assert rows[c.id]["suggested"] and rows[c.id]["rule"] == "unchanged"
    assert rows[c.id]["policy"] == "project-custom" and not rows[b.id]["suggested"]
    # preview a policy before saving it: read only
    seen = {r["id"]: r for r in (await w.board("preview", project_id=w.project.id, policy={"mode": "inherit"}))["rows"]}  # fmt: skip
    assert (seen[a.id]["outcome"], seen[b.id]["outcome"]) == ("removed", "removed")
    assert (seen[c.id]["outcome"], seen[c.id]["reason"]) == ("kept", "")  # global: merged only
    assert seen[main.id]["keep"] == "protected"
    assert all(Path(x.path).exists() for x in (a, b, c))
    await w.d.invoke(
        "project.update", dict(update, cleanup_policy={"mode": "inherit"}), client="tui"
    )
    assert w.d.service("workspace").get_project(w.project.id).cleanup_policy is None


async def test_automatic_run_removes_what_rules_match_and_reports(trees):
    w = trees
    main, a, b, c = w.trees
    runner = w.d.service("workspace_actions").cleanup
    assert (await w.board("report"))["next_run_at"]  # "finished bot workspaces" is on by default
    update_settings(w.d.paths, {"cleanup_bots": False})
    assert (await w.board("report"))["next_run_at"] is None  # no rule on: no run is due
    update_settings(w.d.paths, {"cleanup_merged": True})
    # a workspace someone just created has no commits: the merged rule leaves it alone
    fresh = await w.board("run")
    assert fresh["counts"] == dict(removed=0, archived=0, failed=0, kept=4)
    assert all(Path(x.path).exists() for x in (a, b, c))
    assert {r["id"]: r["rule"] for r in (await w.scan()).values()} == dict.fromkeys(
        (main.id, a.id, b.id, c.id), ""
    )
    for wt in (a, b, c):
        land(w, wt)
    Path(b.path, "a").write_text("unsaved work\n")
    await w.board("pin", worktree_id=c.id)
    report = await w.board("run")
    assert report["trigger"] == "run-now" and report["counts"] == dict(
        removed=1, archived=0, failed=0, kept=3
    )
    lines = {r["id"]: r for r in report["rows"]}
    assert lines[a.id]["outcome"] == "removed" and lines[a.id]["reason"] == "merged"
    assert (lines[b.id]["keep"], lines[c.id]["keep"], lines[main.id]["keep"]) == (
        "dirty",
        "pinned",
        "protected",
    )
    assert not Path(a.path).exists() and Path(b.path).exists() and Path(c.path).exists()
    assert a.branch not in run(w.repo, "branch", "--list", a.branch)
    assert w.d.events_of("workspace.updated")[-1]["domain"] == "cleanup"
    # from the CLI the same rules run, named as such
    assert (await w.board("run", client="cli"))["trigger"] == "cli"
    stored = await w.board("report")
    assert [r["trigger"] for r in stored["runs"]] == ["cli", "run-now", "run-now"]
    assert stored["next_run_at"] and not stored["running"]
    for _ in range(25):
        await runner.run("hourly")
    assert len((await w.board("report"))["runs"]) == cleanup.REPORT_RUNS
    # the timer: fires by itself, then schedules the next hour; shutdown leaves nothing behind
    Path(b.path, "a").write_text("hello\n")
    runner.start(0.01)
    for _ in patience():
        await asyncio.sleep(0.02)
        if not Path(b.path).exists():
            break
    assert not Path(b.path).exists()
    for _ in patience():  # the run still writes its report, then sets the next timer
        await asyncio.sleep(0.02)
        if runner._timer is not None:
            break
    assert runner._timer is not None and runner.next_run_at > time.time() * 1000 + 3_000_000
    # switching a rule on brings the next run close ("After a rule change")
    w.d.publish("settings.changed", {"settings": {}, "changed": ["theme"]})
    assert runner.next_run_at > time.time() * 1000 + 3_000_000
    w.d.publish("settings.changed", {"settings": {}, "changed": ["cleanup_inactive"]})
    assert runner.next_run_at < time.time() * 1000 + 60_000
    await runner.shutdown()
    assert runner._timer is None


async def test_inactive_workspaces_are_archived_and_come_back(trees):
    w = trees
    main, a, b, c = w.trees
    update_settings(
        w.d.paths, {"cleanup_inactive": True, "cleanup_inactive_days": 10, "cleanup_bots": False}
    )
    assert read_settings(w.d.paths).cleanup_inactive_action == "archive"
    age(w.d, a, 40)
    rows = await w.scan()
    assert (rows[a.id]["rule"], rows[a.id]["rule_action"]) == ("inactive", "archive")
    report = await w.board("run")
    assert report["counts"]["archived"] == 1 and report["counts"]["removed"] == 0
    assert not Path(a.path).exists()
    assert a.branch in run(w.repo, "branch", "--list", a.branch)  # the branch stays
    kept = w.d.service("workspace").get_worktree(a.id)
    assert kept.archived_at and a.id not in await w.scan()
    listed = (await w.board("archived"))["rows"]
    assert [(r["id"], r["branch"]) for r in listed] == [(a.id, a.branch)]
    with pytest.raises(rpc.RpcError):
        await w.board("unarchive", worktree_id=a.id, client="cli")
    await w.board("unarchive", worktree_id=a.id)
    assert Path(a.path, "a").read_text() == "hello\n"
    assert not w.d.service("workspace").get_worktree(a.id).archived_at
    assert a.id in await w.scan()
    # by hand: archive picked rows with their tokens, then forget one for good
    rows = await w.scan()
    result = await w.board("archive", confirmed={b.id: rows[b.id]["token"], c.id: "stale"})
    assert {r["id"]: (r["ok"], r.get("archived")) for r in result["results"]} == {
        b.id: (True, True),
        c.id: (False, None),
    }
    assert Path(c.path).exists() and not Path(b.path).exists()
    forgot = await w.board("remove", confirmed={b.id: "archived"})
    assert forgot["results"][0]["ok"] and forgot["results"][0]["deleted"]  # merged: branch goes
    assert not w.d.service("workspace").get_worktree(b.id)
    assert (await w.board("archived"))["rows"] == []
    # "delete" as the inactive action removes instead
    update_settings(w.d.paths, {"cleanup_inactive_action": "delete"})
    age(w.d, c, 40)
    assert (await w.board("run"))["counts"]["removed"] == 1


async def test_forced_removal_needs_the_name_and_keeps_the_branch(trees):
    w = trees
    main, a, b, c = w.trees
    Path(a.path, "a").write_text("local edit\n")
    Path(a.path, ".env").write_text("SECRET=1\n")
    run(Path(a.path), "commit", "--allow-empty", "-m", "never pushed")
    await w.board("pin", worktree_id=b.id)
    rows = await w.scan()
    assert set(rows[a.id]["reasons"]) >= {"dirty", "ignored", "unpushed"}
    assert "token" not in rows[a.id] and rows[a.id]["force_token"]
    # pinned, and the main checkout, cannot be forced at all
    assert "force_token" not in rows[b.id] and "force_token" not in rows[main.id]
    token = rows[a.id]["force_token"]
    for attempt in (
        dict(confirmed={a.id: token}),  # no name typed
        dict(confirmed={a.id: token}, force={a.id: "wrong name"}),
        dict(confirmed={a.id: "not-the-token"}, force={a.id: a.name}),
    ):
        result = await w.board("remove", **attempt)
        assert result["results"] == [dict(id=a.id, ok=False, reason="changed")]
    with pytest.raises(rpc.RpcError):
        await w.board("remove", client="cli", confirmed={a.id: token}, force={a.id: a.name})
    assert Path(a.path, ".env").exists()
    # the state the warning described changed: the token no longer fits
    Path(a.path, "another").write_text("x")
    result = await w.board("remove", confirmed={a.id: token}, force={a.id: a.name})
    assert not result["results"][0]["ok"]
    token = (await w.scan())[a.id]["force_token"]
    result = await w.board("remove", confirmed={a.id: token}, force={a.id: a.name})
    assert result["results"] == [dict(id=a.id, ok=True, deleted=False, archived=False, forced=True)]
    assert not Path(a.path).exists()
    assert "never pushed" in run(w.repo, "log", "-1", "--format=%s", a.branch)  # commits survive


async def test_ignore_active_unknown_base_and_squash_evidence(trees):
    w = trees
    main, a, b, c = w.trees
    update_settings(w.d.paths, {"cleanup_merged": True})
    land(w, a)
    # ignore holds until the workspace changes
    assert (await w.board("dismiss", ids=[a.id]))["count"] == 1
    rows = await w.scan()
    assert rows[a.id]["reasons"] == ["dismissed"] and not rows[a.id]["suggested"]
    assert rows[a.id]["force_token"]
    assert (await w.board("undismiss", ids=[a.id]))["count"] == 1
    assert (await w.scan())[a.id]["suggested"]
    await w.board("dismiss", ids=[a.id])
    run(Path(a.path), "commit", "--allow-empty", "-m", "new work")
    assert "dismissed" not in (await w.scan())[a.id]["reasons"]
    # the workspace open in the app is never suggested
    layout = read_layout(w.d.store, "main")
    layout.value.selected_worktree = b.id
    write_layout(w.d.store, "main", layout.value, layout.rev)
    assert (await w.scan())[b.id]["reasons"] == ["active"]
    # a base that no longer resolves: unknown, forceable, never a suggestion
    w.d.store.conn.execute("UPDATE worktrees SET base='gone/branch' WHERE id=?", (c.id,))
    row = (await w.scan())[c.id]
    assert row["reasons"] == ["unknown_base"] and row["force_token"] and not row["merged"]
    w.d.store.conn.execute("UPDATE worktrees SET base=? WHERE id=?", (c.base, c.id))
    # squash merge: other commit ids in the base, the same change; git proves it landed
    for n in (1, 2):
        Path(c.path, f"f{n}").write_text(f"{n}\n")
        run(Path(c.path), "add", "-A")
        run(Path(c.path), "commit", "-m", f"part {n}")
    row = (await w.scan())[c.id]
    assert not row["merged"] and "unmerged" in row["reasons"]
    run(w.repo, "merge", "--squash", c.branch)
    run(w.repo, "commit", "-m", "squashed")
    row = (await w.scan())[c.id]
    assert (row["landed"], row["merged"], row["reasons"], row["suggested"]) == (
        "squash",
        True,
        [],
        True,
    )
    result = await w.board("remove", confirmed={c.id: row["token"]})
    assert result["results"][0]["deleted"]  # the branch goes though `git branch -d` cannot see it
    assert not run(w.repo, "branch", "--list", c.branch)


async def test_merged_pull_request_is_evidence_only_for_its_own_head(trees, monkeypatch):
    w = trees
    main, a, b, c = w.trees
    from pepo.workspace import review

    run(Path(a.path), "commit", "--allow-empty", "-m", "work")
    head = run(Path(a.path), "rev-parse", "HEAD")
    assert await cleanup.landed(a, head, run(w.repo, "rev-parse", "main"), None) == ""
    evidence = dict(state="MERGED", headRefOid=head)
    assert await cleanup.landed(a, head, run(w.repo, "rev-parse", "main"), evidence) == "pr"
    stale = dict(state="MERGED", headRefOid="0" * 40)  # the PR merged an older head
    assert await cleanup.landed(a, head, run(w.repo, "rev-parse", "main"), stale) == ""
    assert review  # the board reads this through review.summary for GitHub remotes


async def test_columns_multi_card_actions_and_filters(trees, tmp_path):
    w = trees
    main, a, b, c = w.trees
    listing = await w.board("list")
    assert [col["id"] for col in listing["columns"]] == [
        "todo",
        "in-progress",
        "in-review",
        "completed",
    ]
    with pytest.raises(rpc.RpcError):
        await w.board("column_add", client="cli", label="Blocked")
    cols = (await w.board("column_add", label="  Blocked   by review "))["columns"]
    assert cols[-1] == dict(
        id="blocked-by-review",
        label="Blocked by review",
        color=cols[-1]["color"],
        icon="circle-dot",  # v2.14: orca's default icon for a status the person adds
    )
    # v2.14: every status has one of orca's icons; the four defaults keep orca's
    assert [col["icon"] for col in listing["columns"]] == [
        "circle",
        "conductor-progress",
        "conductor-review",
        "conductor-done",
    ]
    with pytest.raises(rpc.RpcError, match="Unknown status icon"):
        await w.board("column_icon", lane="blocked-by-review", filters={"icon": "sparkles"})
    with pytest.raises(rpc.RpcError):
        await w.board("column_icon", client="cli", lane="todo", filters={"icon": "flag"})
    cols = await w.board("column_icon", lane="blocked-by-review", filters={"icon": "ban"})
    assert cols["columns"][-1]["icon"] == "ban"
    assert "ban" in (await w.board("columns"))["icons"]
    for bad in (dict(label=""), dict(label="blocked BY review")):
        with pytest.raises(rpc.RpcError):
            await w.board("column_add", **bad)
    await w.board("column_rename", lane="blocked-by-review", label="Blocked")
    await w.board("column_move", lane="blocked-by-review", position=1)
    assert [c_["label"] for c_ in (await w.board("columns"))["columns"]] == [
        "Todo",
        "Blocked",
        "In progress",
        "In review",
        "Done",
    ]
    assert read_settings(w.d.paths).workspace_statuses[1]["id"] == "blocked-by-review"
    assert w.d.events_of("settings.changed")[-1]["changed"] == ["workspace_statuses"]
    # several cards at once
    moved = await w.board("move", ids=[a.id, b.id], lane="blocked-by-review")
    assert moved["count"] == 2
    rows = {r["id"]: r for r in (await w.board("list"))["rows"]}
    assert rows[a.id]["lane"] == rows[b.id]["lane"] == "blocked-by-review"
    with pytest.raises(rpc.RpcError):
        await w.board("move", ids=[a.id], lane="no-such-status")
    await w.board("pin", ids=[a.id, c.id])
    rows = {r["id"]: r for r in (await w.board("list"))["rows"]}
    assert rows[a.id]["pinned"] and rows[c.id]["pinned"] and not rows[b.id]["pinned"]
    await w.board("pin", ids=[a.id, c.id])  # all pinned already: the same key unpins them
    assert not any(r["pinned"] for r in (await w.board("list"))["rows"])
    await w.board("raise", ids=[b.id, a.id])
    manual = [
        r["id"]
        for r in (await w.board("list", manual=True))["rows"]
        if r["lane"] == "blocked-by-review"
    ]
    assert manual == [b.id, a.id]
    # removing a status sends its cards to the default one; the last status stays
    await w.board("column_remove", lane="blocked-by-review")
    rows = {r["id"]: r for r in (await w.board("list"))["rows"]}
    assert rows[a.id]["lane"] == "in-progress"
    for lane in ("todo", "in-review", "completed"):
        await w.board("column_remove", lane=lane)
    with pytest.raises(rpc.RpcError, match="at least one"):
        await w.board("column_remove", lane="in-progress")
    update_settings(w.d.paths, {}, reset=["workspace_statuses"])
    assert columns.lane_of("gone", columns.statuses(NS(workspace_statuses=None))) == "in-progress"
    # filters combine: text, active only, hide main, project, status
    other = make_repo(tmp_path / "other", files={"z": "z\n"})
    project2 = await w.d.invoke("project.add", {"path": str(other)})
    w.d.store.conn.execute(
        "INSERT INTO agent_sessions(id,agent,mode,worktree_id,created_at) VALUES ('s','claude','chat',?,1)",
        (b.id,),
    )
    await w.board("move", ids=[c.id], lane="in-review")

    async def ids(**filters):
        return {r["id"] for r in (await w.board("list", filters=filters))["rows"]}

    everything = await ids()
    assert len(everything) == 5
    assert await ids(active_only=True) == {b.id}
    assert await ids(hide_main=True) == {a.id, b.id, c.id}
    assert await ids(projects=[project2.id]) == everything - {main.id, a.id, b.id, c.id}
    assert await ids(lanes=["in-review"]) == {c.id}
    assert await ids(query="THIRD sample") == {c.id}
    assert await ids(query="claude") == {b.id}
    assert await ids(hide_main=True, projects=[w.project.id], lanes=["in-progress"], query="s") == {
        a.id,
        b.id,
    }
    assert await ids(active_only=True, lanes=["in-review"]) == set()


@pytest.fixture
async def linear(trees, monkeypatch):
    async with FakeLinear(api_key=KEY) as fake:
        for k, v in fake.env().items():
            monkeypatch.setenv(k, v)
        trees.d.register_service(
            "connectors",
            NS(list=lambda: [NS(kind="github", id="g"), NS(kind="linear", id="c1")],
               tokens=NS(get=lambda cid, key: KEY if (cid, key) == ("c1", "api_key") else None)),
        )  # fmt: skip
        yield fake


async def test_board_and_linear_issue_status_move_together(trees, linear):
    w = trees
    main, a, b, c = w.trees
    issue = linear.add_issue("ENG", "Login is slow")
    other = linear.add_issue("ENG", "Second")
    linked = await w.board("link", worktree_id=a.id, issue="eng-1")
    assert linked["issue"]["identifier"] == "ENG-1"
    assert w.d.service("workspace").get_worktree(a.id).linked_linear == "ENG-1"
    for bad, code in (
        ("ENG-99", rpc.ErrorCode.NOT_FOUND),
        ("not an id", rpc.ErrorCode.INVALID_PARAMS),
    ):
        with pytest.raises(rpc.RpcError) as error:
            await w.board("link", worktree_id=b.id, issue=bad)
        assert error.value.code == code
    await w.board("link", worktree_id=b.id, issue="ENG-2")
    # board to Linear: the column's name picks the workflow state
    moved = await w.board("move", ids=[a.id, b.id, c.id], lane="in-review")
    assert moved["sync"] == dict(updated=2, skipped=0, failed=0, messages=[])
    assert issue["state"]["name"] == other["state"]["name"] == "In Review"
    assert linear.updates == [("ENG-1", "In Review"), ("ENG-2", "In Review")]
    again = await w.board("move", ids=[a.id], lane="in-review")  # nothing changed, nothing sent
    assert again["sync"]["updated"] == 0 and len(linear.updates) == 2
    # no state of that name, or two of them: skipped, with the reason
    await w.board("column_add", label="Parked")
    assert (await w.board("move", ids=[a.id], lane="parked"))["sync"]["messages"] == [
        dict(kind="missing-workflow-state", status="Parked")
    ]
    linear.states_of("ENG").append({"id": "dup", "name": "done", "type": "completed"})
    assert (await w.board("move", ids=[a.id], lane="completed"))["sync"]["messages"] == [
        dict(kind="ambiguous-workflow-state", status="Done")
    ]
    linear.states_of("ENG").pop()
    # Linear to board: someone moves the issue there, the card follows here
    linear.move(issue, "In Progress")
    linear.move(other, "Todo", "unstarted")
    pulled = (await w.board("sync"))["sync"]
    assert (pulled["updated"], pulled["failed"]) == (2, 0)
    rows = {r["id"]: r for r in (await w.board("list"))["rows"]}
    assert (rows[a.id]["lane"], rows[b.id]["lane"]) == ("in-progress", "todo")
    assert rows[a.id]["linked_linear"] == "ENG-1"
    assert len(linear.updates) == 2  # a pull is not echoed back
    # the list itself pulls in the background at most once a minute
    linear.move(issue, "Done", "completed")
    w.d.service("workspace_actions").pulled_at = 0
    await w.board("list")
    for _ in patience():
        await asyncio.sleep(0.02)
        if w.d.service("workspace").get_worktree(a.id).lane == "completed":
            break
    assert w.d.service("workspace").get_worktree(a.id).lane == "completed"
    # the switch: off means the board moves alone
    update_settings(w.d.paths, {"board_sync_task_status": False})
    assert "sync" not in await w.board("move", ids=[a.id], lane="todo")
    assert issue["state"]["name"] == "Done"
    update_settings(w.d.paths, {"board_sync_task_status": True})
    # failures say what failed and never show the key
    linear.fail_next("BoardIssue", 500, "INTERNAL", f"boom {KEY}")
    failed = (await w.board("move", ids=[a.id], lane="in-review"))["sync"]
    assert failed["failed"] == 1 and KEY not in str(failed)
    await w.board("link", worktree_id=a.id, issue="")
    assert w.d.service("workspace").get_worktree(a.id).linked_linear is None
    w.d.services.pop("connectors")
    assert (await w.board("move", ids=[b.id], lane="in-review"))["sync"]["messages"] == [
        dict(kind="no-connection")
    ]


def demo(rows, calls, columns_=None):
    app = make()
    original = app.client.call
    cols = columns_ or [dict(id=x, label=x.title()) for x in ("todo", "in-progress", "done")]

    async def handle(method, params=None):
        if method != "workspace.board":
            return await original(method, params)
        calls.append(params)
        action = params["action"]
        if action == "move":
            for row in rows:
                if row["id"] in params["ids"]:
                    row["lane"] = params["lane"]
            return {"ok": True, "sync": dict(updated=1, skipped=0, failed=0, messages=[])}
        if action in ("remove", "archive"):
            return {
                "results": [
                    dict(id=k, ok=True, deleted=False, archived=action == "archive")
                    for k in params["confirmed"]
                ]
            }
        if action == "archived":
            return {
                "rows": [dict(id="old", name="old one", branch="b", path="/old", project="pepo")]
            }
        if action == "report":
            return {"runs": [dict(trigger="hourly", counts=dict(removed=1, archived=0, kept=2, failed=0),
                                  rows=[dict(outcome="removed", project="pepo", name="gone", reason="merged", keep="")])]}  # fmt: skip
        return {"rows": rows, "columns": cols}

    app.client.call = handle
    return app


def card(wid, **more):
    return dict(
        id=wid, project="pepo", project_id="p1", path="/" + wid, name=wid, branch="b-" + wid,
        lane="todo", pinned=False, agents=[], tasks=[], suggested=False, merged=False,
        reasons=[], ignored=False, is_main=False,
    ) | more  # fmt: skip


async def test_board_screen_marks_several_cards_and_manages_statuses():
    calls = []
    rows = [
        card("one"),
        card("two", project_id="p2", project="other"),
        card("three", linked_linear="ENG-7"),
    ]
    app = demo(rows, calls)
    async with app.run_test(size=(100, 30)) as pilot:
        await ready(pilot)
        app.push_screen(BoardScreen())
        await pilot.pause(0.2)
        screen = app.screen
        assert "ENG-7" in str(screen.options.get_option_at_index(3).prompt)
        await pilot.press("space", "down", "space", "right")
        await pilot.pause(0.2)
        move = next(c for c in calls if c["action"] == "move")
        assert set(move["ids"]) == {"one", "two"} and move["lane"] == "in-progress"
        assert "Linear: updated 1" in str(screen.query_one("#wb-message").render())
        assert screen.selected == {"one", "two"}
        await pilot.press("escape")
        assert not screen.selected and app.screen is screen
        # filters are sent to the daemon, combined
        await pilot.press("a", "h")
        await pilot.pause(0.2)
        assert calls[-1]["filters"] == dict(active_only=True, hide_main=True)
        await pilot.press("a", "h", "f")
        await pilot.pause(0.2)
        assert calls[-1]["filters"]["projects"] == ["p1"]
        await pilot.press("f")
        await pilot.pause(0.2)
        assert calls[-1]["filters"]["projects"] == ["p2"]
        await pilot.press("f")
        await pilot.pause(0.2)
        assert "projects" not in calls[-1]["filters"]
        # statuses: add one through the menu
        await pilot.press("c")
        await pilot.pause(0.1)
        await pilot.press("enter")
        await pilot.pause(0.1)
        await pilot.press("B", "l", "o", "c", "k", "e", "d", "enter")
        await pilot.pause(0.2)
        assert dict(action="column_add", label="Blocked") in calls
        # v2.14: a status's icon is picked from orca's list; the board draws it as a mark
        await pilot.press("c")
        await pilot.pause(0.1)
        await pilot.press("down", "down", "enter")
        await pilot.pause(0.1)
        picker = [str(o.prompt) for o in app.screen.query_one(OptionList).options]
        assert len(picker) == 16 and picker[0].split() == ["○", "Circle"]
        assert picker[12].split() == ["✗", "Blocked"]
        await pilot.press("down", "enter")
        await pilot.pause(0.2)
        icon = next(c for c in calls if c["action"] == "column_icon")
        assert icon["filters"] == {"icon": "circle-dot"} and icon["lane"]
        # link a Linear issue
        await pilot.press("l")
        await pilot.pause(0.1)
        await pilot.press("E", "N", "G", "-", "9", "enter")
        await pilot.pause(0.2)
        link = next(c for c in calls if c["action"] == "link")
        assert link["issue"] == "ENG-9" and link["worktree_id"] in {"one", "two", "three"}
        await pilot.press("y")
        await pilot.pause(0.2)
        assert calls[-2]["action"] == "sync" or any(c["action"] == "sync" for c in calls)


async def test_cleanup_screen_force_ignore_archived_and_activity():
    calls = []
    rows = [
        card("safe", token="t1", suggested=True, merged=True, rule="merged", rule_action="delete"),
        card("risky", reasons=["dirty", "unpushed"], force_token="f1"),
        card("held", reasons=["running"]),
    ]
    app = demo(rows, calls)
    async with app.run_test(size=(100, 30)) as pilot:
        await ready(pilot)
        app.push_screen(BoardScreen(cleanup=True))
        await pilot.pause(0.2)
        screen = app.screen
        text = str(screen.options.get_option_at_index(1).prompt)
        assert "Uncommitted changes" in text and "f removes it anyway" in text
        # force: the name has to be typed; the daemon gets the token and what was typed
        await pilot.press("down", "f")
        await pilot.pause(0.1)
        assert "Type the workspace name" in str(app.screen.query_one(".f-text").render())
        await pilot.press("r", "i", "s", "k", "y", "enter")
        await pilot.pause(0.2)
        forced = next(c for c in calls if c["action"] == "remove")
        assert forced["confirmed"] == {"risky": "f1"} and forced["force"] == {"risky": "risky"}
        await pilot.press("enter")
        await pilot.pause(0.2)
        # a row that cannot be forced says so
        await pilot.press("down", "down", "f")
        await pilot.pause(0.1)
        assert app.screen is screen and "cannot be forced" in str(
            screen.query_one("#wb-message").render()
        )
        await pilot.press("i")
        await pilot.pause(0.2)
        assert calls[-2] == dict(action="dismiss", ids=["held"])
        # archive needs the same one-time review as delete
        await pilot.press("home", "space", "A")
        assert screen.reviewing == "archive"
        await pilot.press("y")
        await pilot.pause(0.2)
        assert next(c for c in calls if c["action"] == "archive")["confirmed"] == {"safe": "t1"}
        await pilot.press("enter")
        await pilot.pause(0.2)
        # archived list: restore
        await pilot.press("v")
        await pilot.pause(0.2)
        assert screen.mode == "archived" and "old one" in str(
            screen.options.get_option_at_index(0).prompt
        )
        await pilot.press("u")
        await pilot.pause(0.2)
        assert dict(action="unarchive", worktree_id="old") in calls
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert screen.mode == "list" and app.screen is screen
        # activity: the stored runs
        await pilot.press("t")
        await pilot.pause(0.2)
        assert "Hourly · Removed 1" in str(screen.options.get_option_at_index(0).prompt)
        await pilot.press("enter")
        await pilot.pause(0.2)
        await pilot.press("R")
        await pilot.pause(0.2)
        assert any(c["action"] == "run" for c in calls)


def test_status_icons_have_a_mark_this_terminal_can_draw():
    """v2.14: orca's 16 icon ids, each drawn with pepo's allowed symbols and an ASCII form."""
    from pepo.tui import glyphs
    from pepo.tui.screens import board_icons
    from pepo.tui.screens.board import status_name
    from pepo.workspace import columns

    assert set(board_icons.MARKS) == set(columns.ICONS) and len(columns.ICONS) == 16
    for icon in columns.ICONS:
        assert not glyphs.bad_chars(board_icons.MARKS[icon]), icon
        assert board_icons.name(icon) != "p4.icon." + icon
    assert status_name({"label": "Done", "icon": "conductor-done"}) == "✓ Done"
    assert status_name({"label": "Mine"}) == "● Mine"  # no icon yet: orca's default
    before = glyphs.mode()
    glyphs.set_mode("ascii")
    try:
        assert status_name({"label": "Todo", "icon": "circle"}) == "o Todo"
        assert board_icons.mark("circle-play") == ">>"
    finally:
        glyphs.set_mode(before)
    # a setting written before icons, or with an icon pepo does not know, is repaired
    repaired = columns.statuses(
        NS(workspace_statuses=[{"id": "todo", "label": "Todo"}, {"label": "QA", "icon": "nope"}])
    )
    assert [c["icon"] for c in repaired] == ["circle", "circle-dot"]

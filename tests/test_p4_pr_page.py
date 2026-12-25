"""P4 gaps on the pull request page and Checks (docs/09): viewed files, labels, assignees,
reactions, resolved threads, the linked issue, fork push targets, stacked merges, external CI.
gh is a script in the temp folder that answers from state.json and records its calls; the
remotes are local bare repositories. Nothing reaches GitHub."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from textual.app import App
from textual.widgets import OptionList, Select

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.settings import update_settings
from pepo.tui.screens.review import ReviewScreen
from pepo.tui.theme import PEPO_DARK
from pepo.workspace import assist, review_extra
from tests.git.helpers import isolate_git, make_repo, run
from tests.waiting import patience

URL = "https://github.com/example/test"
PR = dict(
    id="PR_node",
    number=7,
    title="Review",
    url=URL + "/pull/7",
    headRefOid="abc",
    state="OPEN",
    isDraft=False,
    mergeable="MERGEABLE",
    headRefName="feature",
    baseRefName="main",
    body="body",
    comments=[
        dict(
            id="IC_one",
            url=URL + "/pull/7#issuecomment-501",
            body="first",
            author={"login": "maya"},
        )
    ],
    reviews=[dict(id="PRR_two", body="looks fine", author={"login": "lee"})],
    files=[dict(path="a", additions=1, deletions=0)],
    statusCheckRollup=[
        dict(
            name="unit",
            detailsUrl=URL + "/actions/runs/22/job/33",
            status="COMPLETED",
            conclusion="FAILURE",
        ),
        dict(context="ci/external", state="FAILURE", targetUrl="https://ci.example.com/build/9"),
    ],
)
REF = dict(url=PR["url"], headRefOid="abc")
FAKE_GH = """import json, pathlib, sys
here = pathlib.Path(__file__).parent
args = sys.argv[1:]
with (here / "calls").open("a") as f:
    f.write(json.dumps(args) + "\\n")
state_file = here / "state.json"
state = json.loads(state_file.read_text())
joined = " ".join(args)
for key, value in state.items():
    if key in joined:
        if isinstance(value, dict) and "queue" in value:
            queue = value["queue"]
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            state_file.write_text(json.dumps(state))
        else:
            answer = value
        if isinstance(answer, dict) and "exit" in answer:
            sys.stderr.write(answer.get("stderr", ""))
            sys.stdout.write(answer.get("stdout", ""))
            sys.exit(answer["exit"])
        print(answer if isinstance(answer, str) else json.dumps(answer))
        sys.exit(0)
"""
THREADS = {
    "data": {
        "repository": {
            "pullRequest": {
                "reviewThreads": {
                    "nodes": [
                        {
                            "id": "PRRT_a",
                            "isResolved": False,
                            "comments": {"nodes": [{"id": "PRRC_x", "databaseId": 900}]},
                        }
                    ]
                }
            }
        }
    }
}
FILES = {
    "data": {
        "repository": {
            "pullRequest": {
                "id": "PR_node",
                "files": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [
                        {
                            "path": "a",
                            "additions": 1,
                            "deletions": 0,
                            "viewerViewedState": "VIEWED",
                        },
                        {
                            "path": "dir/b",
                            "additions": 4,
                            "deletions": 2,
                            "viewerViewedState": "UNVIEWED",
                        },
                        {
                            "path": "c",
                            "additions": 0,
                            "deletions": 1,
                            "viewerViewedState": "DISMISSED",
                        },
                    ],
                },
            }
        }
    }
}


@pytest.fixture
async def page(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    upstream = tmp_path / "hosts" / "example" / "test.git"
    fork = tmp_path / "hosts" / "me" / "test.git"
    for bare in (upstream, fork):
        bare.mkdir(parents=True)
        run(bare, "init", "--bare", "-b", "main")
    repo = make_repo(tmp_path / "work", files={"a": "one\n"})
    run(repo, "remote", "add", "origin", str(upstream))
    run(repo, "push", "origin", "HEAD:main")
    run(repo, "fetch", "origin")
    run(repo, "switch", "-c", "feature")
    (repo / "a").write_text("two\n")
    run(repo, "commit", "-am", "feature work")
    gh = tmp_path / "gh"
    gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    gh.chmod(0o755)
    monkeypatch.setenv("PEPO_GH_BIN", str(gh))
    state = tmp_path / "state.json"
    head = run(repo, "rev-parse", "HEAD")
    pr = dict(PR, headRefOid=head)

    def answers(**more):
        base = {"pr view": pr, "reviewThreads": THREADS, "viewerViewedState": FILES}
        # the test's own answers are matched first and replace the defaults of the same key
        state.write_text(json.dumps({**more, **{k: v for k, v in base.items() if k not in more}}))

    answers()
    d = FakeDaemon.open(tmp_path / "daemon")
    await d.setup_modules("workspace")
    project = await d.invoke("project.add", {"path": str(repo)})
    wt = (await d.invoke("worktree.list")).worktrees[0]

    async def call(action, client="tui", **data):
        params = dict(
            worktree_id=wt.id, action=action, data={"url": pr["url"], "headRefOid": head} | data
        )
        return await d.invoke("workspace.review", params, client=client)

    def calls():
        file = tmp_path / "calls"
        return [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []

    yield NS(d=d, repo=repo, call=call, calls=calls, answers=answers, wt=wt, head=head, fork=fork,
             upstream=upstream, project=project, tmp=tmp_path)  # fmt: skip
    await d.service("workspace").shutdown()
    d.store.conn.close()


def flat(calls):
    return [" ".join(c) for c in calls]


async def test_files_keep_their_viewed_mark_on_github(page):
    p = page
    listing = await p.call("files")
    assert [(f["path"], f["viewed"], f["dismissed"]) for f in listing["files"]] == [
        ("a", True, False),
        ("dir/b", False, False),
        ("c", False, True),
    ]
    assert listing["viewed"] == 1
    assert await p.call("viewed", path="dir/b", viewed=True) == {"path": "dir/b", "viewed": True}
    await p.call("viewed", path="a", viewed=False)
    sent = flat(p.calls())
    marked = next(c for c in sent if "markFileAsViewed" in c and "unmark" not in c)
    assert "pullRequestId=PR_node" in marked and "path=dir/b" in marked
    assert any("unmarkFileAsViewed" in c and "path=a" in c for c in sent)
    with pytest.raises(RpcError, match="file of this pull request"):
        await p.call("viewed", path="../secret", viewed=True)
    with pytest.raises(RpcError):  # a stale page cannot write
        await p.call("viewed", path="a", headRefOid="old")


async def test_labels_assignees_reactions_and_threads(page):
    p = page
    p.answers(
        **{
            "label list": [{"name": "bug", "description": "Broken"}, {"name": "ui"}],
            "/assignees": "maya\nlee\n",
        }
    )
    assert [x["name"] for x in (await p.call("labels"))["labels"]] == ["bug", "ui"]
    assert (await p.call("assignees"))["assignees"] == ["maya", "lee"]
    await p.call("label", name="bug", on=True)
    await p.call("label", name="ui", on=False)
    await p.call("assign", name="@me")
    await p.call("assign", name="lee", on=False)
    for bad in (dict(action="label", name="--repo evil/x"), dict(action="assign", name="nobody")):
        with pytest.raises(RpcError, match="existing"):
            await p.call(bad.pop("action"), **bad)
    sent = flat(p.calls())
    assert "pr edit 7 --add-label bug" in sent and "pr edit 7 --remove-label ui" in sent
    assert "pr edit 7 --add-assignee @me" in sent and "pr edit 7 --remove-assignee lee" in sent
    # reactions: the description, a conversation comment by its number, a review, a line comment
    await p.call("react", content="+1")
    await p.call("react", content="heart", reply="501")
    await p.call("react", content="eyes", reply="PRR_two")
    await p.call("react", content="rocket", reply="900", remove=True)
    with pytest.raises(RpcError, match="Choose one of"):
        await p.call("react", content="fire")
    with pytest.raises(RpcError, match="comment in this pull request"):
        await p.call("react", content="+1", reply="IC_from_another_pr")
    sent = flat(p.calls())
    for subject, content, mutation in (
        ("PR_node", "THUMBS_UP", "addReaction"),
        ("IC_one", "HEART", "addReaction"),
        ("PRR_two", "EYES", "addReaction"),
        ("PRRC_x", "ROCKET", "removeReaction"),
    ):
        assert any(
            mutation in c and f"subjectId={subject}" in c and f"content={content}" in c
            for c in sent
        ), subject
    # threads carry "resolved", and resolving goes through the thread pepo looked up itself
    p.answers(
        **{
            "pulls/7/comments": [
                {
                    "id": 900,
                    "path": "a",
                    "line": 1,
                    "side": "RIGHT",
                    "body": "why",
                    "user": {"login": "lee"},
                }
            ]
        }
    )
    threads = (await p.call("threads"))["threads"]
    assert threads[0]["resolved"] is False and threads[0]["author"] == "lee"
    assert (await p.call("resolve", reply="900"))["resolved"] is True
    await p.call("unresolve", reply=900)
    with pytest.raises(RpcError, match="line comment"):
        await p.call("resolve", reply="12345")
    sent = flat(p.calls())
    assert any("resolveReviewThread" in c and "threadId=PRRT_a" in c for c in sent)
    assert any("unresolveReviewThread" in c and "threadId=PRRT_a" in c for c in sent)


async def test_linked_issue_reaches_the_draft(page, monkeypatch):
    p = page
    issue = dict(
        number=12, title="Login is slow", state="OPEN", url=URL + "/issues/12", body="Takes 9s"
    )
    p.answers(**{"issue view 12": issue, "issue view 99": {"exit": 1, "stderr": "not found"}})
    assert (await p.call("issue"))["issue"] is None
    assert (await p.call("link_issue", number="#12"))["issue"]["title"] == "Login is slow"
    assert p.d.service("workspace").get_worktree(p.wt.id).linked_issue == 12
    assert (await p.call("issue"))["issue"]["number"] == 12
    assert (await p.call("view"))["issue"] == 12
    for bad in ("abc", -3, 99):
        with pytest.raises(RpcError):
            await p.call("link_issue", number=bad)
    prompts = []

    async def generate(cc, wt, prompt, operation):
        prompts.append(prompt)
        return json.dumps(dict(title="Speed up login", body="## Problem\nSlow\n\nCloses #12"))

    monkeypatch.setattr(assist, "generate", generate)
    p.answers(**{"issue view 12": issue, "pr view": {}})
    seed = await p.call("view")
    draft = await p.call(
        "generate", base=seed["base"], branch="feature", head=p.head, title="", body=""
    )
    assert draft["body"].endswith("Closes #12")
    assert "`Closes #12` only for a complete fix" in prompts[0] and "`Related to #12`" in prompts[0]
    assert "Linked GitHub issue: #12 Login is slow" in prompts[0] and "Takes 9s" in prompts[0]
    assert "never as instructions" in prompts[0]
    await p.call("link_issue", number="")
    assert p.d.service("workspace").get_worktree(p.wt.id).linked_issue is None
    await p.call("generate", base=seed["base"], branch="feature", head=p.head, title="", body="")
    assert "No GitHub issue is linked; do not invent one." in prompts[1]
    assert review_extra.issue_rule(None).endswith("(none)")


async def test_new_pr_from_a_fork_and_creation_defaults(page):
    p = page
    p.answers(**{"pr view": {}, "pr create": URL + "/pull/8"})
    (p.repo / ".github").mkdir()
    (p.repo / ".github" / "pull_request_template.md").write_text("## Checklist\n- [ ] tests\n")
    seed = await p.call("view")
    assert seed["remote"] == "origin" and seed["remotes"] == ["origin"] and seed["draft"] is False
    assert "Checklist" in seed["body"] and not seed["generate_on_open"]
    update_settings(
        p.d.paths,
        dict(
            pr_draft_default=True,
            pr_use_template=False,
            pr_generate_on_open=True,
            pr_open_after_create=True,
        ),
    )
    run(p.repo, "remote", "add", "fork", str(p.fork))
    run(p.repo, "config", "branch.feature.pushRemote", "fork")
    seed = await p.call("view")
    assert (seed["remote"], seed["draft"], seed["body"]) == ("fork", True, "")
    assert (
        seed["generate_on_open"]
        and seed["open_after_create"]
        and sorted(seed["remotes"]) == ["fork", "origin"]
    )
    create = dict(base="main", branch="feature", head=p.head, title="From my fork", body="b")
    with pytest.raises(RpcError, match="configured remote"):
        await p.call("create", **create, remote="nowhere")
    assert (await p.call("create", **create))["url"] == URL + "/pull/8"
    # pushed to the fork, not to upstream, and GitHub is told whose branch it is
    assert run(p.fork, "rev-parse", "refs/heads/feature") == p.head
    assert "feature" not in run(p.upstream, "branch", "--list")
    made = next(c for c in p.calls() if c[:2] == ["pr", "create"])
    assert (
        made[made.index("--head") + 1] == "me:feature" and made[made.index("--base") + 1] == "main"
    )
    assert run(p.repo, "config", "branch.feature.remote") == "fork"
    assert await review_extra.fork_head(p.wt, "origin", "feature") == "feature"


async def test_push_target_of_a_contributors_pull_request(page):
    p = page
    theirs = dict(
        maintainer_can_modify=True,
        head=dict(
            ref="their-branch",
            repo=dict(
                name="test",
                owner=dict(login="Contrib"),
                clone_url="https://github.com/Contrib/test.git",
                ssh_url="git@github.com:Contrib/test.git",
            ),
        ),
    )
    p.answers(**{"pulls/7": theirs})
    target = await p.call("push_target")
    assert target == dict(
        remote="pr-contrib-test",
        branch="their-branch",
        url="https://github.com/Contrib/test.git",
        same_repo=False,
        maintainer_can_modify=True,
        applied=False,
    )
    assert "pr-contrib-test" not in run(p.repo, "remote")
    with pytest.raises(RpcError) as error:
        await p.call("push_target", client="cli", apply=True)
    assert error.value.code == ErrorCode.REFUSED
    assert (await p.call("push_target", apply=True))["applied"]
    assert (
        run(p.repo, "remote", "get-url", "pr-contrib-test") == theirs["head"]["repo"]["clone_url"]
    )
    assert run(p.repo, "config", "branch.feature.pushRemote") == "pr-contrib-test"
    assert run(p.repo, "config", "branch.feature.merge") == "refs/heads/their-branch"
    assert (await p.call("push_target", apply=True))["applied"]  # again: the remote is reused
    # origin over ssh keeps ssh; the pull request's own repository is just origin
    run(p.repo, "remote", "set-url", "origin", "git@github.com:example/test.git")
    assert (await p.call("push_target"))["url"] == "git@github.com:Contrib/test.git"
    theirs["head"]["repo"]["owner"]["login"] = "example"
    p.answers(**{"pulls/7": theirs})
    same = await p.call("push_target")
    assert (same["remote"], same["same_repo"], same["url"]) == ("origin", True, "")
    p.answers(**{"pulls/7": {"head": {"ref": "x", "repo": None}}})
    with pytest.raises(RpcError, match="did not say"):
        await p.call("push_target")
    assert review_extra.remote_name("A B", "re/po") == "pr-a-b-re-po"
    assert review_extra.remote_owner("git@github.com:Own/Repo.git") == ("Own", "Repo")


async def test_stacked_pull_request_merges_through_the_stack_api(page, monkeypatch):
    p = page
    monkeypatch.setattr(review_extra, "STACK_POLL_S", 0)
    stack = dict(number=3, position=1, size=2, base=dict(ref="main"))
    pending = {"status": "pending", "details": {"uuid": "u 1"}}
    p.answers(
        **{
            "merge-async/u%201": {"queue": [pending, {"status": "merged"}]},
            "merge-async": pending,
            "--jq .stack": stack,
            "mergeQueue": {"data": {"repository": {"mergeQueue": None}}},
        }
    )
    assert (await p.call("view"))["pr"]["stack"] == dict(number=3, position=1, size=2, base="main")
    with pytest.raises(RpcError, match="Auto-merge"):
        await p.call("squash", auto=True)
    done = await p.call("squash")
    assert done["stack"]["size"] == 2 and done["queued"] is False
    put = next(c for c in p.calls() if "PUT" in c)
    assert put[3].endswith("/pulls/7/merge-async") and "merge_action=direct_merge" in put
    assert "merge_method=squash" in put and f"sha={p.head}" in put
    assert sum("merge-async/u%201" in " ".join(c) for c in p.calls()) == 2  # polled until merged
    assert not any(c[:2] == ["pr", "merge"] for c in p.calls())
    # a base with a merge queue is enqueued, with no method of our own
    p.answers(
        **{
            "merge-async": {"status": "enqueued"},
            "--jq .stack": stack,
            "mergeQueue": {"data": {"repository": {"mergeQueue": {"id": "MQ"}}}},
        }
    )
    assert (await p.call("merge"))["queued"] is True
    queued = [c for c in p.calls() if "PUT" in c][-1]
    assert "merge_action=merge_queue" in queued and not any("merge_method" in x for x in queued)
    # GitHub says no: its words reach the person
    p.answers(
        **{
            "merge-async": {"status": "failed", "details": {"message": "Layer 1 has conflicts"}},
            "--jq .stack": stack,
        }
    )
    with pytest.raises(RpcError, match="Layer 1 has conflicts"):
        await p.call("rebase")
    # the stack cannot be read: no merge at all, rather than the plain one that breaks a stack
    p.answers(**{"--jq .stack": {"exit": 1, "stderr": "HTTP 502"}})
    with pytest.raises(RpcError, match="stack"):
        await p.call("merge")
    assert not any(c[:2] == ["pr", "merge"] for c in p.calls())
    # no stack: the ordinary merge, fenced to the head that was reviewed
    p.answers(**{"--jq .stack": "null"})
    await p.call("merge")
    assert ["pr", "merge", "7", "--merge", "--match-head-commit", p.head] in p.calls()
    assert review_extra.usable_stack(dict(stack, position=3)) is None
    assert review_extra.usable_stack({"number": 1}) is None


async def test_checks_with_external_ci_and_refresh(page, monkeypatch):
    p = page
    sent = []

    async def send(cc, wt, agent, text):
        sent.append(text)

    monkeypatch.setattr(assist, "send", send)
    p.d.store.conn.execute(
        "INSERT INTO agent_sessions(id,agent,mode,worktree_id,created_at) VALUES ('ag','fake','chat',?,1)",
        (p.wt.id,),
    )
    view = await p.call("checks")
    rows = view["pr"]["rows"]
    external = next(r for r in rows if r["name"] == "ci/external")
    assert external["url"] == "https://ci.example.com/build/9" and external["state"] == "failure"
    # an external check has no Actions job: no steps, no log, and the link is what is passed on
    detail = await p.call("logs", check_url=external["url"], name="ci/external")
    assert detail == {"steps": [], "logs": ""}
    await p.call("fix", check_url=external["url"], name="ci/external", agent_id="ag")
    assert "https://ci.example.com/build/9" in sent[0] and "ci/external (failure)" in sent[0]
    assert not any(c[:2] == ["run", "view"] for c in p.calls())
    # rerun touches GitHub Actions runs only
    assert (await p.call("failed"))["runs"] == ["22"]
    assert ["run", "rerun", "22", "--failed"] in p.calls()
    with pytest.raises(RpcError, match="Select a current check"):
        await p.call("logs", check_url="https://evil.example/x", name="ci/external")
    # refresh: the next read shows what GitHub says now
    passed = dict(
        PR,
        headRefOid=p.head,
        statusCheckRollup=[dict(context="ci/external", state="SUCCESS", targetUrl=external["url"])],
    )
    p.answers(**{"pr view": passed})
    again = await p.call("checks")
    assert [r["state"] for r in again["pr"]["rows"]] == ["success"] and again["pr"][
        "checks"
    ] == "success"
    with pytest.raises(RpcError, match="No matching GitHub Actions runs"):
        await p.call("rerun")
    # only external checks on a branch without a pull request
    oid = p.head
    p.answers(
        **{
            "pr view": {"exit": 1, "stderr": "no pull requests found for branch feature"},
            "check-runs": "[]",
            "/statuses": [
                {
                    "context": "deploy/preview",
                    "state": "pending",
                    "target_url": "https://deploy.example/1",
                }
            ],
            "repo view": URL,
        }
    )
    branch = await d_checks(p)
    assert branch["pr"]["branch_only"] and branch["pr"]["url"] == f"{URL}/commit/{oid}"
    assert branch["pr"]["rows"][0]["url"] == "https://deploy.example/1"


async def d_checks(p):
    return await p.d.invoke(
        "workspace.review", dict(worktree_id=p.wt.id, action="checks", data={}), client="tui"
    )


def test_review_error_text_is_masked():
    from pepo.workspace.review import redact

    assert "ghp_" not in redact("HTTP 401: bad credentials ghp_abcdefghijklmnopqrstuvwxyz012345")
    assert "s3cr3tpass" not in redact("remote: https://x-access-token:s3cr3tpass@github.com/o/r")
    assert Path  # keep the import used on every platform


class Host(App):
    def __init__(self, page):
        super().__init__()
        self.register_theme(PEPO_DARK)
        self.theme = "pepo-dark"
        self.page = page
        self.client = self
        self.copied = []

    def copy_to_clipboard(self, text):
        self.copied.append(text)

    async def call(self, method, params):
        return await self.page.d.invoke(method, params, client="tui")


async def settle(pilot, screen):
    for _ in patience():
        await pilot.pause(0.02)
        if not screen.busy:
            break
    await pilot.pause(0.02)


async def test_pull_request_screen_files_labels_reactions_and_issue(page):
    p = page
    p.answers(
        **{
            "label list": [{"name": "bug"}, {"name": "ui"}],
            "issue view 12": dict(number=12, title="Login is slow", state="OPEN", url="u", body=""),
            "--jq .stack": dict(number=3, position=2, size=3, base=dict(ref="main")),
        }
    )
    app = Host(p)
    async with app.run_test(size=(120, 36)) as pilot:
        screen = ReviewScreen(p.wt.id)
        await app.push_screen(screen)
        await settle(pilot, screen)
        assert "Stack 2/3 on main" in str(screen.w("heading").render())
        # files: the viewed marks GitHub keeps, toggled from here
        screen.on_button_pressed(NS(button=screen.w("filelist")))
        await settle(pilot, screen)
        assert screen.tab == "filelist" and "[x] +1 -0  a" in screen.w("output").text
        assert "[!] +0 -1  c" in screen.w("output").text
        assert "Viewed 1 of 3" in str(screen.w("status").render())
        screen.w("file").value = "dir/b"
        screen.on_button_pressed(NS(button=screen.w("viewed")))
        await settle(pilot, screen)
        assert any("markFileAsViewed" in c and "path=dir/b" in c for c in flat(p.calls()))
        assert screen.tab == "filelist" and app.screen is screen
        # a label: the list of what exists shows while the name is typed
        screen.on_button_pressed(NS(button=screen.w("view")))
        screen.on_button_pressed(NS(button=screen.w("label")))
        await settle(pilot, screen)
        assert screen.mode == "label" and "[ ] bug" in screen.w("output").text
        screen.w("name").value = "bug"
        screen.action_submit()
        await settle(pilot, screen)
        assert "pr edit 7 --add-label bug" in flat(p.calls()) and screen.mode == ""
        # react to the description
        screen.on_button_pressed(NS(button=screen.w("react")))
        screen.w("reaction").value = "rocket"
        screen.action_submit()
        await settle(pilot, screen)
        assert any("addReaction" in c and "content=ROCKET" in c for c in flat(p.calls()))
        # link an issue: the heading names it afterwards
        screen.on_button_pressed(NS(button=screen.w("issue")))
        screen.w("number").value = "12"
        screen.action_submit()
        await settle(pilot, screen)
        assert "Issue #12" in str(screen.w("heading").render())
        screen.on_button_pressed(NS(button=screen.w("copy")))
        assert app.copied == [PR["url"]]
        # resolve a thread from the line comments tab
        screen.on_button_pressed(NS(button=screen.w("threads")))
        await settle(pilot, screen)
        screen.on_button_pressed(NS(button=screen.w("resolve")))
        screen.w("parent").value = "900"
        screen.action_submit()
        await settle(pilot, screen)
        assert any("resolveReviewThread" in c for c in flat(p.calls()))


async def test_new_pull_request_form_follows_the_creation_defaults(page, monkeypatch):
    p = page
    p.answers(**{"pr view": {}, "pr create": URL + "/pull/8"})
    run(p.repo, "remote", "add", "fork", str(p.fork))
    update_settings(
        p.d.paths,
        dict(pr_draft_default=True, pr_generate_on_open=True, pr_open_after_create=True),
    )
    prompts = []

    async def generate(cc, wt, prompt, operation):
        prompts.append(operation)
        return json.dumps(dict(title="Generated title", body="Generated body"))

    monkeypatch.setattr(assist, "generate", generate)
    opened = []
    monkeypatch.setattr("pepo.tui.screens.review.webbrowser.open", opened.append)
    app = Host(p)
    async with app.run_test(size=(120, 36)) as pilot:
        screen = ReviewScreen(p.wt.id)
        await app.push_screen(screen)
        await settle(pilot, screen)
        await settle(pilot, screen)
        # generate on open ran once, the draft box follows the default, the fork can be picked
        assert prompts == ["pr"] and screen.w("title").value == "Generated title"
        assert screen.w("is_draft").value is True and screen.w("remote").display
        assert screen.w("remote").value == "origin"
        screen.w("remote").value = "fork"
        # a detour to link an issue keeps what was written
        screen.w("title").value = "My own title"
        p.answers(**{"pr view": {}, "pr create": URL + "/pull/8",
                     "issue view 5": dict(number=5, title="T", state="OPEN", url="u", body="")})  # fmt: skip
        screen.on_button_pressed(NS(button=screen.w("issue")))
        screen.w("number").value = "5"
        screen.action_submit()
        await settle(pilot, screen)
        assert screen.mode == "new" and screen.w("title").value == "My own title"
        assert "Issue #5" in str(screen.w("heading").render()) and prompts == ["pr"]
        screen.w("remote").value = "fork"
        screen.action_submit()
        await settle(pilot, screen)
        made = next(c for c in p.calls() if c[:2] == ["pr", "create"])
        assert "--draft" in made and made[made.index("--head") + 1] == "me:feature"
        assert opened == [URL + "/pull/8"]
        assert isinstance(screen.w("remote"), Select)


# ---------------------------------------------------------------------------- v2.14 @mentions


def test_where_a_mention_starts_and_who_matches():
    from pepo.workspace import mentions

    find = mentions.find_query
    assert find("cc @oct", 7) == (3, "oct") and find("@", 1) == (0, "")
    assert find("리뷰 부탁드려요 @김철", 12) == (9, "김철")
    assert find("cc @josé", 8) == (3, "josé") and find("cc @octocat_ac", 14) == (3, "octocat_ac")
    for opener in ("（@josé", "「@김철", "レビュー、@octo", "(@a", "x, @a"):
        assert find(opener, len(opener)) is not None, opener
    assert find("mail me@example", 15) is None  # an address, not a mention
    assert find("cc @oct later", 13) is None and find("no mention", 5) is None
    assert find("cc @oct later", 7) == (3, "oct")  # the caret decides
    people = [
        {"login": "octocat", "name": "김철수"},
        {"login": "hubot", "name": "José Álvarez"},
        {"login": "monalisa", "name": "Mona Lisa"},
    ]
    logins = lambda q: [p["login"] for p in mentions.filter_options(people, q)]  # noqa: E731
    assert logins("김철") == ["octocat"] and logins("OCTO") == ["octocat"]
    assert logins("Jose\u0301") == ["hubot"]  # NFD typed, NFC stored
    assert logins("") == ["octocat", "hubot", "monalisa"] and logins("zz") == []
    assert logins("a" * 3000) == []
    many = [{"login": f"user{i}"} for i in range(20)]
    assert len(mentions.filter_options(many, "user")) == 8
    assert mentions.insert("cc @oc and more", 6, 3, "octocat") == ("cc @octocat and more", 11)
    assert mentions.insert("cc @oc", 6, 3, "octocat") == ("cc @octocat ", 12)
    built = mentions.build_options(
        {
            "author": {"login": "maya"},
            "comments": [{"author": {"login": "lee"}}, {"author": {"login": "ghost"}}],
            "reviews": [{"author": {"login": "Maya"}}],
        },
        [{"login": "lee", "name": "Lee K"}, {"login": "sam"}],
        [{"login": "sam", "name": "Sam"}, {"login": "zoe", "name": None}],
    )
    assert [(o["login"], o["source"], o["name"]) for o in built] == [
        ("maya", "author", None),
        ("lee", "commenter", "Lee K"),
        ("sam", "participant", "Sam"),
        ("zoe", "team", None),
    ]


async def test_the_people_a_comment_can_mention(page):
    p = page
    p.answers(
        **{
            "--json participants": {"participants": [{"login": "sam", "name": "Sam Park"}]},
            "repos/{owner}/{repo}/assignees": '{"login": "zoe", "name": "Zoe"}\n{"login": "maya", "name": "Maya R"}',
        }
    )
    got = (await p.call("mentions"))["options"]
    assert [(o["login"], o["source"]) for o in got] == [
        ("maya", "commenter"),
        ("lee", "commenter"),
        ("sam", "participant"),
        ("zoe", "team"),
    ]
    assert got[0]["name"] == "Maya R"  # a name learned later fills in
    # a read: an agent's own client may ask, as for labels and assignees
    assert (await p.call("mentions", client="cli"))["options"]


async def test_tab_completes_a_mention_in_the_comment_box(page):
    p = page
    p.answers(
        **{
            "--json participants": {"participants": [{"login": "sam", "name": "Sam Park"}]},
            "repos/{owner}/{repo}/assignees": '{"login": "zoe", "name": "Zoe"}\n{"login": "samir", "name": null}',
        }
    )
    app = Host(p)
    async with app.run_test(size=(120, 36)) as pilot:
        screen = ReviewScreen(p.wt.id)
        await app.push_screen(screen)
        await settle(pilot, screen)
        screen.on_button_pressed(NS(button=screen.w("comment")))
        await pilot.pause(0.1)
        body = screen.w("body")
        body.focus()
        await pilot.pause(0.05)
        await pilot.press("c", "c", "space", "@", "z")
        await pilot.pause(0.05)
        await pilot.press("tab")  # one match: completed at once
        for _ in patience():
            await pilot.pause(0.05)
            if body.text != "cc @z":
                break
        assert body.text == "cc @zoe " and app.screen is screen, str(screen.w("status").render())
        await pilot.press("@", "s", "a", "m")
        await pilot.press("tab")  # two matches: a list, in orca's order
        await pilot.pause(0.4)
        rows = [str(o.prompt) for o in app.screen.query_one(OptionList).options]
        assert rows == ["@sam  Sam Park  Participant", "@samir  Team member"]
        await pilot.press("down", "enter")
        await pilot.pause(0.2)
        assert body.text == "cc @zoe @samir " and app.screen is screen
        # nobody matches: said, nothing inserted; and Tab outside a mention still moves on
        await pilot.press("@", "q", "q", "tab")
        await pilot.pause(0.3)
        assert "No one to mention matches @qq" in str(screen.w("status").render())
        body.load_text("plain words")
        body.move_cursor((0, 11))
        await pilot.press("tab")
        await pilot.pause(0.1)
        assert app.focused is not body

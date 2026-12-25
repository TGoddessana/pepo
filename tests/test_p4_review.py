import asyncio
import json
from types import SimpleNamespace

import pytest
from textual.app import App

from pepo.contracts.rpc import RpcError
from pepo.git.runner import git
from pepo.tui.screens.review import ReviewScreen
from pepo.workspace import assist, review
from tests.waiting import patience

URL = "https://github.com/example/test"
JOB = URL + "/actions/runs/22/job/33"
PR = dict(
    number=7,
    title="Review [red]",
    url=URL + "/pull/7",
    headRefOid="abc",
    state="OPEN",
    isDraft=False,
    mergeable="MERGEABLE",
    headRefName="feature",
    baseRefName="main",
    body="body",
    statusCheckRollup=[
        dict(context="build", state="SUCCESS"),
        dict(name="test", detailsUrl=JOB, status="COMPLETED", conclusion="FAILURE"),
    ],
)
REF = dict(url=PR["url"], headRefOid="abc")


@pytest.fixture
async def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for cmd in [
        "init -b main",
        "config user.name test",
        "config user.email a@b.c",
        "commit --allow-empty -m init",
        "switch -c feature",
        "init --bare remote.git",
        "remote add origin remote.git",
    ]:
        await git(*cmd.split(), cwd=tmp_path)
    (tmp_path / "file").write_text("patch data")
    await git("add", "file", cwd=tmp_path)
    await git("commit", "-m", "feature", cwd=tmp_path)
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
echo "$@" >> calls
case "$1 $2" in
"pr view") if [ -f pr ]; then cat pr; else echo 'no pull requests found for branch feature' >&2; exit 1; fi;;
"pr create") echo https://github.com/example/test/pull/7;;
"pr diff") echo +patch;;
"run view") case "$*" in *--json*) echo '{"jobs":[{"databaseId":33,"steps":[{"name":"build","conclusion":"failure"}]}]}' ;; *) echo 'test failed';; esac;;
esac
""")
    gh.chmod(0o755)
    monkeypatch.setenv("PEPO_GH_BIN", str(gh))
    monkeypatch.setattr(assist, "targets", lambda *_: [dict(id="a", agent="codex", mode="chat")])
    return SimpleNamespace(id="w", path=str(tmp_path), base="origin/main")


async def test_create(repo, tmp_path, monkeypatch):
    async def generate(cc, wt, prompt, operation="commit"):
        assert "patch data" in prompt and "custom" in prompt and operation == "pr"
        assert "No GitHub issue is linked" in prompt
        return '{"title":"title","body":"body"}'

    monkeypatch.setattr(assist, "generate", generate)
    monkeypatch.setattr(review, "read_settings", lambda _: SimpleNamespace(pr_prompt="custom"))
    cc = SimpleNamespace(daemon=SimpleNamespace(paths=None))
    seed = await review.execute(cc, repo, "view", {})
    assert seed["base"] == "main"
    with pytest.raises(ValueError):
        await review.execute(cc, repo, "create", dict(seed, base="feature"))
    fields = await review.execute(cc, repo, "generate", seed)
    assert fields["title"] == "title"
    result = await review.execute(cc, repo, "create", seed | fields | dict(draft=True))
    assert result["url"] == PR["url"]
    assert "--draft" in (tmp_path / "calls").read_text()
    (tmp_path / "pr").write_text(json.dumps(PR))
    assert (await review.execute(cc, repo, "create", seed))["existing"] == PR["url"]


async def test_checks(repo, tmp_path, monkeypatch):
    (tmp_path / "pr").write_text(json.dumps(PR))
    assert (await review.summary(repo))["checks"] == "failure"
    data = REF | dict(name="test", check_url=JOB, agent_id="a")
    assert (await review.execute(None, repo, "logs", data))["steps"][0]["name"] == "build"
    sent = []

    async def send(cc, wt, aid, text):
        sent.append((aid, text))

    monkeypatch.setattr(assist, "send", send)
    await review.execute(None, repo, "fix", data)
    assert sent[0][0] == "a" and "test failed" in sent[0][1]
    await review.execute(None, repo, "failed", data)
    with pytest.raises(RpcError):
        await review.execute(None, repo, "merge", dict(data, headRefOid="stale"))
    await review.execute(None, repo, "squash", data)
    await review.execute(None, repo, "inline", dict(data, path="file", line=3, body="please fix"))
    calls = (tmp_path / "calls").read_text()
    assert "run rerun 22 --failed" in calls
    assert "pr merge 7 --squash --match-head-commit abc" in calls
    assert "commit_id=abc" in calls


@pytest.mark.parametrize(
    ("result", "state"),
    [
        ("cancelled", "failure"),
        ("skipped", "success"),
        ("action_required", "pending"),
        ("neutral", "neutral"),
    ],
)
def test_check_outcomes(result, state):
    assert review._row(dict(conclusion=result, status="COMPLETED"))["state"] == state


@pytest.mark.parametrize("exists", [False, True])
async def test_modal(repo, tmp_path, exists):
    if exists:
        (tmp_path / "pr").write_text(json.dumps(PR))

    class Fake(App):
        async def call(self, method, params):
            assert method == "workspace.review"
            if params["action"] == "generate":
                return {"title": "generated", "body": "editable"}
            return await review.execute(None, repo, params["action"], params["data"])

    app = Fake()
    app.client = app
    async with app.run_test(size=(100, 30)) as pilot:
        screen = ReviewScreen("w")
        await app.push_screen(screen)

        async def settle():
            await pilot.pause()
            for _ in patience():
                if not screen.busy:
                    break
                await asyncio.sleep(0.02)
            await pilot.pause()

        await settle()
        if exists:
            assert "Review" in str(screen.w("heading").content)
            await pilot.click("#checks")
            await settle()
            await pilot.click("#logs")
            await settle()
            assert "test failed" in screen.w("output").text
            await pilot.press("escape")
            await pilot.click("#diff")
            await settle()
            assert "+patch" in screen.w("output").text
        else:
            assert screen.w("title").value == "feature", screen.w("status").content
            await pilot.click("#generate")
            await settle()
            assert screen.w("title").value == "generated"


async def test_missing_gh_is_not_new_pr(repo, monkeypatch):
    monkeypatch.setenv("PEPO_GH_BIN", repo.path + "/missing")
    assert await review.summary(repo) == {}
    with pytest.raises(RpcError, match="GitHub CLI"):
        await review.execute(None, repo, "view", {})


async def test_cancel_preserves_user_changes(repo):
    cancelled = asyncio.Event()

    class Fake(App):
        async def call(self, method, params):
            if params["action"] == "generate":
                await cancelled.wait()
                return {"title": "too late", "body": "too late"}
            if params["action"] == "cancel":
                cancelled.set()
                return {}
            return await review.execute(None, repo, params["action"], params["data"])

    app = Fake()
    app.client = app
    async with app.run_test(size=(90, 24)) as pilot:
        screen = ReviewScreen("w")
        await app.push_screen(screen)
        await app.workers.wait_for_complete()
        screen.w("title").value = "mine"
        await pilot.pause()
        await pilot.click("#generate")
        await pilot.pause()
        assert screen.busy == "generate"
        await pilot.press("escape")
        await asyncio.wait_for(cancelled.wait(), 2)
        await pilot.pause()
        assert screen.w("title").value == "mine"
        assert not screen.w("body").disabled


async def test_branch_checks_and_error_classification(repo, tmp_path):
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
case "$1 $2" in
"pr view") echo '{}';;
"repo view") echo 'https://github.com/example/test';;
api*check-runs*) echo '[{"status":"IN_PROGRESS","name":"tests"}]';;
api*statuses*) echo '[{"context":"build","state":"SUCCESS"},{"context":"build","state":"FAILURE"}]';;
esac
""")
    result = await review.execute(None, repo, "checks", {})
    assert result["pr"]["branch_only"]
    assert [r["result"] for r in result["pr"]["rows"]] == ["in_progress", "success"]
    for error, reason in [
        ("HTTP 403 rate limit", "rate_limited"),
        ("HTTP 401", "needs_token"),
        ("connection refused", "network"),
    ]:
        gh.write_text(f"#!/bin/sh\necho '{error}' >&2\nexit 1\n")
        with pytest.raises(RpcError) as exc:
            await review.execute(None, repo, "checks", {})
        assert exc.value.data["reason"] == reason

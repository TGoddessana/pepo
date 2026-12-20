"""Agent Session History for every agent orca reads (round 2): each agent's synthetic session,
written in its real on-disk format (agent_fixtures.py), is found, read, searched and resumable.
Verified against stand-ins: none of these agents needs to be installed."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pepo.contracts import p5_data as c
from pepo.contracts.paths import PepoPaths
from pepo.sessions import index, sources

from . import agent_fixtures as af


def _ctx() -> sources.Ctx:
    return sources.Ctx.of(PepoPaths.from_env())


def _home() -> Path:
    return Path(os.environ["PEPO_AGENT_HOME"])


def _check(found: dict[str, list[sources.Candidate]], want: dict, agent: str) -> None:
    by_id = {}
    for cand in found[agent]:
        try:
            t = sources.parse(agent, cand.path, tools=True)
        except ValueError:
            continue
        by_id[t.session_id] = t
    assert want["session_id"] in by_id, (agent, sorted(by_id))
    t = by_id[want["session_id"]]
    assert t.agent == agent
    assert t.title == want["title"]
    if "cwd" in want:
        assert t.cwd == want["cwd"]
    said = {(m.role, m.text) for m in t.messages}
    assert ("user", want["user"]) in said, said
    assert ("assistant", want["assistant"]) in said, said
    for key in ("total_tokens", "model", "branch", "message_count"):
        if key in want:
            assert getattr(t, key) == want[key], key
    if "later" in want:
        assert ("assistant", want["later"]) in said
    if "never" in want:
        assert all(want["never"] not in m.text for m in t.messages)
    if "absent" in want:
        assert want["absent"] not in by_id
    assert t.created_at and t.updated_at and t.created_at <= t.updated_at


@pytest.mark.parametrize("writer", af.WRITERS, ids=lambda w: w.__name__)
def test_each_agent_format_is_found_and_read(writer):
    want = writer(_home())
    found = sources.discover(_ctx())
    _check(found, want, want["agent"])
    if "also" in want:
        _check(found, {"agent": want["agent"], **want["also"]}, want["agent"])
    # nothing an agent wrote is mistaken for another agent's session
    others = {a: len(v) for a, v in found.items() if v and a != want["agent"]}
    assert others == {} or (want["agent"] == "opencode2" and set(others) <= {"opencode"})


def test_all_26_agents_are_covered_with_orca_labels():
    assert len(sources.AGENTS) == 26
    assert set(c.SESSION_AGENTS) == set(sources.AGENTS)
    assert c.SESSION_AGENT_LABELS == sources.LABELS
    written = {w(_home())["agent"] for w in af.WRITERS}
    # Claude and Codex have their own fixtures (test_sessions.py)
    assert written | {"claude", "codex"} == set(sources.AGENTS)


def test_index_lists_and_searches_every_agent(tmp_path):
    wants = [w(_home()) for w in af.WRITERS]
    db = tmp_path / "sessions.db"
    res = index.scan(db, sources.discover(_ctx()), search=True, history_days=None)
    assert res.errors <= 5  # the children and hidden sessions the fixtures add on purpose
    conn = index.connect(db)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM sessions")}
    for want in wants:
        row = rows[f"{want['agent']}:{want['session_id']}"]
        assert row["title"] == want["title"]
        hits = index.search_rows(conn, index.split_query(f'"{want["assistant"]}"'))
        assert row["num"] in {h["num"] for h in hits}, want["agent"]
    # a second scan with nothing changed reads nothing again
    again = index.scan(db, sources.discover(_ctx()), search=True, history_days=None)
    assert again.changed == 0 and again.removed == 0
    conn.close()


def test_pi_folder_can_hold_omp_transcripts():
    """OMP inherits Pi's folder variable: a transcript OMP wrote there is an OMP session."""
    home = _home()
    sid = "0a900009-0000-4000-8000-0000000000aa"
    af._graph(
        home / ".pi" / "agent" / "sessions" / "w" / f"{sid}.jsonl",
        sid,
        "an omp run in pi's folder",
        "ok",
        [{"type": "title", "v": 1, "title": "From OMP", "source": "user", "updatedAt": af.T0}],
    )
    cand = sources.discover(_ctx(), ["pi"])["pi"][0]
    t = sources.parse("pi", cand.path)
    assert (t.agent, t.title, t.title_kind) == ("omp", "From OMP", "named")


def test_resume_commands_follow_orca():
    argv = sources.resume_argv
    assert argv("codebuddy", "S") == ["codebuddy", "--resume", "S"]
    assert argv("copilot", "S") == ["copilot", "--resume=S"]
    assert argv("rovo", "S") == ["acli", "rovodev", "run", "--restore", "S"]
    assert argv("kiro", "sess_x") == ["kiro-cli", "chat", "--tui", "--resume-id", "sess_x"]
    assert argv("dsh", "S") == ["dsh-tui", "--backend=dsh", "--resume", "S"]
    assert argv("antigravity", "S") == ["agy", "--conversation", "S"]
    assert argv("opencode2", "S") == ["opencode2", "--standalone", "--session", "S"]
    assert argv("cline", "S") == ["cline", "--id", "S"]
    assert argv("kimi", "session_1") == ["kimi", "--session", "session_1"]
    assert argv("muse", "S") == ["muse", "resume", "S"]
    # OMP and Prime Agent resume by transcript path; OMP is told the profile
    path = "/h/.omp/profiles/work/agent/sessions/w/x.jsonl"
    assert argv("omp", "S", None, path) == ["omp", "--profile", "work", "--resume", path]
    assert argv("prime-agent", "S", None, "/p/x.jsonl") == ["prime-agent", "--resume", "/p/x.jsonl"]
    assert argv("hermes", "S", None, "/h/.hermes/profiles/ops/state.db#S") == [
        "hermes", "-p", "ops", "--resume", "S",
    ]  # fmt: skip
    assert argv("hermes", "S", None, "/h/.hermes/state.db#S")[:3] == ["hermes", "-p", "default"]
    assert argv("claude", "S", "/opt/claude") == ["/opt/claude", "--resume", "S"]
    assert sources.resume_env("kiro", "/k/home/sessions/cli/x.json") == {"KIRO_HOME": "/k/home"}
    assert sources.resume_env("dsh", "/d/home/sessions/slug/id/session.jsonl") == {
        "DSH_HOME": "/d/home"
    }


# ---------------------------------------------------------------- delete and subagents (daemon)


async def _daemon(tmp_path):
    from pepo.contracts.testing import FakeDaemon

    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("accounts", "sessions")
    return d


async def test_delete_moves_a_claude_session_and_what_belongs_to_it_to_the_trash(tmp_path):
    from . import fixtures as fx

    d = await _daemon(tmp_path)
    claude = d.paths.agent_home / ".claude"
    path = fx.claude_session(claude, "dddd-1", "/Users/me/acme/web", af.T0, [("delete me", "ok")])
    keep = fx.claude_session(claude, "dddd-2", "/Users/me/acme/web", af.T0, [("keep me", "ok")])
    side = path.parent / "dddd-1" / "subagents" / "agent-a1.jsonl"
    side.parent.mkdir(parents=True)
    side.write_text("{}\n")
    env = claude / "session-env" / "dddd-1"
    env.mkdir(parents=True)
    (env / "x").write_text("1")
    listed = await d.invoke("sessions.list", {"refresh": True})
    row = next(s for s in listed.sessions if s.session_id == "dddd-1")
    assert row.can_delete and row.subagents == 1
    # an agent may not delete; a session an agent is working in is refused
    with pytest.raises(Exception, match="only the owner"):
        await d.invoke("sessions.delete", {"id": "claude:dddd-1"}, caller="terminal:t1")
    res = await d.invoke("sessions.delete", {"id": "claude:dddd-1"})
    assert res.outcome == "deleted" and res.trashed
    assert not path.exists() and not side.exists() and not env.exists() and keep.exists()
    trash = Path(os.environ["PEPO_TRASH"])
    assert {p.name for p in trash.iterdir()} == {"dddd-1.jsonl", "dddd-1", "dddd-1 2"}
    after = await d.invoke("sessions.list", {})
    assert [s.session_id for s in after.sessions] == ["dddd-2"]
    assert d.events_of("sessions.index")[-1]["status"]["sessions"] == 1


async def test_delete_refuses_what_orca_refuses(tmp_path):
    from pepo.sessions import delete

    d = await _daemon(tmp_path)
    home = d.paths.agent_home
    for writer in (af.jcode, af.rovo, af.grok_host, af.grok_legacy, af.antigravity, af.hermes):
        writer(home)
    listed = {
        s.agent + ":" + s.session_id: s
        for s in (await d.invoke("sessions.list", {"refresh": True, "limit": 100})).sessions
    }
    # Jcode is not in orca's deletable list; a database row has no file to remove
    jc = next(s for s in listed.values() if s.agent == "jcode")
    assert not jc.can_delete
    res = await d.invoke("sessions.delete", {"id": jc.id})
    assert (res.outcome, res.reason) == ("rejected", "unsupported-agent")
    hermes = next(s for s in listed.values() if s.agent == "hermes")
    assert (await d.invoke("sessions.delete", {"id": hermes.id})).reason == "unsupported-agent"
    # Rovo: the whole session folder; legacy Grok too; a Grok agent-host transcript only its file
    rovo = next(s for s in listed.values() if s.agent == "rovo")
    assert (await d.invoke("sessions.delete", {"id": rovo.id})).outcome == "deleted"
    assert not Path(rovo.file_path).parent.exists()
    host = next(s for s in listed.values() if s.agent == "grok" and s.file_path.endswith(".jsonl"))
    assert (await d.invoke("sessions.delete", {"id": host.id})).outcome == "deleted"
    assert not Path(host.file_path).exists() and Path(host.file_path).parent.exists()
    legacy = next(s for s in listed.values() if s.agent == "grok" and s.file_path.endswith(".json"))
    assert (await d.invoke("sessions.delete", {"id": legacy.id})).outcome == "deleted"
    assert not Path(legacy.file_path).parent.exists()
    # Antigravity: the conversation folder and its companions beside brain/
    agy = next(s for s in listed.values() if s.title == "Antigravity routes")
    brain = Path(agy.file_path).parents[3]
    companion = brain.parent / "conversations" / f"{agy.session_id}.pb"
    companion.parent.mkdir(parents=True, exist_ok=True)
    companion.write_text("x")
    assert (await d.invoke("sessions.delete", {"id": agy.id})).outcome == "deleted"
    assert not (brain / agy.session_id).exists() and not companion.exists()
    # the checks themselves
    ctx = sources.Ctx.of(d.paths)
    outside = tmp_path / "elsewhere.jsonl"
    outside.write_text("{}\n")
    assert delete.plan(ctx, "claude", str(outside)).reason == "path-outside-known-roots"
    stray = home / ".claude" / "projects" / "p" / "sub" / "deep" / "x.jsonl"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}\n")
    assert delete.plan(ctx, "claude", str(stray)).reason == "undiscoverable-path"
    assert delete.plan(ctx, "opencode2", "/x/opencode.db#ses_1").reason == "unsupported-agent"
    assert delete.plan(ctx, "claude", "").reason == "invalid-path"
    link_target = tmp_path / "real-target"
    link_target.mkdir()
    removal = delete.Removal(str(tmp_path / "a-link"), "directory", (str(home),))
    os.symlink(link_target, removal.path)
    assert delete.inspect(removal) == "unexpected-target-kind"  # a link is not a folder


async def test_delete_asks_codex_and_opencode_to_delete_their_own(tmp_path, monkeypatch):
    """Codex and OpenCode 2 sessions are deleted by the agent's own CLI, pointed at the store
    the session is in; verified against a stand-in executable that records what it was given."""
    from pepo.settings import update_settings

    from . import fixtures as fx

    d = await _daemon(tmp_path)
    log = tmp_path / "calls.txt"
    stand_in = tmp_path / "fake-cli"
    stand_in.write_text(
        "#!/bin/sh\n"
        f'echo "$0 $* CODEX_HOME=$CODEX_HOME OPENCODE_DB=$OPENCODE_DB" >> "{log}"\n'
        'case "$*" in *gone*) echo "Session not found"; exit 1;; *boom*) echo "disk is full"; exit 2;; esac\n'
    )
    stand_in.chmod(0o755)
    update_settings(
        d.paths, {"agent_cmd_overrides": {"codex": str(stand_in), "opencode2": str(stand_in)}}
    )
    sid = "0199cccc-0000-7000-8000-00000000000c"
    fx.codex_session(d.paths.agent_home / ".codex", sid, "/Users/me/acme/web", af.T0, [("q", "a")])
    af.opencode2(d.paths.agent_home)
    await d.invoke("sessions.list", {"refresh": True})
    res = await d.invoke("sessions.delete", {"id": f"codex:{sid}"})
    assert res.outcome == "deleted" and not res.trashed
    call = log.read_text().splitlines()[-1]
    assert f"--no-daemon delete --force {sid}" in call
    assert f"CODEX_HOME={d.paths.agent_home / '.codex'}" in call
    res = await d.invoke("sessions.delete", {"id": "opencode2:ses_v2c0de0001"})
    assert res.outcome == "deleted"
    call = log.read_text().splitlines()[-1]
    assert (
        "session delete ses_v2c0de0001" in call and "opencode.db" in call.split("OPENCODE_DB=")[1]
    )
    assert (await d.invoke("sessions.list", {})).total == 0
    # an id that could be read as a flag never reaches the command line
    from pepo.sessions import delete

    out = await delete.delete_with_cli(
        sources.Ctx.of(d.paths), "codex", "/x/rollout-1.jsonl", "--force", str(stand_in)
    )
    assert out.reason == "invalid-path"


async def test_claude_subagent_transcripts_are_listed_under_their_parent(tmp_path):
    import json
    import time

    from . import fixtures as fx

    d = await _daemon(tmp_path)
    claude = d.paths.agent_home / ".claude"
    cwd = "/Users/me/acme/web"
    parent = fx.claude_session(claude, "pppp-1", cwd, af.T0, [("plan the release", "Delegating.")])
    with parent.open("a") as f:
        f.write(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": fx.iso(af.T0 + 9000),
                    "message": {
                        "role": "user",
                        "content": "<task-notification><task-id>a1</task-id><status>completed</status><summary>done <status>failed</status></summary></task-notification>",
                    },
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": fx.iso(af.T0 + 9500),
                    "toolUseResult": {"agentId": "b2", "status": "killed"},
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "content": "x"}],
                    },
                }
            )
            + "\n"
        )
    sub = parent.parent / "pppp-1" / "subagents"
    sub.mkdir(parents=True)
    for agent_id, text in (
        ("a1", "audit the changelog"),
        ("b2", "run the smoke test"),
        ("c3", "still going"),
    ):
        (sub / f"agent-{agent_id}.jsonl").write_text(
            "".join(
                json.dumps(r) + "\n"
                for r in [
                    fx.claude_user(agent_id, cwd, af.T0 + 1000, text),
                    fx.claude_assistant(agent_id, cwd, af.T0 + 2000, f"reply to {text}"),
                ]
            )
        )
    (sub / "agent-a1.meta.json").write_text(
        json.dumps({"description": "Audit changelog", "agentType": "Explore"})
    )
    (sub / "notes.jsonl").write_text("{}\n")  # not a subagent transcript
    old = time.time() - 3600
    os.utime(sub / "agent-a1.jsonl", (old, old))
    os.utime(sub / "agent-b2.jsonl", (old, old))
    listed = await d.invoke("sessions.list", {"refresh": True})
    assert [(s.session_id, s.subagents) for s in listed.sessions] == [
        ("pppp-1", 3)
    ]  # no rows of their own
    res = await d.invoke("sessions.subagents", {"id": "claude:pppp-1"})
    by = {s.agent_id: s for s in res.subagents}
    assert (by["a1"].title, by["a1"].agent_type, by["a1"].status) == (
        "Audit changelog",
        "Explore",
        "completed",
    )
    assert (by["b2"].title, by["b2"].status) == ("run the smoke test", "stopped")
    assert by["c3"].status == "running"  # changed in the last five minutes, nothing reported
    shown = await d.invoke("sessions.show", {"id": "claude:pppp-1", "subagent": "b2"})
    assert [m.text for m in shown.messages] == ["run the smoke test", "reply to run the smoke test"]
    with pytest.raises(Exception, match="subagent not found"):
        await d.invoke("sessions.show", {"id": "claude:pppp-1", "subagent": "../../x"})


async def test_cursor_acp_chats_pepo_owns_are_listed_and_only_those(tmp_path):
    """`cursor-agent acp` keeps a chat in acp-sessions/<id>/ (store.db and meta.json). orca
    lists only the ones its own chats own, as a row that the owning chat opens; pepo does the
    same for its chats (session-scanner-cursor-acp-sessions.ts)."""
    import json

    d = await _daemon(tmp_path)
    acp = d.paths.agent_home / ".cursor" / "acp-sessions"
    for sid, meta in (
        ("acp-owned-1", {"cwd": "/Users/me/acme/web", "title": "Rename the login form"}),
        ("acp-stranger", {"cwd": "/Users/me/acme/web", "title": "Not pepo's chat"}),
        ("acp-no-folder", {"title": "No cwd"}),
    ):
        (acp / sid).mkdir(parents=True)
        (acp / sid / "store.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)
        (acp / sid / "meta.json").write_text(json.dumps(meta))
    with d.store.tx() as conn:
        for n, sid in enumerate(("acp-owned-1", "acp-no-folder", "../escape"), 1):
            conn.execute(
                "INSERT INTO chat_sessions(id, agent, cwd, title, permission_mode, status, owner,"
                " provider_session_id, created_at, updated_at, env)"
                " VALUES (?, 'cursor', '/Users/me/acme/web', '', 'default', 'idle', 'user',"
                " ?, 1, 1, '{}')",
                (f"cs_{n}", sid),
            )
    listed = await d.invoke("sessions.list", {"refresh": True})
    rows = [s for s in listed.sessions if s.agent == "cursor"]
    assert [(s.session_id, s.title, s.cwd) for s in rows] == [
        ("acp-owned-1", "Rename the login form", "/Users/me/acme/web")
    ]
    # `cursor-agent --resume` reads the terminal store and cannot open it: the chat does
    assert rows[0].can_resume is False
    with pytest.raises(Exception, match="chat that owns it"):
        await d.invoke("sessions.resume", {"id": rows[0].id})
    # a renamed chat is read again: meta.json is the row's only source
    (acp / "acp-owned-1" / "meta.json").write_text(
        json.dumps({"cwd": "/Users/me/acme/web", "title": "Rename the sign-in form"})
    )
    again = await d.invoke("sessions.list", {"refresh": True})
    assert [s.title for s in again.sessions if s.agent == "cursor"] == ["Rename the sign-in form"]


def test_one_file_a_parser_cannot_read_never_stops_the_whole_scan(tmp_path, monkeypatch):
    """Values of a kind a parser did not foresee (a list where a name belongs) are that one
    session's problem: every other agent's sessions are still listed."""
    home = tmp_path / "home"
    for write in (af.rovo, af.kimi, af.jcode):
        write(home)
    context = next((home / ".rovodev" / "sessions").rglob("session_context.json"))
    data = json.loads(context.read_text())
    for entry in data.get("message_history") or []:
        entry.pop("role", None)
        entry["kind"] = ["request"]  # not a string
    context.write_text(json.dumps(data))
    ctx = sources.Ctx(home=home, env={})
    found = sources.discover(ctx)
    for candidate in found["rovo"]:
        sources.parse("rovo", candidate.path)  # the Rovo Dev parser itself no longer trips
    # and a parser that does fail on one file loses that file only
    real = sources.PARSE["kimi"]

    def broken(path: str, *, tools: bool = False):
        raise TypeError("unhashable type: 'list'")

    monkeypatch.setitem(sources.PARSE, "kimi", broken)
    res = index.scan(tmp_path / "sessions.db", found, search=True, history_days=None)
    assert res.errors == len(found["kimi"]) >= 1
    conn = index.connect(tmp_path / "sessions.db")
    try:
        agents = {r["agent"] for r in conn.execute("SELECT agent FROM sessions")}
    finally:
        conn.close()
    assert agents == {"rovo", "jcode"}
    monkeypatch.setitem(sources.PARSE, "kimi", real)
    index.scan(tmp_path / "sessions.db", found, search=True, history_days=None)
    conn = index.connect(tmp_path / "sessions.db")
    try:
        assert {r["agent"] for r in conn.execute("SELECT agent FROM sessions")} >= {"kimi"}
    finally:
        conn.close()

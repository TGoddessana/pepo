"""v2.9 lane 2: a project automation that names no agent takes Settings > Agents "Default agent"."""

from __future__ import annotations

from pepo.settings import update_settings

from .conftest import d  # noqa: F401


async def test_a_project_automation_takes_the_default_agent(d, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.delenv("PEPO_DEFAULT_AGENT", raising=False)
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO projects (id, name, path, created_at) VALUES ('prj_1','acme/web',?,1)",
            (str(tmp_path),),
        )

    async def agent_of(**kw) -> str:
        a = await d.invoke(
            "automations.create",
            {
                "name": "n",
                "prompt": "p",
                "project": "acme/web",
                "trigger": "daily",
                "timezone": "UTC",
                **kw,
            },
        )
        return a.project.agent

    update_settings(d.paths, {"default_agent": "codex"})
    assert await agent_of() == "codex"
    assert await agent_of(agent="fake") == "fake"  # named: as named
    update_settings(d.paths, {"default_agent": "blank"})
    monkeypatch.setattr("shutil.which", lambda cmd, **kw: "/bin/x" if cmd == "codex" else None)
    assert await agent_of() == "codex"  # an automation needs an agent: Blank Terminal means Auto

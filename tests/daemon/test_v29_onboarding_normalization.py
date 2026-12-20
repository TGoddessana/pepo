"""v2.9 lane 3 (docs/08 section 7): at start the daemon marks onboarding completed for someone who
already has a project or a bot and no "onboarding" in settings.json (orca
onboarding-normalization.ts:222-233). A fresh PEPO_HOME has neither, so the first start shows it."""

from __future__ import annotations

import json

from pepo.contracts.testing import FakeDaemon
from pepo.daemon.testing import running_daemon, temp_paths
from pepo.settings import normalize_onboarding, read_settings, update_settings
from pepo.store import Store

PROJECT = "INSERT INTO projects(id, name, path, created_at) VALUES('p1', 'web', '/src/web', 1)"
BOT = (
    "INSERT INTO bots(id, name, folder, created_at, updated_at) "
    "VALUES('b1', 'scout', '/bots/scout', 1, 1)"
)


def test_a_fresh_home_is_left_alone(tmp_path):
    d = FakeDaemon.open(tmp_path)
    assert normalize_onboarding(d.paths, d.store.conn) is False
    assert read_settings(d.paths).onboarding is None


def test_a_project_means_an_old_user(tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.store.conn.execute(PROJECT)
    assert normalize_onboarding(d.paths, d.store.conn) is True
    ob = read_settings(d.paths).onboarding
    assert ob.outcome == "completed" and ob.closed_at is not None
    assert ob.last_completed_step == -1  # no page seen: the checklist row stays
    assert normalize_onboarding(d.paths, d.store.conn) is False  # once


def test_a_bot_means_an_old_user_too(tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.store.conn.execute(BOT)
    assert normalize_onboarding(d.paths, d.store.conn) is True


def test_an_existing_onboarding_key_is_never_overwritten(tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.store.conn.execute(PROJECT)
    update_settings(d.paths, {"onboarding": {"closed_at": None, "last_completed_step": 2}})
    assert normalize_onboarding(d.paths, d.store.conn) is False
    assert read_settings(d.paths).onboarding.last_completed_step == 2
    assert json.loads(d.paths.settings.read_text())["onboarding"]["closed_at"] is None


async def test_the_daemon_does_it_at_start(tmp_path):
    paths = temp_paths(tmp_path)
    paths.ensure()
    store = Store.open(paths.db)
    store.conn.execute(PROJECT)
    store.conn.commit()
    store.conn.close()
    async with running_daemon(tmp_path, modules=["store", "notify", "attention"]):
        assert read_settings(paths).onboarding.outcome == "completed"


async def test_a_daemon_on_a_fresh_home_leaves_onboarding_to_show(tmp_path):
    async with running_daemon(tmp_path, modules=["store", "notify", "attention"]) as (d, _):
        assert read_settings(d.paths).onboarding is None
        assert not d.paths.settings.exists()

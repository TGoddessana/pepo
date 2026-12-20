"""Fix A2: settings.update keeps a nested None (notifications.sound = no sound)."""

from __future__ import annotations

import json

import pepo.orchestration.rpc  # noqa: F401  (registers the handlers)
from pepo.contracts import rpc
from pepo.contracts.testing import FakeDaemon
from pepo.settings import read_settings


async def test_sound_none_is_saved_through_the_rpc(tmp_path):
    d = FakeDaemon.open(tmp_path)
    res = await d.invoke(
        "settings.update",
        {"notifications": rpc.NotificationSettings(sound=None).model_dump()},
        client="tui",
    )
    assert res.notifications.sound is None
    assert json.loads(d.paths.settings.read_text())["notifications"]["sound"] is None
    assert read_settings(d.paths).notifications.sound is None
    # a key that was not given stays out of the file
    assert "default_agent" not in json.loads(d.paths.settings.read_text())

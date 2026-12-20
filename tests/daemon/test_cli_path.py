"""Agents started by the daemon find `pepo`, whatever way the user runs it."""

from __future__ import annotations

import os
import shutil
import subprocess

from pepo.daemon import cli_path


def test_pepo_is_found_and_runs_this_installation(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    folder = cli_path.install(tmp_path)
    cli_path.install(tmp_path)  # a restart does not pile it up
    assert os.environ["PATH"] == f"{folder}:/usr/bin:/bin"
    found = shutil.which("pepo")
    assert found == str(folder / "pepo")
    # a bot's own folder cannot replace pepo's modules
    cwd = tmp_path / "home"
    cwd.mkdir()
    (cwd / "json.py").write_text("raise SystemExit('wrong json')")
    res = subprocess.run([found, "--help"], cwd=cwd, capture_output=True, text=True)
    assert res.returncode == 0 and "Terminal-first agent orchestrator" in res.stdout

"""scripts/: the installer's decisions (run with fake `uname`, `uv` and `curl`, so nothing is
downloaded or installed), the wheel check, the formula and changelog helpers, and the workflow
files. The real installs are exercised by scripts/smoke.sh in CI (docs/INSTALL.md)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install.sh"
SH = shutil.which("sh") or "/bin/sh"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tool(folder: Path, name: str, body: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def fake_bin(
    tmp_path: Path, *, uname: tuple[str, str] = ("Darwin", "arm64"), latest: str = ""
) -> Path:
    """A PATH folder with a recording `uv`, a `uname` that answers what the test says and a
    `curl` that knows one thing: where /releases/latest redirects to ("" means no release)."""
    b = tmp_path / "bin"
    tool(b, "uname", f'if [ "$1" = "-s" ]; then echo {uname[0]}; else echo {uname[1]}; fi\n')
    # what `uv tool install` "installs": a pepo that knows its version and whether a daemon runs
    tool(
        b,
        "fake-pepo",
        'if [ "$1" = "daemon" ]; then exit "${FAKE_DAEMON_RC:-3}"; fi\n'
        'echo "pepo 9.9.9 (contracts 0.0.0)"\n',
    )
    tool(
        b,
        "uv",
        'echo "uv $*" >> "$HOME/uv.log"\n'
        'if [ "$1 $2" = "tool dir" ]; then echo "$HOME/.local/bin"; fi\n'
        'if [ "$1 $2" = "tool install" ]; then mkdir -p "$HOME/.local/bin"; '
        f'cp "{b}/fake-pepo" "$HOME/.local/bin/pepo"; fi\n'
        'if [ "$1 $2" = "tool uninstall" ]; then rm -f "$HOME/.local/bin/pepo"; fi\n',
    )
    if latest:
        tool(b, "curl", f"printf '%s' 'https://github.com/o/r/releases/tag/{latest}'\n")
    else:
        tool(b, "curl", "exit 22\n")
    return b


def run_install(
    tmp_path: Path, *args: str, bin_dir: Path, extra_path: str = "/usr/bin:/bin", **env: str
):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    full = {"HOME": str(home), "PATH": f"{bin_dir}:{extra_path}", **env}
    r = subprocess.run([SH, str(INSTALL), *args], capture_output=True, text=True, env=full)
    log = home / "uv.log"
    return r, (log.read_text().splitlines() if log.exists() else [])


def test_scripts_are_posix_sh_and_executable():
    for name in ("install.sh", "smoke.sh"):
        path = ROOT / "scripts" / name
        assert os.access(path, os.X_OK), name
        assert path.read_text().startswith("#!/bin/sh\n")
        assert subprocess.run([SH, "-n", str(path)]).returncode == 0
    text = INSTALL.read_text()
    assert "sudo " not in "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith(("#", "info", "say"))
    ), "the installer must never run sudo (it may only print it as advice)"
    # read whole before anything runs: the last line is the only top-level call
    assert text.rstrip().splitlines()[-1] == 'main "$@"'


@pytest.mark.parametrize(
    ("uname", "words"),
    [
        (("MINGW64_NT-10.0", "x86_64"), "Windows is not supported"),
        (("FreeBSD", "amd64"), "unsupported operating system 'FreeBSD'"),
        (("Linux", "riscv64"), "unsupported CPU 'riscv64' on Linux"),
        (("Linux", "i686"), "unsupported CPU 'i686'"),
        (("Darwin", "ppc"), "unsupported CPU 'ppc' on macOS"),
    ],
)
def test_installer_refuses_unsupported_platforms_before_doing_anything(tmp_path, uname, words):
    r, uv_calls = run_install(tmp_path, bin_dir=fake_bin(tmp_path, uname=uname))
    assert r.returncode == 1 and words in r.stderr
    assert uv_calls == []


@pytest.mark.parametrize(
    ("uname", "label"),
    [
        (("Darwin", "arm64"), "macOS arm64"),
        (("Linux", "x86_64"), "Linux x86_64"),
        (("Linux", "aarch64"), "Linux arm64"),
        (("Linux", "amd64"), "Linux x86_64"),
    ],
)
def test_installer_supported_platforms(tmp_path, uname, label):
    b = fake_bin(tmp_path, uname=uname, latest="v1.2.3")
    r, uv_calls = run_install(tmp_path, bin_dir=b)
    assert r.returncode == 0, r.stderr
    assert f"pepo installer: {label}" in r.stdout
    assert uv_calls[0] == (
        "uv tool install --force --python 3.13 "
        "https://github.com/TGoddessana/pepo/releases/download/v1.2.3/pepo-1.2.3-py3-none-any.whl"
    )
    assert "Installed: pepo 9.9.9" in r.stdout and "pepo doctor" in r.stdout


def test_installer_sources_and_options(tmp_path):
    b = fake_bin(tmp_path, latest="v1.2.3")
    r, calls = run_install(tmp_path, "--version", "v0.4.0", "--python", "3.12", bin_dir=b)
    assert calls[0].endswith(
        "--python 3.12 https://github.com/TGoddessana/pepo/releases/download/v0.4.0/pepo-0.4.0-py3-none-any.whl"
    )
    (tmp_path / "home" / "uv.log").unlink()
    r, calls = run_install(tmp_path, "--source=pypi", "--version=0.4.0", bin_dir=b)
    assert calls[0] == "uv tool install --force --python 3.13 pepo==0.4.0"
    (tmp_path / "home" / "uv.log").unlink()
    r, calls = run_install(tmp_path, bin_dir=b, PEPO_INSTALL_SOURCE="pypi")
    assert calls[0] == "uv tool install --force --python 3.13 pepo"
    (tmp_path / "home" / "uv.log").unlink()
    r, calls = run_install(tmp_path, "--from", "/tmp/some.whl", bin_dir=b)
    assert calls[0] == "uv tool install --force --python 3.13 /tmp/some.whl"
    r, _ = run_install(tmp_path, "--source", "nowhere", bin_dir=b)
    assert r.returncode == 1 and "unknown --source 'nowhere'" in r.stderr
    r, _ = run_install(tmp_path, "--frobnicate", bin_dir=b)
    assert r.returncode == 1 and "unknown option '--frobnicate'" in r.stderr
    r, _ = run_install(tmp_path, "--version", bin_dir=b)
    assert r.returncode == 1 and "--version needs a value" in r.stderr
    r, _ = run_install(tmp_path, "--help", bin_dir=b)
    assert r.returncode == 0 and "--uninstall" in r.stdout and "never uses sudo" in r.stdout


def test_installer_without_a_release_builds_from_main_and_needs_git_for_it(tmp_path):
    b = fake_bin(tmp_path)  # curl fails: there is no release to find
    tool(b, "git", "exit 0\n")
    r, calls = run_install(tmp_path, bin_dir=b)
    assert r.returncode == 0, r.stderr
    assert (
        calls[0]
        == "uv tool install --force --python 3.13 git+https://github.com/TGoddessana/pepo@main"
    )
    assert "no release found" in r.stdout
    # the same machine without git: say so, install nothing
    (b / "git").unlink()
    (tmp_path / "home" / "uv.log").unlink()
    shutil.rmtree(tmp_path / "home" / ".local")
    basics = tmp_path / "basics"
    basics.mkdir()
    for name in ("sh", "sed", "tail", "cat", "id", "grep", "env", "rm", "mkdir", "chmod", "printf"):
        found = shutil.which(name)
        if found:
            (basics / name).symlink_to(found)
    r, calls = run_install(tmp_path, bin_dir=b, extra_path=str(basics))
    assert r.returncode == 1 and "git is missing to install from source" in r.stderr
    assert calls == []


def test_installer_path_handling_and_uninstall(tmp_path):
    b = fake_bin(tmp_path, latest="v1.2.3")
    # not on PATH: uv writes the shell profile, the person is told how to use it now
    r, calls = run_install(tmp_path, bin_dir=b)
    assert "was added to your shell profile" in r.stdout and "uv tool update-shell" in calls
    # asked not to touch profiles
    (tmp_path / "home" / "uv.log").unlink()
    r, calls = run_install(tmp_path, "--no-modify-path", bin_dir=b)
    assert "is not on your PATH. Add this line" in r.stdout and "uv tool update-shell" not in calls
    # already on PATH: nothing about PATH at all
    local = tmp_path / "home" / ".local" / "bin"
    r, _ = run_install(tmp_path, bin_dir=b, extra_path=f"{local}:/usr/bin:/bin")
    assert "PATH" not in r.stdout.split("Next:")[0].split("platform")[1]
    # uninstall: the command goes, the data folders are named and kept
    data = tmp_path / "home" / ".pepo"
    data.mkdir()
    r, calls = run_install(tmp_path, "--uninstall", bin_dir=b)
    assert r.returncode == 0 and "uv tool uninstall pepo" in calls
    assert "Your data was left alone" in r.stdout and str(data) in r.stdout
    assert data.is_dir() and not (local / "pepo").exists()


def test_installer_tells_to_restart_a_daemon_that_was_already_running(tmp_path):
    b = fake_bin(tmp_path, latest="v1.2.3")
    r, _ = run_install(tmp_path, bin_dir=b)
    assert "still running" not in r.stdout
    r, _ = run_install(tmp_path, bin_dir=b, FAKE_DAEMON_RC="0")
    assert "A pepo daemon from before this install is still running" in r.stdout
    assert "pepo daemon stop && pepo daemon start" in r.stdout


def test_wheel_check_names_what_is_missing_extra_or_junk():
    cw = load("check_wheel")
    info = "pepo-0.1.0.dist-info"
    meta = [
        f"{info}/{n}"
        for n in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE")
    ]
    expected = {"pepo/__init__.py", "pepo/tui/theme.tcss", "pepo/contracts/sql/001_init.sql"}
    assert cw.compare_wheel([*expected, *meta], expected, info) == []
    problems = cw.compare_wheel(
        [
            "pepo/__init__.py",
            "pepo/tui/theme.tcss",
            "pepo/extra.py",
            "pepo/__pycache__/x.pyc",
            *meta[:-1],
        ],
        expected,
        info,
    )
    assert "missing from the wheel: pepo/contracts/sql/001_init.sql" in problems
    assert "in the wheel but not in src/: pepo/extra.py" in problems
    assert "junk in the wheel: pepo/__pycache__/x.pyc" in problems
    assert f"missing from the wheel: {info}/licenses/LICENSE" in problems


def test_wheel_check_expects_the_data_files_of_the_source_tree():
    files = load("check_wheel").source_files()
    for needed in (
        "pepo/py.typed",
        "pepo/tui/theme.tcss",
        "pepo/tui/i18n/en.json",
        "pepo/tui/i18n/en.d/pkg.json",
        "pepo/contracts/sql/001_init.sql",
        "pepo/skills/data/pepo-cli/SKILL.md",
        "pepo/bots/templates/catalog.json",
        "pepo/cli/main.py",
    ):
        assert needed in files, needed
    assert not [f for f in files if "__pycache__" in f or f.endswith(".pyc")]


def test_formula_gets_the_release_url_and_checksum(tmp_path):
    uf = load("update_formula")
    formula = (ROOT / "packaging" / "homebrew" / "pepo.rb").read_text()
    assert (
        'depends_on "python@3.13"' in formula
        and '"uv", "sync", "--frozen", "--no-dev", "--no-editable"' in formula
    )
    out = uf.render(formula, "1.2.3", "ab" * 32)
    assert (
        '  url "https://github.com/TGoddessana/pepo/releases/download/v1.2.3/pepo-1.2.3.tar.gz"'
        in out
    )
    assert f'  sha256 "{"ab" * 32}"' in out
    assert out.count("sha256 ") == 1 and "0" * 64 not in out
    archive = tmp_path / "pepo-1.2.3.tar.gz"
    archive.write_bytes(b"not really an archive")
    assert uf.version_of(archive) == "1.2.3"
    assert uf.main([str(archive), "-o", str(tmp_path / "pepo.rb")]) == 0
    import hashlib

    assert (
        hashlib.sha256(b"not really an archive").hexdigest() in (tmp_path / "pepo.rb").read_text()
    )
    with pytest.raises(ValueError):
        uf.version_of(tmp_path / "other-1.2.3.zip")
    with pytest.raises(ValueError):
        uf.render("class Pepo < Formula\nend\n", "1.2.3", "ab" * 32)


def test_changelog_has_notes_for_the_version_being_built():
    cs = load("changelog_section")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    notes = cs.section((ROOT / "CHANGELOG.md").read_text(), version)
    assert notes and "### Added" in notes and "## [" not in notes
    text = (
        "# C\n\n## [Unreleased]\n\n## [2.0.0]\n\nnew\n\n## [1.0.0]\n\nold\n\n[2.0.0]: https://x/y\n"
    )
    assert cs.section(text, "2.0.0") == "new"
    assert cs.section(text, "1.0.0") == "old"
    assert cs.section(text, "3.0.0") is None
    assert cs.section(text, "Unreleased") is None  # empty: nothing to release


def test_project_metadata_is_complete_and_consistent():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["license"] == "MIT" and "LICENSE" in project["license-files"]
    assert (ROOT / "LICENSE").read_text().startswith("MIT License")
    assert (ROOT / project["readme"]).is_file()
    assert project["requires-python"] == ">=3.12"
    versions = [c.rsplit(" ", 1)[1] for c in project["classifiers"] if "Python :: 3." in c]
    assert versions == ["3.12", "3.13", "3.14"]
    for key in ("Homepage", "Repository", "Issues", "Changelog"):
        assert project["urls"][key].startswith("https://github.com/TGoddessana/pepo")
    assert project["scripts"]["pepo"] == "pepo.cli.main:main"
    # every dependency is pinned exactly
    assert all("==" in d for d in project["dependencies"])


def test_workflows_parse_and_use_what_exists():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    release = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())
    assert {"lint", "test", "tmux-keys", "package", "install"} <= set(ci["jobs"])
    matrix = ci["jobs"]["test"]["strategy"]["matrix"]["include"]
    assert {m["python"] for m in matrix} == {"3.12", "3.13", "3.14"}
    systems = {m["os"] for m in matrix}
    assert {"ubuntu-24.04", "ubuntu-24.04-arm", "macos-26", "macos-15-intel"} <= systems
    assert set(ci["jobs"]["install"]["strategy"]["matrix"]["os"]) == systems
    # the PyPI job stays off until someone turns it on, and uses OIDC, not a stored token
    pypi = release["jobs"]["pypi"]
    assert pypi["if"] == "vars.PYPI_PUBLISH == 'true'"
    assert pypi["permissions"] == {"id-token": "write"}
    assert "secrets." not in (ROOT / ".github" / "workflows" / "release.yml").read_text()
    for wf in (ci, release):
        for job in wf["jobs"].values():
            for step in job["steps"]:
                for word in str(step.get("run", "")).split():
                    if word.startswith("scripts/") and "*" not in word:
                        assert (ROOT / word).is_file(), word


def test_workflows_pin_actions_and_keep_expressions_out_of_scripts():
    """What builds the release runs only code named by commit, and no `${{ }}` value is pasted
    into a shell script (it goes through env). Checkouts do not leave the token behind."""
    import re

    for name in ("ci.yml", "release.yml"):
        wf = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
        for job in wf["jobs"].values():
            for step in job["steps"]:
                uses = step.get("uses")
                if uses:
                    assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", uses), uses
                    if uses.startswith("actions/checkout@"):
                        assert step["with"]["persist-credentials"] is False
                assert "${{" not in str(step.get("run", "")), step.get("name")
    assert (ROOT / ".github" / "dependabot.yml").is_file()  # keeps the pins current


def test_the_tap_workflow_pulls_the_formula_without_a_stored_token():
    text = (ROOT / "packaging" / "homebrew" / "tap" / "update.yml").read_text()
    wf = yaml.safe_load(text)
    assert "secrets." not in text and wf["permissions"] == {"contents": "write"}
    steps = wf["jobs"]["update"]["steps"]
    assert all("${{" not in str(s.get("run", "")) for s in steps)
    names = [s.get("name", "") for s in steps]  # tested before it is committed
    assert names.index("Install and test it before anyone gets it") < names.index("Commit")
    formula = (ROOT / "packaging" / "homebrew" / "pepo.rb").read_text()
    assert "releases/latest/download/pepo.rb" in text and '/pepo-0.1.0.tar.gz"' in formula


def test_pypi_readme_points_pictures_and_links_at_the_tag():
    pr = load("pypi_readme")
    text = (
        '<img src="assets/banner.png" alt="x"> <a href="README.ko.md">ko</a>\n'
        '<a href="https://example.test/a"><img src="https://img.example.test/b.svg"></a>\n'
        "See [docs/INSTALL.md](docs/INSTALL.md), [bench/](bench/), [top](#install) and"
        " [orca](https://github.com/stablyai/orca). ![shot](assets/screens/main.png)\n"
    )
    out = pr.rewrite(text, "v1.2.3")
    raw = "https://raw.githubusercontent.com/TGoddessana/pepo/v1.2.3/"
    blob = "https://github.com/TGoddessana/pepo/blob/v1.2.3/"
    assert f'src="{raw}assets/banner.png"' in out and f'href="{blob}README.ko.md"' in out
    assert f"]({blob}docs/INSTALL.md)" in out and f"![shot]({raw}assets/screens/main.png)" in out
    assert "](https://github.com/TGoddessana/pepo/tree/v1.2.3/bench)" in out
    assert "](#install)" in out and "](https://github.com/stablyai/orca)" in out
    assert 'href="https://example.test/a"' in out and 'src="https://img.example.test/b.svg"' in out
    assert pr.relative_links(out) == [] and pr.rewrite(out, "v9") == out
    # the real README: everything it points at exists, and nothing relative is left after
    readme = (ROOT / "README.md").read_text()
    for target in pr.relative_links(readme):
        assert (ROOT / target.split("#", 1)[0]).exists(), target
    assert pr.relative_links(pr.rewrite(readme, "v0.1.0")) == []


def test_no_tracked_file_holds_this_machines_home_path():
    """Captures and fixtures must be synthetic (CONTRIBUTING.md): the home folder of whoever runs
    the tests must not appear in any tracked file."""
    home = str(Path.home())
    if home in ("/", "/root") or len(home) < 8:
        pytest.skip("no telling home folder here")
    try:
        names = (
            subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
            .stdout.decode()
            .split("\0")
        )
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    found = []
    for name in names:
        path = ROOT / name
        if not name or not path.is_file() or path.stat().st_size > 2_000_000:
            continue
        if home.encode() in path.read_bytes():
            found.append(name)
    assert found == []

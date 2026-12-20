"""`pepo` in other terminals (docs/08 section 4, General): where `pepo` resolves from a shell, and
a symlink that makes it resolve. orca registers its `orca` command in /usr/local/bin and falls back
to a folder the user owns (tmp/orca/src/renderer/src/components/settings/cli/install/CliSection.tsx
:150-310, main/cli/ install code); pepo links /usr/local/bin/pepo, else ~/.local/bin/pepo, to
PEPO_HOME/bin/pepo (daemon/cli_path.py: the script that runs this very installation).

Nothing here touches a folder unless a person asked for Register / Remove. Tests pass `dirs`.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from pepo.contracts.paths import PepoPaths
from pepo.daemon import cli_path

NAME = "pepo"


def default_dirs() -> list[Path]:
    return [Path("/usr/local/bin"), Path.home() / ".local" / "bin"]


@dataclass
class LinkStatus:
    state: str  # "installed" | "missing" | "stale" | "conflict"
    link: Path | None = None  # the entry we found (or would make)
    target: str | None = None  # where that link points
    resolves: str | None = None  # what `pepo` resolves to on PATH right now
    on_path: bool = True  # the folder of the link is on PATH


def launcher_path(paths: PepoPaths) -> Path:
    return paths.home / "bin" / NAME


def _on_path(folder: Path) -> bool:
    return str(folder) in os.environ.get("PATH", "").split(os.pathsep)


def resolve(paths: PepoPaths) -> str | None:
    """`pepo` as another terminal would find it: PATH without pepo's own bin folder (which only
    pepo's terminals have in front)."""
    own = str(launcher_path(paths).parent)
    search = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p != own)
    return shutil.which(NAME, path=search)


def status(paths: PepoPaths, dirs: list[Path] | None = None) -> LinkStatus:
    launcher = launcher_path(paths)
    found: LinkStatus | None = None
    for folder in dirs if dirs is not None else default_dirs():
        link = folder / NAME
        if link.is_symlink():
            target = os.readlink(link)
            ours = _same(link, launcher)
            st = LinkStatus(
                "installed" if ours else "stale", link, target, on_path=_on_path(folder)
            )
        elif link.exists():
            st = LinkStatus("conflict", link, None, on_path=_on_path(folder))
        else:
            continue
        if st.state == "installed":
            found = st
            break
        found = found or st
    out = found or LinkStatus("missing")
    out.resolves = resolve(paths)
    return out


def _same(link: Path, launcher: Path) -> bool:
    try:
        return link.resolve() == launcher.resolve()
    except OSError:
        return False


def register(paths: PepoPaths, dirs: list[Path] | None = None) -> Path:
    """Link `pepo` in the first folder that takes it. Replaces a symlink of ours or an older
    install's, never a real file. Raises OSError / FileExistsError with words for the person."""
    script = cli_path.write_script(paths.home)
    problems: list[str] = []
    for folder in dirs if dirs is not None else default_dirs():
        link = folder / NAME
        if link.exists() and not link.is_symlink():
            raise FileExistsError(f"{link} is a file pepo did not make; remove it and try again")
        if link.is_symlink() and not _same(link, launcher_path(paths)):
            target = Path(os.readlink(link))
            if target.name != NAME:  # not ours, not an older pepo: someone else's command
                raise FileExistsError(f"{link} points to {target}; remove it and try again")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not os.access(folder, os.W_OK):
                raise PermissionError(f"{folder} is not writable")
            tmp = folder / f".{NAME}.{os.getpid()}"
            tmp.unlink(missing_ok=True)
            tmp.symlink_to(script)
            os.replace(tmp, link)  # swap at once, a running `pepo` keeps going
        except OSError as e:
            problems.append(f"{folder}: {e.strerror or e}")
            continue
        return link
    raise OSError("; ".join(problems) or "no folder to link in")


def remove(paths: PepoPaths, dirs: list[Path] | None = None) -> list[Path]:
    """Remove the links that point at pepo's launcher. Anything else stays."""
    launcher = launcher_path(paths)
    gone: list[Path] = []
    for folder in dirs if dirs is not None else default_dirs():
        link = folder / NAME
        if link.is_symlink() and _same(link, launcher):
            link.unlink()
            gone.append(link)
    return gone

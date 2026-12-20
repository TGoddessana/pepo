"""What the Add project window shows of the disk: the folders in a folder, which of them are git
repositories, and what is inside the picked one. Reads files only (no git process per row), so a
folder with hundreds of repositories lists at once. Everything here may block on a slow disk:
call it in a thread."""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field


def shown(name: str) -> str:
    """A file name as it can be drawn and searched: composed (macOS stores Hangul decomposed), one
    line, and no bytes the terminal cannot print."""
    name = unicodedata.normalize("NFC", name.encode("utf-8", "replace").decode("utf-8"))
    return "".join(c if c.isprintable() else "?" for c in name)


def short(path: str) -> str:
    """A path for reading: the home folder is "~"."""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if home != "/" and path.startswith(home + "/"):
        path = "~" + path[len(home) :]
    return shown(path)


@dataclass(frozen=True)
class Repo:
    root: str  # the main checkout: what project.add records for any path inside
    branch: str
    remote: str = ""  # origin, or the first one; without the scheme and any credentials
    linked: bool = False  # this folder is a linked worktree of `root`


@dataclass(frozen=True)
class Folder:
    path: str
    name: str  # as shown
    repo: Repo | None = None
    here: bool = False  # not a subfolder: the repository the listed folder is (in)


@dataclass
class Listing:
    path: str
    folders: list[Folder] = field(default_factory=list)
    inside_of: Folder | None = None  # the repository `path` is the top of, or is inside
    error: str = ""  # "missing" | "denied"


@dataclass
class Inside:
    names: list[str] = field(default_factory=list)  # folders first, with a "/"
    repos: int = 0
    denied: bool = False


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(256 * 1024)
    except OSError:
        return ""


def _remote(config: str) -> str:
    """origin's url from a git config, else the first remote's."""
    urls: dict[str, str] = {}
    name = None
    for line in config.splitlines():
        line = line.strip()
        if line.startswith("["):
            m = re.match(r'\[remote "(.+)"\]', line)
            name = m.group(1) if m else None
        elif name is not None and (m := re.match(r"url\s*=\s*(.+)", line)):
            urls.setdefault(name, m.group(1).strip().strip('"'))
    url = urls.get("origin") or next(iter(urls.values()), "")
    if "://" in url:
        url = url.split("://", 1)[1]
        host, sep, rest = url.partition("/")
        url = host.rpartition("@")[2] + sep + rest  # a token in the url stays off the screen
    elif m := re.match(r"(?:[^@/]+@)?([^/:]+):(.+)", url):  # git@github.com:acme/web.git
        url = f"{m.group(1)}/{m.group(2)}"
    return shown(url.rstrip("/").removesuffix(".git"))


def repo_at(path: str) -> Repo | None:
    """The repository whose top folder is `path`, or None."""
    dot = os.path.join(path, ".git")
    root, linked = path, False
    if os.path.isdir(dot):
        git_dir = common = dot
    elif os.path.isfile(dot):  # a linked worktree or a submodule: "gitdir: <path>"
        m = re.match(r"gitdir:\s*(.+)", _read(dot))
        if not m:
            return None
        git_dir = common = os.path.normpath(os.path.join(path, m.group(1).strip()))
        if rel := _read(os.path.join(git_dir, "commondir")).strip():
            common = os.path.normpath(os.path.join(git_dir, rel))
            if os.path.basename(common) == ".git":
                root, linked = os.path.dirname(common), True
    else:
        return None
    head = _read(os.path.join(git_dir, "HEAD")).strip()
    if not head:
        return None  # an empty or unreadable .git: git would refuse it too
    branch = head.removeprefix("ref: refs/heads/") if head.startswith("ref:") else head[:7]
    return Repo(root, shown(branch), _remote(_read(os.path.join(common, "config"))), linked)


def _around(path: str) -> Folder | None:
    """The repository `path` is in. One that is the home folder itself (dotfiles kept in ~) counts
    only at ~: else every folder under it would look like a part of a project."""
    at = path
    while True:
        if at == path or at != os.path.expanduser("~"):
            if repo := repo_at(at):
                return Folder(at, shown(os.path.basename(at) or at), repo, here=True)
        up = os.path.dirname(at)
        if up == at:
            return None
        at = up


def listing(path: str) -> Listing:
    out = Listing(path)
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.name == ".git" or not e.is_dir():
                        continue
                except OSError:
                    continue
                full = os.path.join(path, e.name)
                out.folders.append(Folder(full, shown(e.name), repo_at(full)))
    except PermissionError:
        out.error = "denied"
        return out
    except (OSError, ValueError):  # ValueError: a NUL in a typed path
        out.error = "missing"
        return out
    out.folders.sort(key=lambda f: (f.name.casefold(), f.name))
    out.inside_of = _around(path)
    return out


def inside(path: str) -> Inside:
    out = Inside()
    dirs: list[str] = []
    files: list[str] = []
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.name in (".git", ".DS_Store"):
                    continue
                try:
                    is_dir = e.is_dir()
                except OSError:
                    is_dir = False
                (dirs if is_dir else files).append(shown(e.name))
                if is_dir and os.path.exists(os.path.join(path, e.name, ".git")):
                    out.repos += 1
    except OSError:
        out.denied = True
        return out
    # dot files last: the rest says more about what this folder is
    order = lambda n: (n.startswith("."), n.casefold())  # noqa: E731
    out.names = [f"{n}/" for n in sorted(dirs, key=order)] + sorted(files, key=order)
    return out


def typed(text: str, base: str) -> tuple[str, str] | None:
    """What was typed, as (folder to list, filter in it), or None when it is just a filter. A name
    cannot hold a "/", so one makes it a path: absolute, from ~, or from `base`. A folder dragged
    into the terminal arrives quoted or with backslashes."""
    text = text.strip()
    if len(text) > 1 and text[0] in "'\"" and text[-1] == text[0]:
        text = text[1:-1]
    elif text.startswith(("/", "~")):
        text = re.sub(r"\\(.)", r"\1", text)
    if text == "~":
        text = "~/"
    if "/" not in text:
        return None
    folder, _, last = text.rpartition("/")
    if last in (".", ".."):
        folder, last = f"{folder}/{last}", ""
    return os.path.normpath(os.path.join(base, os.path.expanduser(folder + "/"))), last


def start_folder(project_paths: list[str]) -> str:
    """Where to begin: next to the project added last, else the home folder."""
    for p in reversed(project_paths):
        if os.path.isdir(parent := os.path.dirname(p)):
            return parent
    return os.path.expanduser("~")

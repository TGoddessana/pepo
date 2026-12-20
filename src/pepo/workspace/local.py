"""Local listeners and file explorer. Keep process inspection and filesystem I/O off the loop."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import ipaddress
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from pepo.contracts.models import Worktree
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext

from . import local_extra


def _command(*argv: str, cwd=None, empty_ok=False) -> bytes:
    result = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=10)
    if result.returncode and not (empty_ok and result.returncode == 1 and not result.stderr):
        raise OSError(result.stderr.decode(errors="replace").strip()[:500] or f"{argv[0]} failed")
    return result.stdout


def _mac_listeners():
    # Like orca's local-workspace-platform-port-scanner.ts. Use NUL fields for cwd.
    raw = _command(
        "lsof",
        "-nP",
        "-a",
        "-u",
        str(os.getuid()),
        "-iTCP",
        "-sTCP:LISTEN",
        "-Fpcfdn0",
        empty_ok=True,
    )
    listeners = []
    for field in raw.decode(errors="replace").split("\0"):
        field = field.lstrip("\n")
        tag, value = field[:1], field[1:]
        if tag == "p":
            pid, process, device = int(value), "", ""
        elif tag == "c":
            process = value
        elif tag == "f":
            device = ""
        elif tag == "d":
            device = value
        elif tag == "n":
            host, _, port = value.rpartition(":")
            if port.isdecimal():
                listeners.append((pid, process, device, host.strip("[]"), int(port)))
    if not listeners:
        return
    pids = ",".join(str(pid) for pid in sorted({item[0] for item in listeners}))
    raw = _command("lsof", "-nP", "-a", "-p", pids, "-d", "cwd", "-Fpn0", empty_ok=True)
    paths = {}
    for field in raw.decode(errors="replace").split("\0"):
        field = field.lstrip("\n")
        if field.startswith("p"):
            pid = int(field[1:])
        elif field.startswith("n/"):
            paths[pid] = field[1:]
    for pid, process, device, host, port in listeners:
        yield pid, process, paths.get(pid), device, host, port


def _linux_listeners(proc=Path("/proc")):
    sockets = {}
    for name in ("tcp", "tcp6"):
        path = proc / "net" / name
        if name == "tcp6" and not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            fields = line.split()
            if fields[3] != "0A" or int(fields[7]) != os.getuid():
                continue
            addr, port = fields[1].split(":")
            packed = b"".join(
                int(addr[i : i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, len(addr), 8)
            )
            host = socket.inet_ntop(socket.AF_INET if name == "tcp" else socket.AF_INET6, packed)
            sockets[f"socket:[{fields[9]}]"] = host, int(port, 16)
    if not sockets:
        return
    for folder in proc.iterdir():
        if not folder.name.isdecimal():
            continue
        try:
            if folder.stat().st_uid != os.getuid():
                continue
            for fd in (folder / "fd").iterdir():
                try:
                    inode = os.readlink(fd)
                except OSError:
                    continue
                if inode in sockets:
                    # Field 22, after the parenthesized (possibly spaced) comm.
                    start = (
                        (folder / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[19]
                    )
                    yield (
                        int(folder.name),
                        (folder / "comm").read_text(errors="replace").strip(),
                        os.readlink(folder / "cwd"),
                        f"{start}/{inode}",
                        *sockets[inode],
                    )
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue


def _ports(worktrees, current, action, data):
    roots = sorted(
        ((Path(path).resolve(), wid, name, project) for path, wid, name, project in worktrees),
        key=lambda item: len(item[0].parts),
        reverse=True,
    )
    listeners = list(_mac_listeners() if sys.platform == "darwin" else _linux_listeners())
    by_cwd = {
        item: next(
            (
                (wid, name, project)
                for root, wid, name, project in roots
                if item[2] and Path(item[2]).is_relative_to(root)
            ),
            None,
        )
        for item in listeners
    }
    # No workspace by working directory: look for a workspace path in the command line, as
    # orca does (local-workspace-port-attribution.ts:87-104). Only those processes are asked.
    commands = local_extra.command_lines([item[0] for item, owner in by_cwd.items() if not owner])
    rows = {}
    for pid, process, cwd, identity, host, port in listeners:
        owner = by_cwd[pid, process, cwd, identity, host, port]
        via = "cwd" if owner else ""
        if not owner and pid in commands:
            owner = local_extra.attribute_command(commands[pid], roots)
            via = "command" if owner else ""
        owner = owner or ("", "", "")
        if host == "*":
            connect = "127.0.0.1"
        else:
            addr = ipaddress.ip_address(host)
            connect = (
                ("[::1]" if addr.is_unspecified else f"[{addr}]")
                if addr.version == 6
                else ("127.0.0.1" if addr.is_unspecified else str(addr))
            )
        url = f"{'https' if port in (443, 8443) else 'http'}://{connect}:{port}"
        rows[pid, port, host] = dict(
            pid=pid,
            process=process,
            host=host,
            port=port,
            url=url,
            project=owner[2],
            worktree=owner[1],
            worktree_id=owner[0],
            via=via,
            identity=hashlib.sha256(identity.encode()).hexdigest() if identity else "",
        )
    if action == "terminate":
        row = rows.get((data.get("pid"), data.get("port"), data.get("host")))
        if (
            not row
            or not row["identity"]
            or not row["worktree_id"]
            or row["pid"] in (0, 1, os.getpid(), os.getppid())
            or any(data.get(key) != row[key] for key in ("identity", "process", "worktree_id"))
        ):
            raise RpcError(
                ErrorCode.REFUSED, "Listener changed or outside a known workspace. Refresh ports."
            )
        os.kill(row["pid"], signal.SIGTERM)
        return {"ok": True}
    ordered = sorted(
        rows.values(),
        key=lambda r: (
            r["worktree_id"] != current,
            not r["worktree_id"],
            r["project"],
            r["worktree"],
            r["port"],
            r["pid"],
        ),
    )
    limit = max(1, int(data.get("limit", len(ordered))))
    return {"rows": ordered[:limit]}


def _status(root):
    raw = _command(
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--ignored=matching",
        "-uall",
        cwd=root,
    )
    result = {}
    for item in raw.decode(errors="replace").split("\0"):
        if item:
            path, code = item[3:].rstrip("/"), item[:2].strip()
            result[path] = code
            if code != "!!":
                while "/" in path:
                    path = path.rsplit("/", 1)[0]
                    result.setdefault(path, "*")
    return result


@contextmanager
def _directory(root, parts):
    # Walk through descriptors, so swapping a parent for a symlink cannot redirect a mutation.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _identity(info):
    return f"{info.st_dev}/{info.st_ino}/{info.st_ctime_ns}"


def _tree(root, data):
    expanded = set(data.get("expanded", []))
    query = data.get("query", "").strip().casefold()
    limit = max(1, min(1000, int(data.get("limit", 300))))
    offset = max(0, int(data.get("offset", 0)))
    warnings = []
    try:
        statuses = _status(root)
    except (OSError, subprocess.TimeoutExpired) as e:
        statuses = {}
        warnings.append(str(e))

    def walk(parts=(), ignored=False):
        try:
            with _directory(root, parts) as fd, os.scandir(fd) as entries:
                items = sorted(
                    (
                        (entry.name, entry.is_dir(follow_symlinks=False))
                        for entry in entries
                        if entry.name.lower() != ".git"
                        and (data.get("hidden") or not entry.name.startswith("."))
                    ),
                    key=lambda pair: (not pair[1], pair[0].casefold(), pair[0]),
                )
                for name, is_dir in items:
                    try:
                        name.encode()
                    except UnicodeEncodeError:
                        warnings.append("Skipped a non-UTF-8 name")
                        continue
                    path = "/".join((*parts, name))
                    code = "!!" if ignored else statuses.get(path, "")
                    if code == "!!" and not data.get("ignored"):
                        continue
                    if query in path.casefold() and (
                        not data.get("changed") or code not in ("", "!!")
                    ):
                        try:
                            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        except OSError as exc:
                            warnings.append(str(exc))
                            continue
                        kind = (
                            "link"
                            if stat.S_ISLNK(info.st_mode)
                            else "dir"
                            if stat.S_ISDIR(info.st_mode)
                            else "file"
                            if stat.S_ISREG(info.st_mode)
                            else "other"
                        )
                        yield dict(
                            path=path,
                            kind=kind,
                            status=code,
                            depth=len(parts),
                            identity=_identity(info),
                        )
                    if is_dir and (query or path in expanded):
                        if len(parts) < 80:
                            yield from walk((*parts, name), code == "!!")
                        else:
                            warnings.append(f"Directory too deep: {path}")
        except OSError as exc:
            warnings.append(str(exc))

    rows = list(islice(walk(), offset, offset + limit + 1))
    return dict(
        root=str(root), rows=rows[:limit], more=len(rows) > limit, warning=" / ".join(warnings[:2])
    )


def _parts(value):
    parts = value.split("/")
    if any(p in ("", ".", "..") or p.lower() == ".git" or "\0" in p for p in parts):
        raise ValueError("Expected a relative workspace path outside .git")
    return parts


def _rename(fd, name, target):
    # Atomic no-clobber, including when a second client creates the destination during rename.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameatx_np" if sys.platform == "darwin" else "renameat2", None)
    if rename is None:
        raise OSError("Exclusive rename unavailable")
    if rename(fd, os.fsencode(name), fd, os.fsencode(target), 4 if sys.platform == "darwin" else 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def _files(root, action, data):
    if action == "tree":
        return _tree(root, data)
    *parents, name = _parts(data["path"])
    with _directory(root, parents) as fd:
        if action == "touch":
            os.close(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644, dir_fd=fd))
        elif action == "mkdir":
            os.mkdir(name, dir_fd=fd)
        else:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if action == "open":
                if "identity" in data and data["identity"] != _identity(info):
                    raise RpcError(ErrorCode.CONFLICT, "Entry changed. Refresh files.")
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Only regular files can open in the editor")
                return {"path": str(root / data["path"])}
            if data.get("identity") != _identity(info):
                raise RpcError(ErrorCode.CONFLICT, "Entry changed. Refresh files.")
            if action == "rename":
                (target,) = _parts(data["name"])
                _rename(fd, name, target)
            elif action == "delete":
                if stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(name, dir_fd=fd)
                else:
                    os.unlink(name, dir_fd=fd)
            else:
                raise ValueError("Unknown file action")
    return {"ok": True}


async def execute(cc: CallContext, wt: Worktree, action: str, data: dict) -> dict:
    reads = ("ports", "tree", "open", "search", "trashed")
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "Only the local user can do this")
    if action not in reads and not cc.is_person:
        # the owner at a shell, or an agent: the same words as every other person-only action
        raise RpcError(ErrorCode.REFUSED, "Confirm this action in pepo")
    if action in ("delete", "terminate", "trash") and data.get("confirm") is not True:
        raise RpcError(ErrorCode.REFUSED, "Confirmation required")
    try:
        root = Path(wt.path)
        if action in ("search", "trash", "restore", "trashed"):
            stack = cc.daemon.service("workspace_actions").trash
            if action == "search":
                return await asyncio.to_thread(local_extra.search, root, data)
            if action == "trashed":
                return local_extra.trashed(stack, wt.id)
            if action == "restore":
                return await asyncio.to_thread(local_extra.restore, root, data, stack, wt.id)
            return await asyncio.to_thread(
                local_extra.trash, root, data, stack, wt.id, _directory, _identity
            )
        if action in ("ports", "terminate"):
            roots = cc.daemon.store.conn.execute(
                """SELECT w.path,w.id,w.name,coalesce(p.display_name,p.name)
                FROM worktrees w JOIN projects p ON w.project_id=p.id WHERE w.archived_at IS NULL"""
            ).fetchall()
            return await asyncio.to_thread(_ports, roots, wt.id, action, data)
        if action not in ("tree", "open", "mkdir", "touch", "rename", "delete"):
            raise ValueError("Unknown local action")
        return await asyncio.to_thread(_files, Path(wt.path), action, data)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise RpcError(ErrorCode.INVALID_PARAMS, str(exc)) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RpcError(ErrorCode.UNAVAILABLE, str(exc)) from exc

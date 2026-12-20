"""Memory/CPU of an app's own processes (shells and what runs in them excluded).

usage: measure.py pepo <pepo_home> <tmux_socket_name>
       measure.py orca <orca_app_path>
Prints one JSON line: processes, rss_mb, footprint_mb, cpu_s (cumulative CPU time).
"""

import json
import os
import re
import subprocess
import sys

SHELLS = {"zsh", "-zsh", "bash", "-bash", "sh", "-sh", "login", "fish"}
# short-lived tools and this script itself are not the app
TRANSIENT = {"ps", "codesign", "git", "git-remote-https", "git-remote-http", "footprint"}


def ps() -> dict[int, dict]:
    """pid, ppid, rss, cpu time, name (basename of the executable; may contain spaces), args."""
    names = {}
    for line in subprocess.run(
        ["ps", "-axo", "pid=,comm="], capture_output=True, text=True
    ).stdout.splitlines():
        pid, _, comm = line.strip().partition(" ")
        names[int(pid)] = comm.strip().rsplit("/", 1)[-1]
    procs = {}
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,rss=,time=,args="], capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        pid, ppid, rss, cpu = parts[:4]
        args = parts[4] if len(parts) > 4 else ""
        procs[int(pid)] = {
            "pid": int(pid),
            "ppid": int(ppid),
            "rss_kb": int(rss),
            "cpu": cpu,
            "comm": names.get(int(pid), ""),
            "args": args,
        }
    return procs


def cpu_seconds(t: str) -> float:
    # [[dd-]hh:]mm:ss.cc
    d = 0
    if "-" in t:
        dd, t = t.split("-", 1)
        d = int(dd) * 86400
    parts = [float(x) for x in t.split(":")]
    s = 0.0
    for p in parts:
        s = s * 60 + p
    return d + s


def children(procs: dict[int, dict]) -> dict[int, list[int]]:
    ch: dict[int, list[int]] = {}
    for p in procs.values():
        ch.setdefault(p["ppid"], []).append(p["pid"])
    return ch


def tree(roots: list[int], procs, ch) -> set[int]:
    """Descendants of roots, stopping at shells (terminal contents are not the app)."""
    seen: set[int] = set()
    me = {os.getpid(), os.getppid()}
    stack = [r for r in roots if r in procs and r not in me]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        if procs[pid]["comm"] in SHELLS and pid not in roots:
            continue
        if procs[pid]["comm"] in TRANSIENT or pid in me:
            continue
        seen.add(pid)
        stack.extend(ch.get(pid, []))
    return seen


def footprint_kb(pid: int) -> float:
    out = subprocess.run(["footprint", "-p", str(pid)], capture_output=True, text=True).stdout
    m = re.search(r"Footprint:\s*([\d.]+)\s*(KB|MB|GB|B)\b", out)
    if not m:
        return 0.0
    v, unit = float(m.group(1)), m.group(2)
    return v * {"B": 1 / 1024, "KB": 1, "MB": 1024, "GB": 1024 * 1024}[unit]


def report(pids: set[int], procs) -> dict:
    rows = []
    for pid in sorted(pids):
        p = procs[pid]
        rows.append(
            {
                "pid": pid,
                "name": p["comm"],
                "args": p["args"][:120],
                "rss_mb": round(p["rss_kb"] / 1024, 1),
                "fp_mb": round(footprint_kb(pid) / 1024, 1),
                "cpu_s": cpu_seconds(p["cpu"]),
            }
        )
    return {
        "processes": len(rows),
        "rss_mb": round(sum(r["rss_mb"] for r in rows), 1),
        "footprint_mb": round(sum(r["fp_mb"] for r in rows), 1),
        "cpu_s": round(sum(r["cpu_s"] for r in rows), 2),
        "rows": rows,
    }


def pepo_roots(home: str, sock: str, procs) -> list[int]:
    roots = []
    # the daemon, and the pty host (pepo.pty.host; after a daemon restart it is no longer the
    # daemon's child, so it is found by its pidfile next to the daemon socket)
    sock_path = os.environ.get("PEPO_SOCKET") or f"{home}/run/pepo.sock"
    stem = os.path.splitext(os.path.basename(sock_path))[0]
    host_pidfile = os.path.join(os.path.dirname(sock_path), f"{stem}-ptyhost.pid")
    for pidfile in (f"{home}/run/pepo.pid", host_pidfile):
        try:
            roots.append(int(open(pidfile).read().split()[0]))
        except (OSError, ValueError):
            pass
    out = subprocess.run(
        ["tmux", "-L", sock, "list-panes", "-a", "-F", "#{pane_pid}"],
        capture_output=True,
        text=True,
    ).stdout
    for line in out.split():
        pid = int(line)
        # the pane's shell is the root of the pane; take its children (the pepo apps)
        roots.extend(c for c, p in procs.items() if p["ppid"] == pid)
        if procs.get(pid, {}).get("comm") not in SHELLS:
            roots.append(pid)  # the pane runs pepo directly
    return roots


def orca_roots(app: str, procs) -> list[int]:
    return [pid for pid, p in procs.items() if app in p["args"]]


def main() -> None:
    kind = sys.argv[1]
    procs = ps()
    ch = children(procs)
    if kind == "pepo":
        roots = pepo_roots(sys.argv[2], sys.argv[3], procs)
    else:
        roots = orca_roots(sys.argv[2], procs)
    print(json.dumps(report(tree(roots, procs, ch), procs), ensure_ascii=False))


if __name__ == "__main__":
    main()

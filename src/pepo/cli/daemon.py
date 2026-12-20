"""`pepo daemon start|stop|status|run|logs`."""

from __future__ import annotations

import argparse
import json
import sys
import time


def _start(args: argparse.Namespace) -> int:
    from pepo.daemon.launcher import DaemonStartError, probe, start_detached

    hello = probe()
    if hello is not None:
        print(f"pepo daemon already running (pid {hello.get('pid')})")
        return 0
    try:
        pid = start_detached(timeout=args.timeout)
    except DaemonStartError as e:
        print(f"pepo: {e}", file=sys.stderr)
        return 1
    print(f"pepo daemon started (pid {pid})")
    return 0


def _stop(args: argparse.Namespace) -> int:
    from pepo.contracts.rpc import RpcError
    from pepo.daemon.launcher import live_host_terminals, stop_daemon

    before = live_host_terminals()
    try:
        was_running = stop_daemon(timeout=args.timeout, kill_terminals=args.all)
    except RpcError as e:
        print(f"pepo: {e.message}", file=sys.stderr)
        return 2
    print("pepo daemon stopped" if was_running else "pepo daemon is not running")
    if args.all:
        if before:
            print(f"{before} terminal(s) ended")
    else:
        left = live_host_terminals()
        if left:
            print(
                f"{left} terminal(s) keep running; `pepo daemon start` reattaches them, "
                "`pepo daemon stop --all` ends them"
            )
    return 0


def _status(args: argparse.Namespace) -> int:
    from pepo.client import DaemonNotRunning, SyncClient
    from pepo.daemon.launcher import host_status, status

    info = status()
    host = host_status()
    host_live = sum(1 for s in (host or {}).get("sessions", []) if s.get("alive"))
    host_json = {"pid": host.get("pid"), "terminals": host_live} if host else None
    if not info.running:
        if args.json:
            print(json.dumps({"running": False, "socket": str(info.socket), "pty_host": host_json}))
        else:
            print(f"pepo daemon is not running (socket {info.socket})")
            if host:
                print(f"  pty host pid {host.get('pid')} still runs {host_live} terminal(s)")
        return 3
    try:
        with SyncClient(socket_path=info.socket) as c:
            st = c.call("system.status", {})
    except DaemonNotRunning:
        print("pepo daemon is not running", file=sys.stderr)
        return 3
    st = {"running": True, "socket": str(info.socket), **(info.hello or {}), **st}
    st["pty_host"] = host_json
    if args.json:
        print(json.dumps(st, indent=2))
    else:
        up = st["uptime_ms"] // 1000
        print(f"pepo daemon running, pid {st['pid']}, up {up // 3600}h{up % 3600 // 60:02d}m")
        print(f"  socket     {st['socket']}")
        print(f"  version    {st.get('daemon_version')} (contracts {st.get('contract_version')})")
        print(f"  projects   {st['projects']}")
        print(f"  terminals  {st['terminals_running']} running")
        if host:
            print(f"  pty host   pid {host.get('pid')}, {host_live} terminal(s)")
        else:
            print("  pty host   not running (starts with the first terminal)")
        print(f"  agents     {st['agents_working']} working")
        print(f"  needs you  {st['needs_you']}")
    return 0


def _run(args: argparse.Namespace) -> int:
    from pepo.daemon import run_foreground

    return run_foreground(log_stderr=True)


def _logs(args: argparse.Namespace) -> int:
    from pepo.daemon.launcher import log_path

    path = log_path()
    if not path.exists():
        print(f"pepo: no daemon log yet ({path})", file=sys.stderr)
        return 1
    with open(path, errors="replace") as f:
        lines = f.readlines()
        sys.stdout.writelines(lines[-args.lines :] if args.lines > 0 else lines)
        sys.stdout.flush()
        if not args.follow:
            return 0
        try:
            while True:
                line = f.readline()
                if line:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                else:
                    time.sleep(0.25)
        except KeyboardInterrupt:
            return 0


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser("daemon", help="start, stop and inspect the pepo daemon")
    dsub = p.add_subparsers(dest="daemon_command", metavar="<action>", required=True)

    s = dsub.add_parser("start", help="start the daemon in the background")
    s.add_argument("--timeout", type=float, default=10.0)
    s.set_defaults(func=_start)

    s = dsub.add_parser(
        "stop", help="stop the daemon (terminals keep running; --all ends them too)"
    )
    s.add_argument("--timeout", type=float, default=10.0)
    s.add_argument(
        "--all",
        action="store_true",
        help="also end every terminal (and the pty host that keeps them)",
    )
    s.set_defaults(func=_stop)

    s = dsub.add_parser("status", help="is the daemon running, and what it holds")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=_status)

    s = dsub.add_parser("run", help="run the daemon in the foreground (debugging)")
    s.set_defaults(func=_run)

    s = dsub.add_parser("logs", help="print the daemon log")
    s.add_argument("-n", "--lines", type=int, default=50)
    s.add_argument("-f", "--follow", action="store_true")
    s.set_defaults(func=_logs)

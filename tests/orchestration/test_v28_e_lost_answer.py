"""Scene 16 (docs/07 section 8), the CLI's side: the answer to a change is lost. Real sockets: a
little daemon that drops, stalls or answers, as each test says."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import socket
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from pepo.cli.main import main
from pepo.cli.orchestration import mail, start, transport

DROP = object()  # close the connection instead of answering
STALL = object()  # never answer
Step = Callable[[dict[str, Any]], Any]


class LittleDaemon:
    """Answers system.hello; every other request takes the next step: a result, DROP, STALL or a
    function of its params."""

    def __init__(self, path: Path, steps: list[Any]) -> None:
        self.steps = steps
        self.seen: list[tuple[str, dict[str, Any]]] = []
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(str(path))
        self.sock.listen()
        self.open: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.open.append(conn)
            threading.Thread(target=self._talk, args=(conn,), daemon=True).start()

    def _talk(self, conn: socket.socket) -> None:
        with conn, conn.makefile("rb") as lines:
            for line in lines:
                req = json.loads(line)
                result: Any = {"caller": "owner"}
                if req["method"] != "system.hello":
                    self.seen.append((req["method"], req["params"]))
                    step = self.steps.pop(0) if self.steps else DROP
                    result = step(req["params"]) if callable(step) else step
                if result is DROP:
                    conn.shutdown(socket.SHUT_RDWR)
                    return
                if result is not STALL:
                    conn.sendall(json.dumps({"id": req["id"], "result": result}).encode() + b"\n")

    def close(self) -> None:
        self.sock.close()
        for c in self.open:
            c.close()


@pytest.fixture
def serve(monkeypatch):
    d = Path(tempfile.mkdtemp(prefix="pepo-e"))  # short: a socket path has a length limit
    monkeypatch.setenv("PEPO_SOCKET", str(d / "s"))
    running: list[LittleDaemon] = []

    def go(*steps: Any) -> LittleDaemon:
        (d / "s").unlink(missing_ok=True)
        running.append(LittleDaemon(d / "s", list(steps)))
        return running[-1]

    yield go
    for r in running:
        r.close()
    shutil.rmtree(d)


@pytest.fixture
def cli(capsys):
    def call(*words: str) -> tuple[int, str, str]:
        try:
            code = main(["orchestration", *words])
        except SystemExit as e:
            code = int(e.code or 0)
        got = capsys.readouterr()
        return code, got.out.rstrip("\n"), got.err.rstrip("\n")

    return call


DISPATCH = {
    "id": "dsp_1",
    "run_id": "run_1",
    "task_id": "task_1",
    "status": "dispatched",
    "worker_state": "ready",
    "created_at": 1,
    "updated_at": 1,
}
STARTED = {"dispatch": DISPATCH, "worktree_id": "wt_1", "agent_session_id": "ag_1"}
SPEC = 'it\'s `x` & "y"'


def test_a_dropped_start_tells_how_to_recover_and_the_retry_is_the_same_change(serve, cli):
    d = serve(DROP, {"request_id": "x", "state": "absent", "interpretation": "No record."})
    code, out, err = cli(
        "worker-start", "--worktree", "new-child", "--spec", SPEC, "--agent", "fake"
    )
    assert code == 1
    rid = d.seen[0][1]["request_id"]
    assert re.fullmatch(r"req_[0-9a-f]{12}", rid)
    assert err == (
        "error: outcome_unknown: The connection to the pepo daemon closed before it answered."
        f" The outcome of request {rid} is unknown."
    )
    assert "do not start it again with a new id" in out and "do not assume it failed" in out
    assert f"Run `pepo orchestration request-show --request {rid}` before retrying." in out
    # the CLI looked once itself, and started nothing
    assert [m for m, _ in d.seen] == ["orchestration.worker-start", "orchestration.request-show"]

    # the command it prints, run as printed, is the same change
    again = re.search(
        r"run `(pepo orchestration worker-start --worktree new-child .*? --retry-request req_\w+)`",
        out,
    )
    assert again
    words = shlex.split(again.group(1))
    d2 = serve(STARTED)
    code, out, _ = cli(*words[2:])
    assert code == 0 and "dispatch=dsp_1" in out
    assert d2.seen == [("orchestration.worker-start", d.seen[0][1])]


def test_the_outcome_is_found_when_the_start_had_landed(serve, cli):
    landed = {
        "request_id": "x",
        "state": "completed",
        "method": "orchestration.worker-start",
        "interpretation": "It landed.",
        "receipt": STARTED,
    }
    d = serve(DROP, landed)
    code, out, err = cli("worker-start", "--worktree", "new-child", "--spec", "x")
    assert (code, err) == (0, "") and "dispatch=dsp_1 task=task_1" in out
    assert d.seen[1][1] == {"request_id": d.seen[0][1]["request_id"]}
    # still starting: name the worker it already has
    serve(DROP, {**landed, "state": "pending", "receipt": {"accepted": {"dispatch_id": "dsp_7"}}})
    code, out, err = cli("worker-start", "--worktree", "new-child", "--spec", "x")
    assert code == 1 and "pepo accepted worker dsp_7." in err
    assert "worker-show --dispatch dsp_7" in out and "Do not start this Task again." in out


def test_a_timeout_names_how_long_it_waited(serve, cli, monkeypatch):
    monkeypatch.setattr(start, "client_timeout_s", lambda ms, new_worktree=False: 0.2)
    serve(STALL, STALL)
    monkeypatch.setattr(start, "RECEIPT_READ_TIMEOUT_S", 0.2)
    code, out, err = cli("worker-start", "--worktree", "new-child", "--spec", "x", "--json")
    assert code == 1 and "did not answer within 1s" in err
    got = json.loads(out)
    assert got["ok"] is False and got["error"]["code"] == "outcome_unknown"
    data = got["error"]["data"]
    assert data["recovery"]["disposition"] == "outcome_unknown"
    assert data["recovery"]["queryCommand"].endswith(data["requestId"])
    assert data["recovery"]["retryCommand"].endswith(f"--retry-request {data['requestId']}")
    assert len(data["nextSteps"]) == 2


def test_worker_start_waits_longer_than_its_timeout():
    assert start.client_timeout_s(None) == 110
    assert start.client_timeout_s(90_000) == 140
    assert start.client_timeout_s(90_000, new_worktree=True) > 140


def test_retry_of_a_retry_keeps_one_id_and_stdin_is_mentioned(serve, cli, monkeypatch):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("spec"))
    d = serve(DROP)
    words = ["task-create", "--run", "run_1", "--spec-file", "-", "--retry-request", "req_abc"]
    code, out, _ = cli(*words)
    assert code == 1 and d.seen[0][1]["request_id"] == "req_abc"
    assert out.count("--retry-request req_abc") == 1
    assert "Pipe the same input into the retry again; it reads stdin." in out


def test_a_damaged_id_is_refused(serve, cli):
    d = serve()
    code, _, err = cli("worker-stop", "--dispatch", "d", "--retry-request", "req_")
    assert code == 2 and "must be the id pepo reported" in err and not d.seen


def test_daemon_not_running_is_not_an_unknown_outcome(serve, cli):
    code, out, err = cli("worker-start", "--worktree", "new-child", "--spec", "x")
    assert code == 3
    assert err == "error: daemon_not_running: The pepo daemon is not running. Nothing was sent."
    assert "pepo daemon start" in out and "--retry-request" not in out
    code, out, _ = cli("worker-list", "--json")
    assert code == 3 and json.loads(out)["error"]["code"] == "daemon_not_running"
    # a retry that finds no daemon still has the first try to settle
    code, out, err = cli("worker-stop", "--dispatch", "d", "--retry-request", "req_abc")
    assert code == 3 and "may have taken effect" in out and "--retry-request req_abc" in out


def test_a_lost_read_is_simply_run_again(serve, cli):
    serve(DROP)
    code, _, err = cli("worker-list")
    assert code == 3 and err.endswith("This command changes nothing; run it again.")


# ------------------------------------------------------------------ worker_done


DONE = ["send", "--type", "worker_done", "--subject", "done", "--body", "b", "--outcome"]
SENT = {
    "message": {
        "id": "msg_1",
        "seq": 1,
        "from_handle": "terminal:w",
        "to_handle": "chat:c",
        "subject": "done",
        "created_at": 1,
    }
}


@pytest.fixture
def naps(monkeypatch):
    """The waits between tries, on a clock that moves only by them."""
    slept: list[float] = []
    monkeypatch.setattr(transport, "sleep", slept.append)
    monkeypatch.setattr(transport, "monotonic", lambda: sum(slept))
    return slept


def test_a_report_is_sent_again_under_one_id(serve, cli, naps):
    d = serve(DROP, DROP, SENT)
    code, out, _ = cli(*DONE, "succeeded")
    assert code == 0 and "message=msg_1" in out
    assert naps == [1, 2] and len({p["request_id"] for _, p in d.seen}) == 1
    # other mail is never sent again by itself
    d = serve(DROP, SENT)
    assert cli("send", "--to", "chat:c", "--subject", "s")[0] == 1 and len(d.seen) == 1


def test_a_report_that_timed_out_is_replayed_once(serve, cli, naps, monkeypatch):
    monkeypatch.setattr(mail, "client_timeout_s", lambda ms: 0.2)
    d = serve(STALL, STALL, SENT)
    code, out, err = cli(*DONE, "succeeded")
    assert code == 1 and len(d.seen) == 2 and "did not answer within" in err
    assert "--retry-request" in out


def test_a_report_waits_two_minutes_for_the_daemon(serve, cli, naps):
    code, out, err = cli(*DONE, "failed")
    assert code == 3 and "Nothing was sent." in err
    assert naps[:5] == [1, 2, 4, 8, 15] and 100 < sum(naps) <= mail.WORKER_DONE_RETRY_S

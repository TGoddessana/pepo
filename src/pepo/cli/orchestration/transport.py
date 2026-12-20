"""One call to the daemon, and what to say when its answer is lost.

Every change carries a request id (`req_...`, or the one --retry-request names). The daemon records
the outcome under it, so a retry with the same id gets that outcome back instead of a second change.
Port of tmp/orca/src/cli/orchestration/recovery/mutation-request.ts:11-93 and
orchestration-mutation-recovery.ts:14-150.
"""

from __future__ import annotations

import argparse
import math
import shlex
import time
from typing import Any

from pepo.contracts.rpc import ErrorCode, RpcError

from .flags import retry_request_id
from .output import Failure, drop

READ_TIMEOUT_S = 30.0
# Stopping or closing a worker waits for its process; typing into one waits for its turn.
ACT_TIMEOUT_S = 60.0
CONNECT_TIMEOUT_S = 15.0

MAX_RETRY_DELAY_S = 15.0

ERROR_NAMES = {
    ErrorCode.NOT_FOUND: "not_found",
    ErrorCode.CONFLICT: "conflict",
    ErrorCode.REFUSED: "refused",
    ErrorCode.UNAVAILABLE: "unavailable",
    ErrorCode.BAD_STATE: "bad_state",
    ErrorCode.INVALID_PARAMS: "invalid_argument",
    ErrorCode.METHOD_NOT_FOUND: "method_not_found",
}

NOT_RUNNING = "The pepo daemon is not running. Nothing was sent."
START_IT = "Start it with `pepo daemon start`, then run the command again."

sleep = time.sleep
monotonic = time.monotonic


class NotSent(Exception):
    """The daemon never got the request. running: something holds the socket but did not answer."""

    def __init__(self, running: bool = False) -> None:
        super().__init__("not sent")
        self.running = running


class AnswerLost(Exception):
    """The request was sent; its answer never came. The change may or may not have happened."""

    def __init__(self, timed_out: bool, timeout: float) -> None:
        super().__init__("answer lost")
        self.timed_out = timed_out
        self.timeout = timeout


def rpc(method: str, params: dict[str, Any], timeout: float) -> Any:
    """Raises NotSent, AnswerLost or RpcError. Everything above goes through here."""
    from pepo.client import DaemonNotRunning, SyncClient

    c = SyncClient(timeout=min(timeout, CONNECT_TIMEOUT_S))
    try:
        try:
            c.connect()
        except DaemonNotRunning:
            raise NotSent() from None
        except (OSError, ValueError):
            raise NotSent(running=True) from None
        c.sock.settimeout(timeout)
        try:
            return c.call(method, params)
        except (OSError, ValueError) as e:  # dropped, timed out, or an answer cut in the middle
            raise AnswerLost(isinstance(e, TimeoutError), timeout) from None
    finally:
        c.close()


def refused(e: RpcError) -> Failure:
    name = e.data.get("code")
    if not isinstance(name, str) or not name:
        name = ERROR_NAMES.get(e.code, "error")
    step = e.data.get("next")
    return Failure(
        name,
        e.message,
        # a change that a daemon restart cut off: nobody knows how far it got (receipts.py)
        exit_code=1 if name == "operation_unknown" else 2,
        data=e.data or None,
        next_step=step if isinstance(step, str) else None,
    )


def not_sent(e: NotSent) -> Failure:
    if e.running:
        return Failure(
            "daemon_not_answering",
            "The pepo daemon did not answer. Nothing was sent.",
            exit_code=3,
            detail=["Wait a few seconds, then run the command again."],
        )
    return Failure("daemon_not_running", NOT_RUNNING, exit_code=3, detail=[START_IT])


def query(
    method: str, params: dict[str, Any] | None = None, timeout: float = READ_TIMEOUT_S
) -> Any:
    """A call that changes nothing."""
    try:
        return rpc(f"orchestration.{method}", params or {}, timeout)
    except NotSent as e:
        raise not_sent(e) from None
    except AnswerLost as e:
        raise Failure(
            "answer_lost",
            f"{_what_happened(e)} This command changes nothing; run it again.",
            exit_code=3,
        ) from None
    except RpcError as e:
        raise refused(e) from None


def mutate(
    a: argparse.Namespace,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float = READ_TIMEOUT_S,
    retry_for_s: float = 0,
) -> Any:
    """A call that changes something. retry_for_s: keep trying with the same request id that long
    (a worker reports once, right before its turn ends, so its report must not be lost)."""
    from pepo.contracts.ids import new_id

    again = retry_request_id(a)
    request_id = again or new_id("request")
    params = {**params, "request_id": request_id}
    deadline = monotonic() + retry_for_s
    delay = 1.0
    lost: AnswerLost | None = None
    replayed = False
    while True:
        try:
            return rpc(f"orchestration.{method}", params, timeout)
        except RpcError as e:
            # A refusal covers only its own attempt, never an earlier timeout that may have landed
            # (mutation-request.ts:78-86)
            if lost is not None and lost.timed_out:
                raise lost_answer(a, lost, request_id) from None
            raise refused(e) from None
        except NotSent as e:
            error: Exception = e
        except AnswerLost as e:
            # the first timeout is the outcome to report: it may have landed
            lost = lost if lost is not None and lost.timed_out else e
            error = e
        if retry_for_s > 0 and not replayed and monotonic() + delay <= deadline:
            # after a timeout, exactly one replay (mutation-request.ts:33-58)
            replayed = lost is not None and lost.timed_out
            sleep(delay)
            delay = min(delay * 2, MAX_RETRY_DELAY_S)
            continue
        if lost is not None:
            raise lost_answer(a, lost, request_id) from None
        assert isinstance(error, NotSent)
        if again:
            raise still_unknown(a, error, request_id) from None
        raise not_sent(error) from None


# ------------------------------------------------------------------ a lost answer


def _what_happened(e: AnswerLost) -> str:
    if e.timed_out:
        return f"The pepo daemon did not answer within {math.ceil(e.timeout)}s."
    return "The connection to the pepo daemon closed before it answered."


def same_command(a: argparse.Namespace, request_id: str) -> str:
    """The command as it was typed, with --retry-request.
    # tmp/orca/src/cli/orchestration/recovery/orchestration-recovery-command.ts:75-102"""
    words: list[str] = []
    given = iter(a.command_line)
    for word in given:
        if word == "--retry-request":
            next(given, None)
        elif not word.startswith("--retry-request="):
            words.append(word)
    return shlex.join([*words, "--retry-request", request_id])


def _stdin_note(a: argparse.Namespace) -> list[str]:
    words = a.command_line
    reads = any(
        w.endswith("-file") and nxt == "-" or w.endswith("-file=-")
        for w, nxt in zip(words, [*words[1:], ""], strict=True)
    )
    return ["Pipe the same input into the retry again; it reads stdin."] if reads else []


def lost_answer(a: argparse.Namespace, e: AnswerLost, request_id: str) -> Failure:
    ask = shlex.join(["pepo", "orchestration", "request-show", "--request", request_id])
    again = same_command(a, request_id)
    steps = [
        f"Run `{ask}` before retrying.",
        f"If request-show reports completed or pending, run `{again}` from this same terminal."
        " --retry-request reuses the same operation identity so pepo can replay, join, or safely"
        " recover it without starting a separate duplicate. If request-show reports absent,"
        " inspect the affected state before deciding whether to retry; absence does not prove a"
        " retry is safe.",
        *_stdin_note(a),
    ]
    return Failure(
        "outcome_unknown",
        f"{_what_happened(e)} The outcome of request {request_id} is unknown.",
        exit_code=1,
        detail=[
            "The orchestration mutation may already have taken effect; do not assume it failed,"
            " and do not start it again with a new id.",
            *steps,
        ],
        data=drop(
            requestId=request_id,
            recovery={
                "requestId": request_id,
                "queryCommand": ask,
                "retryCommand": again,
                "disposition": "outcome_unknown",
                "workerDeathInferred": False,
            },
            nextSteps=steps,
        ),
    )


def still_unknown(a: argparse.Namespace, e: NotSent, request_id: str) -> Failure:
    """--retry-request while the daemon is away: this try sent nothing, the first may have."""
    f = not_sent(e)
    again = same_command(a, request_id)
    how = "Once it answers" if e.running else "Start it with `pepo daemon start`, then"
    f.detail = [
        f"The first try of request {request_id} may have taken effect. {how} run `{again}` from"
        " this same terminal; keep the same id.",
        *_stdin_note(a),
    ]
    f.data = {
        "requestId": request_id,
        "recovery": {
            "requestId": request_id,
            "retryCommand": again,
            "disposition": "outcome_unknown",
            "workerDeathInferred": False,
        },
        "nextSteps": f.detail,
    }
    return f

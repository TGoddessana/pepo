"""Run git as a subprocess (never through a shell) and capture its output."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TIMEOUT = 60.0


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for unattended git: no credential or editor prompts, stable messages.

    orca: tmp/orca/src/main/workspace-hooks/hooks.ts:268 (promptGuardShellEnv keeps git from
    asking for credentials in unattended runs).
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env.setdefault("GIT_EDITOR", "true")
    # We match on a few stderr texts ("already exists", "is not a working tree").
    env["LC_ALL"] = "C"
    env["LANGUAGE"] = "C"
    if extra:
        env.update(extra)
    return env


@dataclass
class GitResult:
    args: list[str]
    code: int
    stdout: str
    stderr: str
    stdout_hash: str = ""
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0


class GitError(RuntimeError):
    def __init__(self, result: GitResult):
        msg = result.stderr.strip() or result.stdout.strip() or f"exit {result.code}"
        super().__init__(f"git {' '.join(result.args)}: {msg}")
        self.result = result

    @property
    def stderr(self) -> str:
        return self.result.stderr


GIT_MISSING = (
    "git is not installed, or not on the PATH of the pepo daemon. Install git ({how}), "
    "then try again. `pepo doctor` lists what pepo needs."
)


def git_missing_message() -> str:
    how = (
        "`xcode-select --install` or `brew install git`"
        if sys.platform == "darwin"
        else "for example `sudo apt install git` or `sudo dnf install git`"
    )
    return GIT_MISSING.format(how=how)


async def _spawn(argv: list[str], cwd: str | Path, env: dict[str, str] | None):
    """Start git. When there is no `git` to run, look once more with the login shell's PATH (git
    installed after the daemon started), then say so in words instead of a traceback."""
    if shutil.which("git") is None:
        from pepo.contracts.rpc import ErrorCode, RpcError
        from pepo.daemon import shell_path

        await shell_path.refresh()
        if shutil.which("git") is None:
            raise RpcError(ErrorCode.UNAVAILABLE, git_missing_message())
    return await asyncio.create_subprocess_exec(
        "git",
        *argv,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=git_env(env),
    )


async def git(
    *args: str,
    cwd: str | Path,
    check: bool = True,
    timeout: float = DEFAULT_TIMEOUT,
    env: dict[str, str] | None = None,
    stdout_limit: int | None = None,
) -> GitResult:
    """Run `git <args>` in cwd. Raises GitError on a non-zero exit when check is true."""
    argv = list(args)
    proc = await _spawn(argv, cwd, env)
    digest = hashlib.sha256()
    truncated = False

    async def prefix():
        # Drain both pipes. A change beyond the visible prefix must still invalidate notes.
        nonlocal truncated
        assert proc.stdout and stdout_limit is not None
        buf = bytearray()
        while chunk := await proc.stdout.read(65536):
            digest.update(chunk)
            remaining = stdout_limit - len(buf)
            truncated |= len(chunk) > remaining
            buf.extend(chunk[:remaining])
        return buf

    try:
        async with asyncio.timeout(timeout):
            if stdout_limit is None:
                out, err = await proc.communicate()
            else:
                assert proc.stderr
                out, err = await asyncio.gather(prefix(), proc.stderr.read())
                await proc.wait()
    except (TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        res = GitResult(argv, -1, "", f"timed out after {timeout:g}s")
        if check:
            raise GitError(res) from None
        return res
    res = GitResult(
        argv,
        proc.returncode if proc.returncode is not None else -1,
        out.decode("utf-8", "replace"),
        err.decode("utf-8", "replace"),
        digest.hexdigest() if stdout_limit is not None else "",
        truncated,
    )
    if check and not res.ok:
        raise GitError(res)
    return res

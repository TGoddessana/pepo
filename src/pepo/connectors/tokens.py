"""TokenStore backends (contracts.connectors.TokenStore).

- "file": PEPO_HOME/secrets/tokens.json, mode 0600 in a 0700 dir, replaced atomically (a temp
  file created 0600 in the same dir, fsync, rename), so a crash never leaves half a file and the
  secret is never readable by others, not even for a moment.
- "keychain" (macOS): the login keychain through `/usr/bin/security`. Writes go through
  `security -i` with the command on stdin, never in argv where `ps` would show the value.
  The service name is "pepo:" + str(PEPO_HOME), so a test home never meets the real one;
  the account is "<connector id>/<key>".

Selection: PEPO_TOKEN_STORE ("keychain" | "file"); unset: keychain on macOS when
/usr/bin/security exists, else file. Tests always run with "file" (tests/conftest.py).

Nothing here logs a value or puts one in an exception message.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pepo.contracts.connectors import ENV_TOKEN_STORE, SECRET_KEYS
from pepo.contracts.paths import PepoPaths

SECURITY_BIN = "/usr/bin/security"
TOKENS_FILE = "tokens.json"
# security(1) exits 44 when no item matches (errSecItemNotFound)
SECURITY_NOT_FOUND = 44

# runner(argv, stdin_text) -> (exit code, stdout). Tests pass a fake; the default runs security.
Runner = Callable[[list[str], str | None], tuple[int, str]]


class TokenStoreError(Exception):
    """A backend failed. The message never carries the value."""


def _all_key_names() -> list[str]:
    names: list[str] = []
    for keys in SECRET_KEYS.values():
        for k in keys:
            if k not in names:
                names.append(k)
    return names


def _check_value(value: str) -> None:
    if not isinstance(value, str) or not value:
        raise TokenStoreError("empty token")
    if any(ord(c) < 0x20 or c == "\x7f" for c in value):
        raise TokenStoreError("a token cannot contain control characters or line breaks")


# ------------------------------------------------------------------ file


class FileTokenStore:
    backend = "file"

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.path = self.dir / TOKENS_FILE

    def _read(self) -> dict[str, dict[str, str]]:
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise TokenStoreError(f"{self.path} is not valid JSON") from None
        if not isinstance(data, dict):
            return {}
        return {
            str(cid): {str(k): str(v) for k, v in keys.items()}
            for cid, keys in data.items()
            if isinstance(keys, dict)
        }

    def _write(self, data: dict[str, dict[str, str]]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".tokens-", suffix=".tmp", dir=self.dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        os.chmod(self.path, 0o600)

    def get(self, connector_id: str, key: str) -> str | None:
        return self._read().get(connector_id, {}).get(key)

    def set(self, connector_id: str, key: str, value: str) -> None:
        _check_value(value)
        data = self._read()
        data.setdefault(connector_id, {})[key] = value
        self._write(data)

    def delete(self, connector_id: str, key: str | None = None) -> None:
        data = self._read()
        if connector_id not in data:
            return
        if key is None:
            data.pop(connector_id)
        else:
            data[connector_id].pop(key, None)
            if not data[connector_id]:
                data.pop(connector_id)
        self._write(data)

    def has(self, connector_id: str, key: str) -> bool:
        return bool(self.get(connector_id, key))


# ------------------------------------------------------------------ keychain


def _run_security(argv: list[str], stdin: str | None) -> tuple[int, str]:
    proc = subprocess.run(
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.returncode, proc.stdout


def _quote(arg: str) -> str:
    """One argument on a `security -i` line. Its line parser splits on blanks and honours double
    quotes; values with a quote or a backslash are refused rather than escaped, since tokens never
    hold them and an escaping mistake would store a different secret (guessed, see report)."""
    if '"' in arg or "\\" in arg:
        raise TokenStoreError("a token cannot contain quotes or backslashes")
    return f'"{arg}"'


class KeychainTokenStore:
    backend = "keychain"

    def __init__(self, service: str, *, runner: Runner | None = None, bin: str = SECURITY_BIN):
        self.service = service
        self.runner = runner or _run_security
        self.bin = bin
        # `security` runs synchronously on the daemon's event loop (tens of ms, longer when the
        # keychain asks the user), and connectors read their token on every call; so a value is
        # read from the keychain once and kept here. set() and delete() keep it right.
        self._cache: dict[tuple[str, str], str] = {}

    @staticmethod
    def account(connector_id: str, key: str) -> str:
        return f"{connector_id}/{key}"

    def add_command(self, connector_id: str, key: str, value: str) -> tuple[list[str], str]:
        """(argv, stdin) that store a value: argv holds no secret."""
        _check_value(value)
        line = " ".join(
            [
                "add-generic-password",
                "-U",
                "-s",
                _quote(self.service),
                "-a",
                _quote(self.account(connector_id, key)),
                "-w",
                _quote(value),
            ]
        )
        return [self.bin, "-i"], line + "\n"

    def get(self, connector_id: str, key: str) -> str | None:
        cached = self._cache.get((connector_id, key))
        if cached is not None:
            return cached
        code, out = self.runner(
            [
                self.bin,
                "find-generic-password",
                "-s",
                self.service,
                "-a",
                self.account(connector_id, key),
                "-w",
            ],
            None,
        )
        if code == SECURITY_NOT_FOUND:
            return None
        if code != 0:
            raise TokenStoreError(f"keychain read failed (security exit {code})")
        value = out.rstrip("\n")
        if value:
            self._cache[(connector_id, key)] = value
        return value or None

    def set(self, connector_id: str, key: str, value: str) -> None:
        argv, stdin = self.add_command(connector_id, key, value)
        self._cache.pop((connector_id, key), None)
        code, _ = self.runner(argv, stdin)
        if code != 0:
            raise TokenStoreError(f"keychain write failed (security exit {code})")
        self._cache[(connector_id, key)] = value

    def delete(self, connector_id: str, key: str | None = None) -> None:
        keys = [key] if key is not None else _all_key_names()
        for k in keys:
            self._cache.pop((connector_id, k), None)
            code, _ = self.runner(
                [
                    self.bin,
                    "delete-generic-password",
                    "-s",
                    self.service,
                    "-a",
                    self.account(connector_id, k),
                ],
                None,
            )
            if code not in (0, SECURITY_NOT_FOUND):
                raise TokenStoreError(f"keychain delete failed (security exit {code})")

    def has(self, connector_id: str, key: str) -> bool:
        if (connector_id, key) in self._cache:
            return True
        # without -w: security prints the item's attributes, not its secret
        code, _ = self.runner(
            [
                self.bin,
                "find-generic-password",
                "-s",
                self.service,
                "-a",
                self.account(connector_id, key),
            ],
            None,
        )
        return code == 0


# ------------------------------------------------------------------ selection


def keychain_service(paths: PepoPaths) -> str:
    return "pepo:" + str(paths.home)


class UnavailableTokenStore:
    """Stands in when the chosen backend cannot run: holds nothing and refuses writes with the
    reason, so connectors report needs_token instead of the daemon failing to start."""

    backend = "unavailable"

    def __init__(self, reason: str):
        self.reason = reason

    def get(self, connector_id: str, key: str) -> str | None:
        return None

    def set(self, connector_id: str, key: str, value: str) -> None:
        raise TokenStoreError(self.reason)

    def delete(self, connector_id: str, key: str | None = None) -> None:
        return None

    def has(self, connector_id: str, key: str) -> bool:
        return False


@dataclass(frozen=True)
class Backend:
    """One way to keep tokens. `available()` says whether it can run on this system; with no
    PEPO_TOKEN_STORE, the available backend with the highest `priority` is used. A new OS store
    (Linux Secret Service, Windows Credential Manager) is one more register_backend call."""

    name: str
    make: Callable[[PepoPaths], Any]
    available: Callable[[], bool]
    priority: int = 0


BACKENDS: dict[str, Backend] = {}


def register_backend(backend: Backend) -> None:
    BACKENDS[backend.name] = backend


def _keychain_available() -> bool:
    return sys.platform == "darwin" and Path(SECURITY_BIN).exists()


def _file_available() -> bool:
    # owner-only files need POSIX modes; on Windows chmod 0600 protects nothing
    return os.name == "posix" and hasattr(os, "fchmod")


register_backend(
    Backend(
        "keychain",
        lambda paths: KeychainTokenStore(keychain_service(paths)),
        _keychain_available,
        priority=20,
    )
)
register_backend(
    Backend("file", lambda paths: FileTokenStore(paths.secrets), _file_available, priority=0)
)


def default_backend() -> str:
    """PEPO_TOKEN_STORE when set (an unknown or unavailable name is an error, never a silent
    fallback to a weaker store), else the best available backend."""
    env = os.environ.get(ENV_TOKEN_STORE, "").strip().lower()
    if env:
        b = BACKENDS.get(env)
        if b is None:
            known = ", ".join(sorted(BACKENDS))
            raise TokenStoreError(f"{ENV_TOKEN_STORE}={env!r} is not a token store ({known})")
        if not b.available():
            raise TokenStoreError(f"token store {env!r} does not work on this system")
        return env
    for b in sorted(BACKENDS.values(), key=lambda b: -b.priority):
        if b.available():
            return b.name
    raise TokenStoreError("no token store works on this system")


def make_token_store(paths: PepoPaths, backend: str | None = None) -> Any:
    name = backend or default_backend()
    b = BACKENDS.get(name)
    if b is None:
        raise TokenStoreError(f"{name!r} is not a token store")
    return b.make(paths)

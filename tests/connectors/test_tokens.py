"""TokenStore backends. The file backend for real (in tmp_path); the keychain backend only through
a fake runner: these tests never call the real `security` or touch the real keychain."""

from __future__ import annotations

import os
import stat
import sys

import pytest

from pepo.connectors.tokens import (
    SECURITY_NOT_FOUND,
    FileTokenStore,
    KeychainTokenStore,
    TokenStoreError,
    default_backend,
    keychain_service,
    make_token_store,
)
from pepo.contracts.connectors import TokenStore
from pepo.daemon.testing import temp_paths

# made-up value, split so secret scanners don't mistake the fixture for a real Slack token
SECRET = "xoxb-" + "1234567890-abcdefghijklmnop"


def test_file_store_round_trip_and_modes(tmp_path):
    store = FileTokenStore(tmp_path / "secrets")
    assert isinstance(store, TokenStore)
    assert store.get("conn_a", "bot_token") is None and not store.has("conn_a", "bot_token")
    store.set("conn_a", "bot_token", SECRET)
    store.set("conn_a", "app_token", "xapp-1-A0-zzzzzzzzzzzz")
    store.set("conn_b", "bot_token", "other")
    assert store.get("conn_a", "bot_token") == SECRET and store.has("conn_a", "app_token")
    assert stat.S_IMODE(os.stat(store.dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert [p.name for p in store.dir.iterdir()] == ["tokens.json"]  # no temp files left
    store.delete("conn_a", "app_token")
    assert not store.has("conn_a", "app_token") and store.has("conn_a", "bot_token")
    store.delete("conn_a")
    assert store.get("conn_a", "bot_token") is None
    assert store.get("conn_b", "bot_token") == "other"
    store.delete("conn_zzz")  # unknown: nothing to do


def test_file_store_refuses_odd_values(tmp_path):
    store = FileTokenStore(tmp_path / "secrets")
    with pytest.raises(TokenStoreError):
        store.set("c", "k", "")
    with pytest.raises(TokenStoreError) as e:
        store.set("c", "k", "abc\ndef")
    assert "abc" not in str(e.value)


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.items: dict[tuple[str, str], str] = {}

    def __call__(self, argv: list[str], stdin: str | None) -> tuple[int, str]:
        self.calls.append((argv, stdin))
        if argv[1] == "-i":
            # parse the one line `security -i` would read
            parts = [p.strip('"') for p in (stdin or "").strip().split(" ")]
            assert parts[0] == "add-generic-password" and "-U" in parts
            s = parts[parts.index("-s") + 1]
            a = parts[parts.index("-a") + 1]
            self.items[(s, a)] = parts[parts.index("-w") + 1]
            return 0, ""
        s = argv[argv.index("-s") + 1]
        a = argv[argv.index("-a") + 1]
        if argv[1] == "find-generic-password":
            if (s, a) not in self.items:
                return SECURITY_NOT_FOUND, ""
            return 0, (self.items[(s, a)] + "\n") if "-w" in argv else "keychain: ...\n"
        if argv[1] == "delete-generic-password":
            return (0, "") if self.items.pop((s, a), None) is not None else (SECURITY_NOT_FOUND, "")
        raise AssertionError(argv)


def test_keychain_value_goes_on_stdin_never_in_argv(tmp_path):
    runner = FakeRunner()
    paths = temp_paths(tmp_path)
    store = KeychainTokenStore(keychain_service(paths), runner=runner, bin="/usr/bin/security")
    assert isinstance(store, TokenStore)
    assert store.service == "pepo:" + str(tmp_path / "pepo-home")
    store.set("conn_a", "bot_token", SECRET)
    argv, stdin = runner.calls[0]
    assert argv == ["/usr/bin/security", "-i"]
    assert stdin == (
        f'add-generic-password -U -s "{store.service}" -a "conn_a/bot_token" -w "{SECRET}"\n'
    )
    assert store.get("conn_a", "bot_token") == SECRET
    assert store.has("conn_a", "bot_token") and not store.has("conn_a", "app_token")
    for argv, _ in runner.calls[1:]:
        assert SECRET not in " ".join(argv)
    # has() of a value not read yet asks security without -w (never prints the secret)
    assert runner.calls[-1][0][1] == "find-generic-password" and "-w" not in runner.calls[-1][0]
    store.delete("conn_a")  # every known key name; missing ones are fine
    assert store.get("conn_a", "bot_token") is None


def test_keychain_refuses_quotes_and_reports_failures_without_the_value():
    def failing(argv, stdin):
        return 1, ""

    store = KeychainTokenStore("pepo:/x", runner=failing)
    with pytest.raises(TokenStoreError):
        store.add_command("c", "k", 'has"quote')
    with pytest.raises(TokenStoreError) as e:
        store.set("c", "k", SECRET)
    assert SECRET not in str(e.value)
    with pytest.raises(TokenStoreError):
        store.get("c", "k")


def test_backend_selection(tmp_path, monkeypatch):
    paths = temp_paths(tmp_path)
    assert default_backend() == "file"  # tests/conftest.py forces it
    assert isinstance(make_token_store(paths), FileTokenStore)
    assert make_token_store(paths).path == paths.secrets / "tokens.json"
    monkeypatch.setenv("PEPO_TOKEN_STORE", "keychain")
    if sys.platform == "darwin":
        ks = make_token_store(paths)
        assert isinstance(ks, KeychainTokenStore) and ks.service == "pepo:" + str(paths.home)
    else:  # asking for the keychain where there is none is an error, not a silent fallback
        with pytest.raises(TokenStoreError, match="does not work on this system"):
            make_token_store(paths)
    monkeypatch.delenv("PEPO_TOKEN_STORE")
    import pepo.connectors.tokens as tokens_mod

    monkeypatch.setattr(tokens_mod.sys, "platform", "linux")
    assert default_backend() == "file"


def test_keychain_reads_each_value_once_not_on_every_post(tmp_path):
    """The keychain backend runs `security` synchronously on the daemon's event loop; the Slack
    connector reads its token on every post and lookup, so values are kept in memory after the
    first read (set and delete keep that copy right)."""
    runner = FakeRunner()
    store = KeychainTokenStore("pepo:/x", runner=runner)
    store.set("conn_a", "bot_token", SECRET)
    n = len(runner.calls)
    for _ in range(5):
        assert store.get("conn_a", "bot_token") == SECRET
        assert store.has("conn_a", "bot_token")
    assert len(runner.calls) == n  # set() already knows the value
    store.delete("conn_a", "bot_token")
    assert store.get("conn_a", "bot_token") is None
    store.set("conn_a", "bot_token", "xoxb-second-value-000000")
    assert store.get("conn_a", "bot_token") == "xoxb-second-value-000000"
    store.delete("conn_a")
    assert not store.has("conn_a", "bot_token")

    other = KeychainTokenStore("pepo:/x", runner=runner)  # a new daemon: reads once, then keeps it
    other_runner_calls = len(runner.calls)
    runner.items[("pepo:/x", "conn_b/bot_token")] = SECRET
    assert other.get("conn_b", "bot_token") == SECRET
    assert other.get("conn_b", "bot_token") == SECRET
    assert len(runner.calls) == other_runner_calls + 1


def test_unknown_or_unavailable_backend_is_an_error_not_a_fallback(tmp_path, monkeypatch):
    import pepo.connectors.tokens as tokens_mod

    monkeypatch.setenv("PEPO_TOKEN_STORE", "wincred")
    with pytest.raises(TokenStoreError, match="not a token store"):
        default_backend()
    monkeypatch.setitem(
        tokens_mod.BACKENDS,
        "never",
        tokens_mod.Backend("never", lambda p: None, lambda: False, priority=99),
    )
    monkeypatch.setenv("PEPO_TOKEN_STORE", "never")
    with pytest.raises(TokenStoreError, match="does not work"):
        default_backend()
    monkeypatch.delenv("PEPO_TOKEN_STORE")
    assert default_backend() != "never"  # auto skips backends that cannot run


def test_a_new_backend_is_one_registration(tmp_path, monkeypatch):
    import pepo.connectors.tokens as tokens_mod

    made = []
    monkeypatch.setitem(
        tokens_mod.BACKENDS,
        "os-store",
        tokens_mod.Backend("os-store", lambda p: made.append(p) or "store", lambda: True, 50),
    )
    monkeypatch.delenv("PEPO_TOKEN_STORE")
    assert default_backend() == "os-store"
    assert make_token_store(temp_paths(tmp_path)) == "store" and made


def test_hub_survives_a_bad_token_store_setting(tmp_path, monkeypatch):
    from pepo.connectors.tokens import UnavailableTokenStore

    store = UnavailableTokenStore("token store 'x' does not work on this system")
    assert store.get("c", "k") is None and not store.has("c", "k")
    with pytest.raises(TokenStoreError, match="does not work"):
        store.set("c", "k", "v")

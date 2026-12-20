"""service('accounts'): the accounts, the selection, and what a switch does to running agents.

Decisions (docs/11 section 4), each orca's unless said:
- An account is listed only after its sign-in finished, so an abandoned sign-in never shows
  (tmp/orca/src/main/claude-accounts/sign-in/claude-account-registration.ts:31).
- The same sign-in cannot be added twice ("This Claude account is already added.").
- Selecting an account changes what new launches get, at once. System default (no account) gives
  the agent nothing from pepo, so it runs exactly as it does outside pepo.
- A missing account folder never falls back to another account: the launch is refused
  (claude-profile-router.ts:150-157, "that would run the wrong account").
- Running terminal agents: by the setting, idle ones start again on the new account and go on
  with their conversation (`--resume`), busy ones stay and are offered (account-switch-copy.ts:
  "Idle sessions resume automatically on the new account. Busy sessions stay running with an
  option to restart."). Chats move at their next message.
- pepo's difference: a terminal has no place to type into a hidden login, so sign-in runs the
  agent's own login command in a terminal the person sees (orca's begin / finish sign-in,
  service.ts:157-171, is the same two steps).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts.ids import now_ms
from pepo.contracts.launchenv import ENV_REMOVE, merge_env, removed_names, with_removed
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.settings import read_settings

from . import homes, profile, providers
from .profile import Identity

log = logging.getLogger("pepo.accounts")

# Round 2: the providers and what each is given are in pepo.accounts.providers (Claude, Codex,
# OpenCode, Devin). orca's login commands: tmp/orca/src/main/claude-accounts/sign-in/
# claude-login-session.ts:74, codex-accounts/login/codex-login-session.ts:300,
# tmp/orca/src/cli/accounts/data-account-commands.ts:80-96
PROVIDER_NAMES = {spec.id: spec.name for spec in providers.SPECS.values()}
LOGIN_ARGS = {spec.id: list(spec.login_args) for spec in providers.SPECS.values()}
# orca CLAUDE_AUTH_ENV_VARS (runtime-auth/environment.ts:8-13): a sign-in in the environment wins
# over System default, and is taken out of a launch on a managed account
AUTH_ENV = {spec.id: spec.auth_env for spec in providers.SPECS.values()}
# orca STALE_THRESHOLD_MS (rate-limits/service/service-types.ts:138): a reading older than this
# says nothing about whether an account has room
FRESH_READING_MS = 30 * 60 * 1000
SYSTEM_DEFAULT = "System default"
NEEDS_SIGN_IN = "Sign in to this {name} account again before selecting it."
NOT_FINISHED = (
    "{name} has not finished signing in to this account yet. Finish the sign-in in the terminal,"
    " then try again."
)
FOLDER_MISSING = (
    "The selected {name} account's folder is missing. Sign in to it again or choose another"
    " account."
)
PENDING_KEEP_S = 24 * 3600  # an unfinished sign-in folder older than this is removed at start


class AccountService:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self._lock = asyncio.Lock()
        # per provider: (since ms, account id) in time order, to say which account a session
        # that started at a given time got
        self._history: dict[str, list[tuple[int, str | None]]] = {}
        for provider in c.ACCOUNT_PROVIDERS:
            account_id, at = self.selection(provider)
            self._history[provider] = [(at, account_id)]
        self._tasks: set[asyncio.Task[Any]] = set()
        from .auto_switch import AutoSwitch

        self.auto = AutoSwitch(self)

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    @property
    def paths(self) -> Any:
        return self.daemon.paths

    # ------------------------------------------------------------------ reading

    def _rows(self, provider: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM accounts WHERE provider=? ORDER BY created_at, id", (provider,)
        ).fetchall()

    def _row(self, provider: str, account_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM accounts WHERE provider=? AND id=?", (provider, account_id)
        ).fetchone()
        if row is None:
            name = PROVIDER_NAMES[provider]
            raise RpcError(ErrorCode.NOT_FOUND, f"That {name} account no longer exists.")
        return row

    def selection(self, provider: str) -> tuple[str | None, int]:
        """(selected account id or None for System default, when it was selected)."""
        row = self.conn.execute(
            "SELECT account_id, updated_at FROM account_selection WHERE provider=?", (provider,)
        ).fetchone()
        return (row["account_id"], row["updated_at"]) if row else (None, 0)

    def identity_of(self, provider: str, home: Path) -> Identity | None:
        return providers.identity(self.paths, provider, home)

    def _system_default(self, provider: str) -> c.SystemDefault:
        home = providers.default_home(self.paths, provider)
        who = providers.identity(self.paths, provider, home, own=True)
        return c.SystemDefault(
            home=str(home),
            email=who.email if who else None,
            organization=who.organization if who else None,
            plan=who.plan if who else None,
        )

    def _account(self, row: sqlite3.Row) -> c.Account:
        home = Path(row["home"])
        who = self.identity_of(row["provider"], home) if home.is_dir() else None
        email = (who.email if who else None) or row["email"]
        organization = (who.organization if who else None) or row["organization"]
        # OpenCode has no email: the integrations it is signed in to name the account
        label = (
            row["display_name"]
            or email
            or (organization if row["provider"] == "opencode" else None)
            or (who.plan if who else None)
            or f"{PROVIDER_NAMES[row['provider']]} {row['id'][:8]}"
        )
        return c.Account(
            id=row["id"],
            provider=row["provider"],
            label=label,
            display_name=row["display_name"],
            email=email,
            organization=organization,
            plan=(who.plan if who else None) or row["plan"],
            home=row["home"],
            needs_sign_in=who is None,
            created_at=row["created_at"],
            last_authenticated_at=row["last_authenticated_at"],
        )

    def label(self, provider: str, account_id: str | None) -> str | None:
        """The name to show for an account; None for an id that is gone."""
        if account_id is None:
            return SYSTEM_DEFAULT
        row = self.conn.execute(
            "SELECT * FROM accounts WHERE provider=? AND id=?", (provider, account_id)
        ).fetchone()
        return self._account(row).label if row else None

    def account_of_home(self, provider: str, config_dir: str | None) -> str | None:
        """The account whose folder this is; None for the person's own folder."""
        if not config_dir:
            return None
        real = os.path.realpath(config_dir)
        for row in self._rows(provider):
            if os.path.realpath(row["home"]) == real:
                return str(row["id"])
        return None

    def state(self) -> c.AccountsState:
        listed = []
        settings = read_settings(self.paths)
        now = now_ms()
        for provider in c.ACCOUNT_PROVIDERS:
            selected, _at = self.selection(provider)
            in_env = providers.stripped_auth_env(provider, os.environ)
            cooldowns = self.auto.cooldowns(provider)
            listed.append(
                c.ProviderAccounts(
                    provider=provider,
                    name=PROVIDER_NAMES[provider],
                    accounts=[self._account(r) for r in self.ordered(provider)],
                    active_account_id=selected,
                    system_default=self._system_default(provider),
                    # with System default the variable is what the agent uses; on a managed
                    # account pepo takes it out of the launch, so it no longer overrides
                    env_overrides=in_env if selected is None else [],
                    stripped_env=in_env if selected is not None else [],
                    paused=list(settings.paused_accounts.get(provider, [])),
                    cooling_down={k: v for k, v in cooldowns.items() if v > now},
                )
            )
        return c.AccountsState(
            providers=listed,
            switch_policy=settings.account_switch_running_sessions,
            automatic_switching=settings.automatic_account_switching,
            local_sign_ins=[c.LocalSignIn(**vars(s)) for s in providers.local_sign_ins(self.paths)],
            last_automatic_switch=self.auto.last,
        )

    def ordered(self, provider: str) -> list[sqlite3.Row]:
        """The accounts in the person's order (orca providerAccountOrder), then the rest by age."""
        rows = self._rows(provider)
        order = read_settings(self.paths).provider_account_order.get(provider, [])
        rank = {account_id: i for i, account_id in enumerate(order)}
        return sorted(rows, key=lambda r: (rank.get(r["id"], len(rank)), r["created_at"], r["id"]))

    def _changed(self, provider: str) -> None:
        self.daemon.publish("accounts.changed", c.AccountsChangedEvent(provider=provider))

    # ------------------------------------------------------------------ folders

    def _prepare(self, provider: str, home: Path) -> None:
        root = self.paths.accounts
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        providers.prepare(self.paths, provider, home)

    def _pending_home(self, provider: str, account_id: str) -> Path:
        """The folder a sign-in that is not saved yet uses; an id that is not one of pepo's own
        (letters, digits, - and _) is refused before it can name a path."""
        try:
            return homes.account_home(self.paths, provider, account_id)
        except ValueError:
            raise RpcError(ErrorCode.INVALID_PARAMS, "that is not an account id") from None

    def _remove_folder(self, provider: str, home: Path) -> None:
        expected = homes.account_root(self.paths, provider)
        # only ever a folder pepo made, by its place: accounts/<provider>/<id>/home
        if home.name != "home" or home.parent.parent != expected:
            raise RpcError(ErrorCode.BAD_STATE, "that folder is not one of pepo's account folders")
        if provider == "claude":
            with contextlib.suppress(Exception):
                profile.delete_claude_keychain_items(home, self.paths.agent_home)
        if home.parent.exists():
            profile.remove_account_folder(home)

    def cleanup_pending(self) -> None:
        """Folders of sign-ins nobody finished (no accounts row), a day old or more."""
        known = {r["home"] for r in self.conn.execute("SELECT home FROM accounts")}
        cutoff = time.time() - PENDING_KEEP_S
        for provider in c.ACCOUNT_PROVIDERS:
            for home in homes.account_homes(self.paths, provider):
                try:
                    old = home.stat().st_mtime < cutoff
                except OSError:
                    continue
                if str(home) not in known and old:
                    with contextlib.suppress(Exception):
                        self._remove_folder(provider, home)

    # ------------------------------------------------------------------ sign-in

    def _command(self, provider: str) -> str:
        """The agent's command, as Settings > Agents has it."""
        override = read_settings(self.paths).agent_cmd_overrides.get(provider)
        return (override or "").strip() or provider

    async def begin(self, provider: str, account_id: str | None = None) -> c.AccountSignIn:
        async with self._lock:
            if account_id is not None:
                home = Path(self._row(provider, account_id)["home"])
            else:
                account_id = str(uuid.uuid4())
                home = self._pending_home(provider, account_id)
            try:
                await asyncio.to_thread(self._prepare, provider, home)
            except (OSError, ValueError) as e:
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"The {PROVIDER_NAMES[provider]} account could not be set up: {e}",
                ) from None
            return c.AccountSignIn(
                provider=provider,
                account_id=account_id,
                home=str(home),
                argv=[self._command(provider), *LOGIN_ARGS[provider]],
                env=providers.SPECS[provider].env_of(home),
            )

    async def finish(self, provider: str, account_id: str) -> c.AccountsState:
        name = PROVIDER_NAMES[provider]
        async with self._lock:
            saved = self.conn.execute(
                "SELECT * FROM accounts WHERE provider=? AND id=?", (provider, account_id)
            ).fetchone()
            home = Path(saved["home"]) if saved else self._pending_home(provider, account_id)
            if not home.is_dir():
                raise RpcError(ErrorCode.NOT_FOUND, "That sign-in was cancelled. Start it again.")
            who = await asyncio.to_thread(self.identity_of, provider, home)
            if who is None:
                raise RpcError(ErrorCode.BAD_STATE, NOT_FINISHED.format(name=name))
            before = (
                Identity(saved["email"], saved["organization"], saved["organization_id"])
                if saved
                else None
            )
            for other in self._rows(provider):
                if other["id"] == account_id or not who.email:
                    continue
                theirs = Identity(other["email"], other["organization"], other["organization_id"])
                if who.same_login(theirs) and not (before and before.same_login(who)):
                    if not saved:
                        await asyncio.to_thread(self._remove_folder, provider, home)
                    raise RpcError(ErrorCode.CONFLICT, f"This {name} account is already added.")
            at = now_ms()
            with self.daemon.store.tx() as conn:
                conn.execute(
                    "INSERT INTO accounts(id, provider, email, organization, organization_id, plan,"
                    " home, created_at, updated_at, last_authenticated_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(id) DO UPDATE SET email=excluded.email,"
                    " organization=excluded.organization, organization_id=excluded.organization_id,"
                    " plan=excluded.plan, updated_at=excluded.updated_at,"
                    " last_authenticated_at=excluded.last_authenticated_at",
                    (
                        account_id,
                        provider,
                        who.email,
                        who.organization,
                        who.organization_id,
                        who.plan,
                        str(home),
                        at,
                        at,
                        at,
                    ),
                )
            # the shared settings merge into the state file the login just made
            with contextlib.suppress(OSError, ValueError):
                await asyncio.to_thread(self._prepare, provider, home)
        self._changed(provider)
        return self.state()

    async def cancel(self, provider: str, account_id: str) -> None:
        """An unfinished sign-in's folder goes; a saved account stays as it was."""
        async with self._lock:
            saved = self.conn.execute(
                "SELECT 1 FROM accounts WHERE provider=? AND id=?", (provider, account_id)
            ).fetchone()
            if saved:
                return
            home = self._pending_home(provider, account_id)
            if home.parent.exists():
                await asyncio.to_thread(self._remove_folder, provider, home)

    # ------------------------------------------------------------------ changes

    def rename(self, provider: str, account_id: str, name: str | None) -> c.AccountsState:
        self._row(provider, account_id)
        clean = " ".join((name or "").split())[:80] or None
        self.conn.execute(
            "UPDATE accounts SET display_name=?, updated_at=? WHERE id=?",
            (clean, now_ms(), account_id),
        )
        self._changed(provider)
        return self.state()

    def _select(self, provider: str, account_id: str | None) -> None:
        at = now_ms()
        self.conn.execute(
            "INSERT INTO account_selection(provider, account_id, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(provider) DO UPDATE SET account_id=excluded.account_id,"
            " updated_at=excluded.updated_at",
            (provider, account_id, at),
        )
        self._history[provider].append((at, account_id))
        del self._history[provider][:-200]

    async def select(
        self, provider: str, account_id: str | None, running: str = "policy"
    ) -> c.AccountSwitchResult:
        name = PROVIDER_NAMES[provider]
        async with self._lock:
            if account_id is not None:
                account = self._account(self._row(provider, account_id))
                if account.needs_sign_in:
                    raise RpcError(ErrorCode.BAD_STATE, NEEDS_SIGN_IN.format(name=name))
            previous, _at = self.selection(provider)
            if previous != account_id:
                self._select(provider, account_id)
        self._changed(provider)
        moved_chats = self._move_chats(provider) if previous != account_id else 0
        policy = running
        if policy == "policy":
            # orca's values: ask = restart idle sessions, restart = always, keep = never
            setting = read_settings(self.paths).account_switch_running_sessions
            policy = {"ask": "idle", "restart": "restart", "keep": "keep"}[setting]
        result = await self._restart(
            provider, None, busy_too=policy == "restart", none=policy == "keep"
        )
        result.moved_chats = moved_chats
        return result

    async def remove(self, provider: str, account_id: str) -> c.AccountsState:
        async with self._lock:
            row = self._row(provider, account_id)
            selected, _at = self.selection(provider)
            if selected == account_id:
                self._select(provider, None)
            try:
                await asyncio.to_thread(self._remove_folder, provider, Path(row["home"]))
            except OSError as e:
                log.warning("could not delete an account folder: %s", e)
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"pepo couldn't delete this {PROVIDER_NAMES[provider]} account's folder. Quit"
                    f" any {PROVIDER_NAMES[provider]} running in this account, then remove it again.",
                ) from None
            with self.daemon.store.tx() as conn:
                conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
                conn.execute(
                    "DELETE FROM usage_limits WHERE provider=? AND account_key=?",
                    (provider, account_id),
                )
        if selected == account_id:
            self._move_chats(provider)
        self._changed(provider)
        return self.state()

    # ------------------------------------------------------------------ launches

    def launch_env(self, agent: str) -> dict[str, str]:
        """What a new launch of `agent` gets for the selected account: nothing for System default
        or an agent without accounts. On a managed account the sign-in variables of pepo's own
        environment (ANTHROPIC_API_KEY and the like) are left out of the launch, because the
        agent would use them before the account (orca stripAuthEnv, runtime-auth/environment.ts:
        36-51). They travel as the launch environment's remove list (pepo.contracts.launchenv):
        a terminal and a Codex or ACP process start without them, and the Claude Agent SDK, which
        can only add to the inherited environment, gets them blank."""
        provider = providers.PROVIDER_OF_AGENT.get(agent)
        if provider is None:
            return {}
        account_id, _at = self.selection(provider)
        if account_id is None:
            return {}
        row = self.conn.execute("SELECT home FROM accounts WHERE id=?", (account_id,)).fetchone()
        home = Path(row["home"]) if row else None
        name = PROVIDER_NAMES[provider]
        if home is None or not home.is_dir():
            raise RpcError(ErrorCode.BAD_STATE, FOLDER_MISSING.format(name=name))
        try:
            self._prepare(provider, home)  # keep shared settings and history links current
        except (OSError, ValueError) as e:
            log.warning("account folder refresh failed: %s", e)
        env = dict(providers.SPECS[provider].env_of(home))
        env[homes.ENV_ACCOUNT] = f"{provider}:{account_id}"
        return with_removed(env, providers.stripped_auth_env(provider, os.environ))

    def env_remove(self, agent: str) -> list[str]:
        """The variables a launch of `agent` must not inherit from pepo's environment, by name
        (what launch_env puts on the remove list)."""
        provider = providers.PROVIDER_OF_AGENT.get(agent)
        if provider is None or self.selection(provider)[0] is None:
            return []
        return providers.stripped_auth_env(provider, os.environ)

    # ------------------------------------------------------------------ which session is where

    def _account_at(self, provider: str, at: int) -> str | None:
        current: str | None = self._history[provider][0][1]
        for since, account_id in self._history[provider]:
            if since <= at:
                current = account_id
        return current

    def on_agent_status(self, topic: str, data: dict[str, Any]) -> None:
        """The first news of a session records the account it started with."""
        agent = data.get("agent") or {}
        sid, provider = agent.get("id"), providers.PROVIDER_OF_AGENT.get(agent.get("agent"))
        if not sid or provider is None:
            return
        if self.conn.execute(
            "SELECT 1 FROM account_sessions WHERE agent_session_id=?", (sid,)
        ).fetchone():
            return
        account_id: str | None
        marker = self._chat_marker(agent.get("chat_session_id"))
        if marker is not None:
            account_id = marker[1]
        else:
            account_id = self._account_at(provider, int(agent.get("created_at") or now_ms()))
        self.conn.execute(
            "INSERT OR IGNORE INTO account_sessions(agent_session_id, provider, account_id,"
            " bound_at) VALUES (?,?,?,?)",
            (sid, provider, account_id, now_ms()),
        )

    def _chat_marker(self, chat_id: str | None) -> tuple[str, str | None] | None:
        """(provider, account id) a chat's saved environment names; None when it has no chat."""
        if not chat_id:
            return None
        try:
            row = self.conn.execute(
                "SELECT env FROM chat_sessions WHERE id=?", (chat_id,)
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        try:
            env = json.loads(row["env"] or "{}")
        except ValueError:
            env = {}
        marker = env.get(homes.ENV_ACCOUNT) if isinstance(env, dict) else None
        if isinstance(marker, str) and ":" in marker:
            provider, account_id = marker.split(":", 1)
            return provider, account_id
        return "", None

    def _move_chats(self, provider: str) -> int:
        """Chats keep the environment they started with for later resumes: point it at the new
        selection and let each idle chat's process go, so its next message starts on the new
        account with the same conversation (history is shared between account folders)."""
        try:
            env_now = self.launch_env(provider)
        except RpcError:
            return 0
        spec = providers.SPECS[provider]
        auth_names = (*spec.auth_env, "ANTHROPIC_CUSTOM_HEADERS")
        keys = (*spec.env_keys, homes.ENV_ACCOUNT, *spec.auth_env)
        own_key = spec.env_keys[0]
        moved: list[str] = []
        try:
            marks = ",".join("?" for _ in spec.agents)
            rows = self.conn.execute(
                f"SELECT id, env FROM chat_sessions WHERE agent IN ({marks})", spec.agents
            ).fetchall()
        except sqlite3.Error:
            return 0
        with self.daemon.store.tx() as conn:
            for row in rows:
                try:
                    env = json.loads(row["env"] or "{}")
                except ValueError:
                    continue
                if not isinstance(env, dict):
                    continue
                # a folder the person set for that chat themselves is not pepo's to change
                if env.get(own_key) and not env.get(homes.ENV_ACCOUNT):
                    continue
                # the old account's folder and remove list go, the rest of the chat's own
                # environment (and anything it asked to be left out itself) stays
                left_out = [n for n in removed_names(env) if n not in auth_names]
                new = {k: v for k, v in env.items() if k not in keys and k != ENV_REMOVE}
                new = merge_env(with_removed(new, left_out), env_now)
                if new != env:
                    conn.execute(
                        "UPDATE chat_sessions SET env=? WHERE id=?",
                        (json.dumps(new, ensure_ascii=False), row["id"]),
                    )
                    moved.append(row["id"])
        if moved and self.daemon.has_service("chat"):
            chat = self.daemon.service("chat")
            release = getattr(chat, "release", None)
            if release is not None:
                for chat_id in moved:
                    task = asyncio.get_running_loop().create_task(release(chat_id))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        account_id, _at = self.selection(provider)
        with self.daemon.store.tx() as conn:
            conn.execute(
                "UPDATE account_sessions SET account_id=? WHERE provider=? AND agent_session_id IN"
                " (SELECT id FROM agent_sessions WHERE mode='chat' AND ended_at IS NULL)",
                (account_id, provider),
            )
        return len(moved)

    def other_sessions(self, provider: str) -> list[c.AccountSession]:
        """Running terminal agents that are not on the selected account."""
        selected, _at = self.selection(provider)
        # the catalog's resume words (docs/10 section 3): Claude by --resume, and a Codex terminal
        # by `resume <id>` once its status hooks have reported the conversation id
        from pepo.agents.catalog import can_resume

        agents = providers.SPECS[provider].agents
        marks = ",".join("?" for _ in agents)
        out: list[c.AccountSession] = []
        for row in self.conn.execute(
            "SELECT s.*, b.account_id AS bound, b.agent_session_id AS known FROM agent_sessions s"
            " LEFT JOIN account_sessions b ON b.agent_session_id = s.id"
            f" WHERE s.agent IN ({marks}) AND s.mode='terminal' AND s.ended_at IS NULL"
            " ORDER BY s.created_at",
            agents,
        ):
            if row["known"] is not None and row["bound"] == selected:
                continue
            reason: str | None = None
            if row["known"] is None:
                reason = "unknown-account"
            elif row["parent_session_id"] and not self._worker_can_move(row["id"]):
                # an orchestration worker pepo cannot reopen in place: its coordinator follows
                # it by its id
                reason = "worker"
            elif not can_resume(row["agent"]) or not self.resume_of(row):
                reason = "no-session"
            label = self.label(provider, row["bound"]) if row["known"] is not None else None
            out.append(
                c.AccountSession(
                    agent_session_id=row["id"],
                    worktree_id=row["worktree_id"],
                    title=(row["last_text"] or row["prompt"] or PROVIDER_NAMES[provider])[:80],
                    account_id=row["bound"],
                    account_label=label or "",
                    busy=row["state"] != "done",
                    can_restart=reason is None,
                    reason=reason,
                )
            )
        return out

    async def _restart(
        self, provider: str, ids: list[str] | None, *, busy_too: bool, none: bool = False
    ) -> c.AccountSwitchResult:
        selected, _at = self.selection(provider)
        restarted: list[str] = []
        held: list[c.AccountSession] = []
        agents = self.daemon.service("agents") if self.daemon.has_service("agents") else None
        for session in self.other_sessions(provider):
            wanted = ids is None or session.agent_session_id in ids
            movable = session.can_restart and (busy_too or not session.busy)
            if none or not wanted or not movable or agents is None:
                held.append(session)
                continue
            row = self.conn.execute(
                "SELECT * FROM agent_sessions WHERE id=?", (session.agent_session_id,)
            ).fetchone()
            try:
                if row["parent_session_id"]:
                    fresh = await self._move_worker(row["id"])
                    if fresh is None:
                        raise RuntimeError("its conversation could not be reopened")
                else:
                    conversation = self.resume_of(row)
                    await agents.stop(session.agent_session_id)
                    fresh = await agents.launch(
                        worktree_id=row["worktree_id"],
                        agent=row["agent"],
                        prompt=None,
                        resume=conversation,
                        permission_mode=None,
                    )
                restarted.append(fresh.id)
            except Exception as e:  # one session's failure must not stop the others
                log.warning(
                    "could not restart %s on the new account: %s", session.agent_session_id, e
                )
                held.append(session.model_copy(update={"can_restart": False, "reason": "failed"}))
        return c.AccountSwitchResult(
            state=self.state(),
            provider=provider,
            account_id=selected,
            account_label=self.label(provider, selected) or SYSTEM_DEFAULT,
            restarted=restarted,
            held=held,
        )

    async def restart_sessions(self, provider: str, ids: list[str] | None) -> c.AccountSwitchResult:
        return await self._restart(provider, ids, busy_too=True)

    # ------------------------------------------------------------------ automatic switching

    def set_automatic(
        self,
        enabled: bool | None,
        provider: str | None,
        order: list[str] | None,
        paused: list[str] | None,
    ) -> c.AccountsState:
        """orca's "Switch accounts automatically", the order accounts are tried in and the
        accounts left out. Ids that are not accounts of the provider are dropped."""
        from pepo.contracts import rpc
        from pepo.settings import update_settings

        settings = read_settings(self.paths)
        changes: dict[str, Any] = {}
        if enabled is not None:
            changes["automatic_account_switching"] = enabled
        if order is not None or paused is not None:
            if provider is None:
                raise RpcError(ErrorCode.INVALID_PARAMS, "name the provider of these accounts")
            known = [r["id"] for r in self._rows(provider)]
            if order is not None:
                kept = list(dict.fromkeys(a for a in order if a in known))
                changes["provider_account_order"] = {
                    **settings.provider_account_order,
                    provider: kept + [a for a in known if a not in kept],
                }
            if paused is not None:
                changes["paused_accounts"] = {
                    **settings.paused_accounts,
                    provider: [a for a in known if a in set(paused)],
                }
        if changes:
            try:
                update_settings(self.paths, changes)
            except (OSError, ValueError) as e:
                raise RpcError(ErrorCode.BAD_STATE, f"settings.json was not changed: {e}") from None
            self.daemon.publish(
                "settings.changed",
                rpc.SettingsChangedEvent(
                    settings=read_settings(self.paths), changed=sorted(changes)
                ),
            )
            for name in c.ACCOUNT_PROVIDERS if provider is None else (provider,):
                self._changed(name)
        return self.state()

    # ------------------------------------------------------------------ conversations, workers

    def resume_of(self, row: sqlite3.Row) -> str | None:
        """What `resume=` must be to reopen this terminal agent: the catalog's rule (an id for
        most agents, the session file for the ones that resume by path;
        pepo.agents.catalog.resume_target, orca agent-resume-argv.ts:46-68)."""
        from pepo.agents.catalog import resume_target

        path = row["transcript_path"] if "transcript_path" in row.keys() else None
        return resume_target(row["agent"], self.conversation_of(row), path)

    def conversation_of(self, row: sqlite3.Row) -> str | None:
        """The conversation a running terminal agent is in. Claude is started with its id; a
        Codex terminal reports it through its status hooks, and until then it is found in Codex's
        own records: the one rollout that began in this agent's folder after the agent started
        (two candidates are no answer)."""
        if row["provider_session_id"]:
            return str(row["provider_session_id"])
        if row["agent"] != "codex":
            return None
        return self._codex_conversation(row)

    def _codex_conversation(self, row: sqlite3.Row) -> str | None:
        from pepo.sessions.transcripts import _lines
        from pepo.usage import scanner
        from pepo.usage.records import parse_time

        wt = self.conn.execute(
            "SELECT path FROM worktrees WHERE id=?", (row["worktree_id"],)
        ).fetchone()
        if wt is None:
            return None
        cwd = os.path.realpath(wt["path"])
        started = int(row["created_at"] or 0)
        folders = [
            providers.default_home(self.paths, "codex"),
            *homes.account_homes(self.paths, "codex"),
        ]
        found: set[str] = set()
        for path in scanner.codex_files(folders):
            try:
                if os.stat(path).st_mtime * 1000 < started - 5000:
                    continue
            except OSError:
                continue
            for rec in _lines(path):
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                if rec.get("type") == "session_meta":
                    at = parse_time(payload.get("timestamp")) or parse_time(rec.get("timestamp"))
                    where = payload.get("cwd")
                    if (
                        isinstance(where, str)
                        and os.path.realpath(where) == cwd
                        and at is not None
                        and at >= started - 5000
                        and isinstance(payload.get("id"), str)
                    ):
                        found.add(payload["id"])
                break  # session_meta is the first record
        return found.pop() if len(found) == 1 else None

    def _orchestration(self) -> Any | None:
        if not self.daemon.has_service("orchestration"):
            return None
        return self.daemon.service("orchestration")

    def _worker_can_move(self, agent_session_id: str) -> bool:
        orch = self._orchestration()
        if orch is None:
            return False
        from pepo.orchestration.account_move import can_move

        try:
            return can_move(orch, agent_session_id)
        except Exception:
            log.exception("could not tell whether a worker can move accounts")
            return False

    async def _move_worker(self, agent_session_id: str) -> Any | None:
        orch = self._orchestration()
        if orch is None:
            return None
        from pepo.orchestration.account_move import move

        return await move(orch, agent_session_id)

    def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()


def account_env(
    daemon: DaemonContext, agent: str, extra_env: dict[str, str] | None
) -> dict[str, str] | None:
    """The one call pepo.agents makes before a launch: `extra_env` plus the selected account's
    folder for this agent. Without service('accounts') it returns `extra_env` as it came. A folder
    the caller set itself is kept."""
    if not daemon.has_service("accounts"):
        return extra_env
    env = dict(extra_env or {})
    provider = providers.PROVIDER_OF_AGENT.get(agent)
    if provider is not None and providers.SPECS[provider].env_keys[0] in env:
        return env
    # merged, not updated: the account's remove list joins the caller's (launchenv.merge_env)
    env = merge_env(env, daemon.service("accounts").launch_env(agent))
    return env or extra_env

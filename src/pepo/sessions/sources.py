"""Where every agent keeps its past sessions, and which parser reads them: the table behind
Agent Session History for the 26 agents orca reads (tmp/orca/src/shared/ai-vault/contracts/
ai-vault-types.ts:6-33).

One entry per agent, ported from orca's source table (tmp/orca/src/main/ai-vault/discovery/
session-scanner-agent-sources.ts:91-296) and the scanners with their own discovery (OpenCode,
ZCode, Hermes, Devin's database, Antigravity). orca paths below are under
tmp/orca/src/main/ai-vault/ unless they start with src/.

An agent's folder is the person's home, or the folder the agent's own variable names
(COPILOT_HOME, GROK_HOME, KIRO_HOME ...), exactly as orca resolves them. With PEPO_AGENT_HOME set
every folder is below it and the variables are not followed (pepo.accounts.homes), so a test
never reaches a real folder.

A session is one Candidate: its path (a real file, or "<database>#<id>" for a database row) with
a size and time that change whenever the session or a file its row is built from changes.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pepo.accounts import homes
from pepo.contracts.paths import PepoPaths
from pepo.usage import scanner as usage_scanner

from . import more_transcripts as mt
from . import sqlite_transcripts as sq
from .transcripts import Transcript, parse_claude, parse_codex

# orca AI_VAULT_AGENT_LABELS (src/shared/ai-vault/contracts/ai-vault-types.ts:66-93), same order
LABELS: dict[str, str] = {
    "claude": "Claude",
    "codebuddy": "CodeBuddy",
    "qoder": "Qoder",
    "codex": "Codex",
    "hermes": "Hermes",
    "pi": "Pi",
    "omp": "OMP",
    "prime-agent": "Prime Agent",
    "cursor": "Cursor",
    "gemini": "Gemini",
    "antigravity": "Antigravity",
    "rovo": "Rovo Dev",
    "copilot": "GitHub Copilot",
    "opencode": "OpenCode",
    "opencode2": "OpenCode 2",
    "zcode": "ZCode",
    "grok": "Grok",
    "openclaw": "OpenClaw",
    "devin": "Devin",
    "droid": "Droid",
    "cline": "Cline",
    "kimi": "Kimi",
    "muse": "Muse",
    "jcode": "Jcode",
    "kiro": "Kiro",
    "dsh": "DeepSeek Harness",
}
AGENTS: tuple[str, ...] = tuple(LABELS)

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
KIRO_V2_FILE = re.compile(rf"^{UUID}\.json$", re.I)
KIRO_V3_DIR = re.compile(rf"^sess_{UUID}$", re.I)
UUID_DIR = re.compile(rf"^{UUID}$", re.I)
# scanners/omp/session-scanner-omp-subagent-transcripts.ts:13-19: a task's artifact folder
OMP_ARTIFACT_DIR = re.compile(
    rf"^\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-\d{{3}}Z_{UUID}$", re.I
)
OMP_PROFILE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
HERMES_PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
OPENCODE_V2_ONLY = re.compile(r"^opencode-(?:next|local)\.db$", re.I)
SUBAGENTS = "subagents"


@dataclass(frozen=True)
class Candidate:
    path: str
    mtime_ns: int
    size: int


@dataclass(frozen=True)
class Ctx:
    """What discovery may look at: the home folder, the variables that may move an agent's
    folder (none under PEPO_AGENT_HOME), and the Claude and Codex homes (accounts included)."""

    home: Path
    env: Mapping[str, str]
    claude_homes: tuple[Path, ...] = ()
    codex_homes: tuple[Path, ...] = ()
    # the private data folders of OpenCode and Devin accounts (orca opencodeAccountDataDirs,
    # devinAccountCliDirs: an account's sessions are invisible to the default lookup)
    opencode_account_data: tuple[Path, ...] = ()
    devin_account_data: tuple[Path, ...] = ()
    # the Cursor ACP chats pepo's own chats own, as (Cursor config folder, session id): only
    # these are listed, by path, with no walk (orca cursorAcpDiscoveries,
    # scanners/cursor/session-scanner-cursor-acp-sessions.ts:38-74)
    cursor_acp_sessions: tuple[tuple[Path, str], ...] = ()

    @classmethod
    def of(cls, paths: PepoPaths) -> Ctx:
        return cls(
            home=paths.agent_home,
            env=dict(homes.agent_env()),
            claude_homes=(homes.claude_home(paths), *homes.account_homes(paths, "claude")),
            codex_homes=(homes.codex_home(paths), *homes.account_homes(paths, "codex")),
            opencode_account_data=tuple(h / "data" for h in homes.account_homes(paths, "opencode")),
            devin_account_data=tuple(h / "data" for h in homes.account_homes(paths, "devin")),
        )

    def dir(self, var: str, *default: str) -> Path:
        """The folder `var` names when it is an absolute path, else home/<default...> (orca
        resolveAbsoluteDirOverride)."""
        value = (self.env.get(var) or "").strip()
        if value and os.path.isabs(os.path.expanduser(value)):
            return Path(os.path.expanduser(value))
        return self.home.joinpath(*default)

    @property
    def data_home(self) -> Path:
        return self.dir("XDG_DATA_HOME", ".local", "share")


# ------------------------------------------------------------------ walking


def _stat(path: str, *sidecars: str | None) -> Candidate | None:
    """The file with every sidecar folded in: a rewritten meta.json or a new transcript line must
    read as a change of the session (orca contentDependencyPath)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    mtime, size = st.st_mtime_ns, st.st_size
    for extra in sidecars:
        if not extra:
            continue
        try:
            es = os.stat(extra)
        except OSError:
            continue
        mtime, size = max(mtime, es.st_mtime_ns), size + es.st_size
    return Candidate(path, mtime, size)


def walk(
    roots: Iterable[Path],
    extensions: tuple[str, ...],
    *,
    file_ok: Callable[[str], bool] | None = None,
    dir_ok: Callable[[str, int], bool] | None = None,
    max_depth: int = 12,
) -> list[str]:
    """Files below `roots` by orca's rules: `dir_ok(name, depth)` says whether to enter a folder
    (depth 0 is a child of the root), `file_ok(path)` whether a file is a session. Links to
    folders are not followed, and a root reached twice (an account's linked history) counts once."""
    out: list[str] = []
    for root in usage_scanner.unique_dirs(list(roots)):
        stack: list[tuple[str, int]] = [(str(root), 0)]
        while stack:
            folder, depth = stack.pop()
            try:
                entries = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if depth < max_depth and (dir_ok is None or dir_ok(entry.name, depth)):
                            stack.append((entry.path, depth + 1))
                    elif entry.name.lower().endswith(extensions) and entry.is_file():
                        if file_ok is None or file_ok(entry.path):
                            out.append(entry.path)
                except OSError:
                    continue
    return sorted(out)


def _plain(paths: Iterable[str]) -> list[Candidate]:
    return [c for c in (_stat(p) for p in paths) if c is not None]


def _segments(path: str) -> list[str]:
    return [s for s in path.split(os.sep) if s]


# ------------------------------------------------------------------ per agent


def _claude(ctx: Ctx) -> list[Candidate]:
    # top-level transcripts only: <session>/subagents/ is read under its parent
    # (scanners/claude/session-scanner-subagent-transcripts.ts, listed on demand)
    return _plain(
        walk([h / "projects" for h in ctx.claude_homes], (".jsonl",), dir_ok=lambda _n, d: d == 0)
    )


def _codex(ctx: Ctx) -> list[Candidate]:
    roots = [h / sub for h in ctx.codex_homes for sub in ("sessions", "archived_sessions")]

    def ok(path: str) -> bool:
        name = os.path.basename(path)
        return name.startswith("rollout-") and name.endswith((".jsonl", ".jsonl.zst"))

    return _plain(walk(roots, (".jsonl", ".zst"), file_ok=ok))


def _no_subagents(name: str, _depth: int) -> bool:
    return name != SUBAGENTS


def _qoder(ctx: Ctx) -> list[Candidate]:
    return _plain(walk([ctx.home / ".qoder" / "projects"], (".jsonl",), dir_ok=_no_subagents))


def _codebuddy(ctx: Ctx) -> list[Candidate]:
    return _plain(walk([ctx.home / ".codebuddy" / "projects"], (".jsonl",), dir_ok=_no_subagents))


def _gemini(ctx: Ctx) -> list[Candidate]:
    # <project>/chats/<file>: a project's logs and checkpoints are not sessions
    return _plain(
        walk(
            [ctx.home / ".gemini" / "tmp"],
            (".json", ".jsonl"),
            dir_ok=lambda name, depth: depth == 0 or (depth == 1 and name == "chats"),
            file_ok=lambda p: os.path.basename(os.path.dirname(p)) == "chats",
        )
    )


def _copilot(ctx: Ctx) -> list[Candidate]:
    return _plain(walk([ctx.dir("COPILOT_HOME", ".copilot") / "session-state"], (".jsonl",)))


def _cursor(ctx: Ctx) -> list[Candidate]:
    files = walk(
        [ctx.home / ".cursor" / "projects"],
        (".jsonl",),
        file_ok=lambda p: "agent-transcripts" in _segments(p),
    )
    metas = mt.cursor_meta_index(str(ctx.home / ".cursor" / "chats"))
    out = []
    for path in files:
        chat_id = os.path.basename(os.path.dirname(path))
        out.append(_stat(path, metas.get(chat_id)))
    # `cursor-agent acp` keeps each chat in <config dir>/acp-sessions/<id>/: store.db (the
    # conversation; its mtime is the last activity) and meta.json (cwd, title), the row's only
    # source (session-scanner-cursor-acp-sessions.ts:31-36, 99-106)
    seen: set[str] = set()
    for config_dir, session_id in ctx.cursor_acp_sessions:
        if not SAFE_SESSION_ID.fullmatch(session_id):
            continue
        store = str(config_dir / CURSOR_ACP_DIR / session_id / "store.db")
        if store in seen or not os.path.isfile(store):
            continue
        seen.add(store)
        out.append(_stat(store, mt.cursor_acp_meta_path(store)))
    return [c for c in out if c is not None]


CURSOR_ACP_DIR = "acp-sessions"
SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


def cursor_config_dir(ctx: Ctx, chat_env: Mapping[str, str] | None = None) -> Path:
    """Where `cursor-agent` keeps its files for a chat: the folder the chat was started with
    (CURSOR_CONFIG_DIR, when absolute), else <home>/.cursor."""
    value = ((chat_env or {}).get("CURSOR_CONFIG_DIR") or "").strip()
    if value and os.path.isabs(os.path.expanduser(value)):
        return Path(os.path.expanduser(value))
    return ctx.dir("CURSOR_CONFIG_DIR", ".cursor")


def grok_home(ctx: Ctx) -> Path:
    return ctx.dir("GROK_HOME", ".grok")


def _grok(ctx: Ctx) -> list[Candidate]:
    """scanners/grok/session-scanner-grok-sources.ts:16-44: the legacy CLI's summaries and both
    agent-host transcript stores (the desktop daemon ignores GROK_HOME)."""
    home = grok_home(ctx)
    roots = [
        home / "sessions",
        home / "agent-host" / "projects",
        ctx.home / ".grok" / "agent-host-daemon" / "projects",
    ]

    def in_host_store(path: str) -> bool:
        parts = [s.lower() for s in _segments(path)]
        return any(
            s in ("agent-host", "agent-host-daemon") and parts[i + 1 : i + 2] == ["projects"]
            for i, s in enumerate(parts)
        )

    def ok(path: str) -> bool:
        if mt.grok_host_meta_path(path) is not None:
            return True
        return os.path.basename(path) == "summary.json" and not in_host_store(path)

    out = []
    for path in walk(roots, (".json", ".jsonl"), file_ok=ok, dir_ok=lambda _n, d: d <= 2):
        if path.endswith(".jsonl"):
            out.append(_stat(path, mt.grok_host_meta_path(path)))
        else:
            out.append(_stat(path, os.path.join(os.path.dirname(path), "chat_history.jsonl")))
    return [c for c in out if c is not None]


def devin_cli_dir(ctx: Ctx) -> Path:
    """scanners/devin/session-scanner-devin-sources.ts:11-18."""
    value = (ctx.env.get("DEVIN_HOME") or "").strip()
    if value and os.path.isabs(value):
        return Path(value)
    return ctx.data_home / "devin" / "cli"


def devin_cli_dirs(ctx: Ctx) -> list[Path]:
    return [devin_cli_dir(ctx), *(d / "devin" / "cli" for d in ctx.devin_account_data)]


def _devin(ctx: Ctx) -> list[Candidate]:
    """Transcript documents, then the sessions the database lists that have no document. Devin
    hides a session by a flag in sessions.db; a hidden one is in neither list."""
    out: list[Candidate] = []
    seen: set[str] = set()
    for cli in devin_cli_dirs(ctx):
        db = str(cli / "sessions.db")
        index = sq.devin_index(db)
        dependency = db + "-wal" if os.path.exists(db + "-wal") else db
        for path in walk([cli / "transcripts", cli / "agent_logs"], (".json",)):
            sid = mt.session_id_from_name(path)
            if int(mt._n(index.get(sid, {}).get("hidden"))):
                continue
            seen.add(sid)
            found = _stat(path, dependency)
            if found:
                out.append(found)
        if index:
            try:
                for row in sq.list_devin(db):
                    sid = row.path.rsplit(sq.SEP, 1)[1]
                    if sid not in seen:
                        seen.add(sid)
                        out.append(Candidate(row.path, row.changed_ms * 1_000_000, 0))
            except sqlite3.Error:
                pass
    return out


def _jcode(ctx: Ctx) -> list[Candidate]:
    # live journals and consolidated backups are not sessions
    return _plain(
        walk(
            [ctx.dir("JCODE_HOME", ".jcode") / "sessions"],
            (".json",),
            file_ok=lambda p: os.path.basename(p).startswith("session_"),
        )
    )


def _kiro(ctx: Ctx) -> list[Candidate]:
    """scanners/kiro/session-scanner-kiro-sources.ts:34-61: V2 sessions/cli/<uuid>.json, V3
    sessions/<workspace hash>/sess_<uuid>/session.json (KIRO_HOME, and ~/.kiro for older V3)."""
    home = ctx.dir("KIRO_HOME", ".kiro")
    out: list[Candidate] = []
    for path in walk(
        [home / "sessions" / "cli"],
        (".json",),
        file_ok=lambda p: bool(KIRO_V2_FILE.match(os.path.basename(p))),
        dir_ok=lambda _n, _d: False,
    ):
        out.append(_stat(path, path + "l"))  # type: ignore[arg-type]

    def v3_dir(name: str, depth: int) -> bool:
        if depth == 0:
            return name.lower() != "cli" and not name.startswith(".") and not UUID_DIR.match(name)
        return depth == 1 and bool(KIRO_V3_DIR.match(name))

    def v3_file(path: str) -> bool:
        folder = os.path.basename(os.path.dirname(path))
        return os.path.basename(path) == "session.json" and bool(KIRO_V3_DIR.match(folder))

    for path in walk(
        [home / "sessions", ctx.home / ".kiro" / "sessions"],
        (".json",),
        file_ok=v3_file,
        dir_ok=v3_dir,
    ):
        out.append(_stat(path, os.path.join(os.path.dirname(path), "messages.jsonl")))  # type: ignore[arg-type]
    return [c for c in out if c is not None]


def _rovo(ctx: Ctx) -> list[Candidate]:
    files = walk(
        [ctx.home / ".rovodev" / "sessions"],
        (".json",),
        file_ok=lambda p: os.path.basename(p) == "metadata.json",
    )
    return [
        c
        for c in (_stat(p, os.path.join(os.path.dirname(p), "session_context.json")) for p in files)
        if c is not None
    ]


def _agent_sessions_dir(raw: str, home_name: str, ctx: Ctx) -> Path:
    """normalizeAgentSessionsDir (discovery/agent-session-directories.ts:6-25): the variable may
    name the sessions folder, the agent folder or the dot folder."""
    value = raw.strip().rstrip("/")
    if not value:
        return ctx.home / home_name / "agent" / "sessions"
    leaf = os.path.basename(value)
    if leaf == "agent":
        return Path(value) / "sessions"
    if leaf == home_name:
        return Path(value) / "agent" / "sessions"
    return Path(value)


def _omp_conversation_dir(name: str, depth: int) -> bool:
    return depth == 0 or not OMP_ARTIFACT_DIR.match(name)


def pi_sessions_dir(ctx: Ctx) -> Path:
    return _agent_sessions_dir(ctx.env.get("PI_CODING_AGENT_DIR") or "", ".pi", ctx)


def _pi(ctx: Ctx) -> list[Candidate]:
    # OMP inherits PI_CODING_AGENT_DIR, so Pi's folder can hold OMP's task artifacts
    return _plain(walk([pi_sessions_dir(ctx)], (".jsonl",), dir_ok=_omp_conversation_dir))


def omp_sessions_dirs(ctx: Ctx) -> list[Path]:
    """resolveOmpSessionsDir and ompProfileSessionsDirs (scanners/omp/omp-session-root.ts:27-97):
    the default profile's sessions, then every named profile's."""
    raw = (ctx.env.get("OMP_CODING_AGENT_DIR") or "").strip()
    if raw:
        return [_agent_sessions_dir(raw, ".omp", ctx)]
    base = ctx.home / (ctx.env.get("PI_CONFIG_DIR") or ".omp")
    xdg = (ctx.env.get("XDG_DATA_HOME") or "").strip()
    app = Path(xdg) / "omp" if xdg else None
    out = [app / "sessions" if app is not None and app.is_dir() else base / "agent" / "sessions"]
    names: set[str] = set()
    for folder in (base / "profiles", app / "profiles" if app is not None else None):
        if folder is None:
            continue
        try:
            names |= {n for n in os.listdir(folder) if OMP_PROFILE.match(n) and n != "default"}
        except OSError:
            continue
    for name in sorted(names):
        if app is not None:
            out.append(app / "profiles" / name / "sessions")
        out.append(base / "profiles" / name / "agent" / "sessions")
    return out


def _omp(ctx: Ctx) -> list[Candidate]:
    return _plain(walk(omp_sessions_dirs(ctx), (".jsonl",), dir_ok=_omp_conversation_dir))


def prime_sessions_dir(ctx: Ctx) -> Path:
    """primeAgentSessionsDirFromEnv (discovery/agent-session-directories.ts:42-49)."""
    default = ctx.home / ".prime" / "agent" / "sessions"
    for var in ("PRIME_AGENT_SESSION_DIR", "PRIME_AGENT_CODING_AGENT_SESSION_DIR"):
        value = os.path.expanduser((ctx.env.get(var) or "").strip())
        if value:
            return Path(value.rstrip("/")) if os.path.isabs(value) else default
    agent_dir = os.path.expanduser((ctx.env.get("PRIME_AGENT_CODING_AGENT_DIR") or "").strip())
    if agent_dir and os.path.isabs(agent_dir):
        return Path(agent_dir.rstrip("/")) / "sessions"
    return default


def _prime(ctx: Ctx) -> list[Candidate]:
    return _plain(walk([prime_sessions_dir(ctx)], (".jsonl",)))


def openclaw_roots(ctx: Ctx) -> list[Path]:
    """The current and the legacy state folder are one install (scanners/openclaw/
    openclaw-session-layout.ts:14-29)."""
    states = [ctx.dir("OPENCLAW_STATE_DIR", ".openclaw"), ctx.home / ".clawdbot"]
    return [s if s.name == "agents" else s / "agents" for s in states]


def _openclaw(ctx: Ctx) -> list[Candidate]:
    # agents/<agent>/sessions/ only: an embedded tool's own history is not a session
    return _plain(
        walk(
            openclaw_roots(ctx),
            (".jsonl",),
            file_ok=lambda p: "sessions" in _segments(p),
            dir_ok=lambda name, depth: depth != 1 or name == "sessions",
        )
    )


def _droid(ctx: Ctx) -> list[Candidate]:
    files = walk(
        [ctx.home / ".factory" / "sessions", ctx.home / ".factory" / "projects"], (".jsonl",)
    )
    return [
        c
        for c in (_stat(p, p[: -len(".jsonl")] + ".settings.json") for p in files)
        if c is not None
    ]


def cline_sessions_dir(ctx: Ctx) -> Path:
    value = (ctx.env.get("CLINE_SESSION_DATA_DIR") or "").strip()
    return Path(value) if value else ctx.home / ".cline" / "data" / "sessions"


def _cline(ctx: Ctx) -> list[Candidate]:
    def manifest(path: str) -> bool:
        return os.path.basename(path) == os.path.basename(os.path.dirname(path)) + ".json"

    files = walk(
        [cline_sessions_dir(ctx)], (".json",), file_ok=manifest, dir_ok=lambda _n, d: d == 0
    )
    return [
        c for c in (_stat(p, p[: -len(".json")] + ".messages.json") for p in files) if c is not None
    ]


def _kimi(ctx: Ctx) -> list[Candidate]:
    def state(path: str) -> bool:
        folder = os.path.basename(os.path.dirname(path))
        return os.path.basename(path) == "state.json" and folder.startswith("session_")

    out = []
    for path in walk(
        [ctx.dir("KIMI_CODE_HOME", ".kimi-code") / "sessions"], (".json",), file_ok=state
    ):
        # the main agent's wire transcript and the folder index both change the row
        out.append(
            _stat(
                path,
                os.path.join(os.path.dirname(path), "agents", "main", "wire.jsonl"),
                mt.kimi_index_path(path),
            )
        )
    return [c for c in out if c is not None]


def _muse(ctx: Ctx) -> list[Candidate]:
    return _plain(
        walk(
            [ctx.data_home / "muse" / "sessions"],
            (".jsonl",),
            file_ok=lambda p: os.path.basename(p) == "session.jsonl",
        )
    )


def dsh_home(ctx: Ctx) -> Path:
    value = (ctx.env.get("DSH_HOME") or "").strip()
    return Path(value) if value else ctx.home / ".dsh"


def _dsh(ctx: Ctx) -> list[Candidate]:
    """The highest log generation of each session folder, never an older one beside a newer
    (src/shared/dsh-session-log.ts:53-79)."""
    files = walk(
        [dsh_home(ctx) / "sessions", ctx.home / ".dsh" / "sessions"],
        (".jsonl", ".zstd"),
        file_ok=lambda p: bool(mt.DSH_FILE.match(os.path.basename(p))),
    )
    best: dict[str, tuple[int, int, bool, Candidate]] = {}
    for found in _plain(files):
        match = mt.DSH_FILE.match(os.path.basename(found.path))
        assert match is not None
        key = (int(match.group(1) or 0), found.mtime_ns, match.group(2) is not None)
        folder = os.path.dirname(found.path)
        if folder not in best or key > best[folder][:3]:
            best[folder] = (*key, found)
    return [entry[3] for entry in best.values()]


def antigravity_brain(ctx: Ctx) -> Path:
    return ctx.home / ".gemini" / "antigravity-cli" / "brain"


def _antigravity(ctx: Ctx) -> list[Candidate]:
    """One row per conversation: the full transcript when there is one, else the short one, else
    their chunked forms (scanners/antigravity/session-scanner-antigravity-sources.ts:47-95,
    antigravity-chunk-discovery.ts)."""
    brain = antigravity_brain(ctx)
    try:
        ids = sorted(os.listdir(brain))
    except OSError:
        return []
    out: list[Candidate] = []
    for cid in ids:
        logs = brain / cid / ".system_generated" / "logs"
        if not logs.is_dir():
            continue
        chosen: Candidate | None = None
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            chosen = _stat(str(logs / name))
            if chosen:
                break
        if chosen is None:
            for kind in ("transcript_full", "transcript"):
                chunks = mt.antigravity_chunks(str(logs / "chunks" / kind / "x.jsonl"))
                stats = _plain(chunks)
                if stats:
                    chosen = Candidate(
                        stats[0].path, max(s.mtime_ns for s in stats), sum(s.size for s in stats)
                    )
                    break
        if chosen is not None:
            home = brain.parent
            extra = [
                home / "cache" / "conversation_metadata.json",
                home / "history.jsonl",
            ]
            folded = _stat(chosen.path, *(str(e) for e in extra))
            if folded:
                out.append(
                    Candidate(
                        chosen.path,
                        max(chosen.mtime_ns, folded.mtime_ns),
                        chosen.size + folded.size,
                    )
                )
    return out


def hermes_root(ctx: Ctx) -> Path:
    """HERMES_HOME may name a profile; its siblings and the root are one install
    (src/shared/agent-launch/startup/hermes-profile.ts:19-23)."""
    value = (ctx.env.get("HERMES_HOME") or "").strip()
    home = Path(value) if value else ctx.home / ".hermes"
    return home.parent.parent if home.parent.name == "profiles" else home


def hermes_databases(ctx: Ctx) -> list[str]:
    root = hermes_root(ctx)
    found = [root]
    try:
        names = sorted(os.listdir(root / "profiles"))
    except OSError:
        names = []
    found += [root / "profiles" / n for n in names if n != "default" and HERMES_PROFILE.match(n)]
    return [str(p / "state.db") for p in found if (p / "state.db").is_file()]


def _rows(rows: Iterable[sq.Row]) -> list[Candidate]:
    return [Candidate(r.path, r.changed_ms * 1_000_000, 0) for r in rows]


def _hermes(ctx: Ctx) -> list[Candidate]:
    out: list[Candidate] = []
    for db in hermes_databases(ctx):
        try:
            out += _rows(sq.list_hermes(db))
        except sqlite3.Error:
            continue
    return out


def opencode_data_dir(ctx: Ctx) -> Path:
    return ctx.data_home / "opencode"


def opencode_data_dirs(ctx: Ctx) -> list[Path]:
    return [opencode_data_dir(ctx), *(d / "opencode" for d in ctx.opencode_account_data)]


def opencode_databases(ctx: Ctx) -> list[str]:
    return list(usage_scanner.opencode_files(opencode_data_dirs(ctx)))


def _opencode(ctx: Ctx) -> list[Candidate]:
    """Database sessions, then legacy files whose session no database holds: a stale file must
    not show a session twice (scanners/opencode/sqlite/
    session-scanner-opencode-sqlite-discovery.ts:108-177). Beta databases hold only v2 sessions."""
    out: list[Candidate] = []
    stored: set[str] = set()
    for db in opencode_databases(ctx):
        try:
            if not OPENCODE_V2_ONLY.match(os.path.basename(db)):
                out += _rows(sq.list_opencode(db))
            with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
                for table in ("session", "session_v2"):
                    if table in tables:
                        stored |= {r[0] for r in conn.execute(f"SELECT id FROM {table}")}
        except sqlite3.Error:
            continue
    legacy = walk([d / "storage" / "session" for d in opencode_data_dirs(ctx)], (".json",))
    for path in legacy:
        storage = Path(path).parent.parent.parent
        sid = os.path.basename(path)[: -len(".json")]
        if sid in stored:
            continue
        found = _stat(path)
        if found is None:
            continue
        # its messages are separate files: the newest of them dates the session
        newest = found.mtime_ns
        count = found.size
        try:
            for name in os.listdir(storage / "message" / sid):
                st = os.stat(storage / "message" / sid / name)
                newest, count = max(newest, st.st_mtime_ns), count + st.st_size
        except OSError:
            pass
        out.append(Candidate(path, newest, count))
    return out


def _opencode2(ctx: Ctx) -> list[Candidate]:
    out: list[Candidate] = []
    for db in opencode_databases(ctx):
        try:
            out += _rows(sq.list_opencode2(db))
        except sqlite3.Error:
            continue
    return out


def zcode_database(ctx: Ctx) -> Path:
    return ctx.home / ".zcode" / "cli" / "db" / "db.sqlite"


def _zcode(ctx: Ctx) -> list[Candidate]:
    db = zcode_database(ctx)
    if not db.is_file():
        return []
    try:
        return _rows(sq.list_opencode(str(db), "zcode"))
    except sqlite3.Error:
        return []


DISCOVER: dict[str, Callable[[Ctx], list[Candidate]]] = {
    "claude": _claude,
    "codebuddy": _codebuddy,
    "qoder": _qoder,
    "codex": _codex,
    "hermes": _hermes,
    "pi": _pi,
    "omp": _omp,
    "prime-agent": _prime,
    "cursor": _cursor,
    "gemini": _gemini,
    "antigravity": _antigravity,
    "rovo": _rovo,
    "copilot": _copilot,
    "opencode": _opencode,
    "opencode2": _opencode2,
    "zcode": _zcode,
    "grok": _grok,
    "openclaw": _openclaw,
    "devin": _devin,
    "droid": _droid,
    "cline": _cline,
    "kimi": _kimi,
    "muse": _muse,
    "jcode": _jcode,
    "kiro": _kiro,
    "dsh": _dsh,
}
assert set(DISCOVER) == set(LABELS)


def discover(ctx: Ctx, agents: Iterable[str] | None = None) -> dict[str, list[Candidate]]:
    """Every agent's sessions. An agent whose folder cannot be read lists nothing: one broken
    store never hides the others."""
    out: dict[str, list[Candidate]] = {}
    for agent in agents or AGENTS:
        try:
            out[agent] = DISCOVER[agent](ctx)
        except (OSError, sqlite3.Error, ValueError):
            out[agent] = []
    return out


# ------------------------------------------------------------------ parsing


def _parse_opencode(path: str, *, tools: bool = False) -> Transcript:
    if sq.split(path, "opencode") is not None:
        return sq.parse_opencode(path, tools=tools)
    return mt.parse_opencode_file(path, tools=tools)


def _parse_devin(path: str, *, tools: bool = False) -> Transcript:
    """A transcript document, with what it never recorded filled in from sessions.db: Devin's
    own title and folder (enrichDevinSessionFromDb: parse-cache/
    session-scanner-sidecar-enrichment.ts:146-181)."""
    if sq.split(path, "devin") is not None:
        return sq.parse_devin_db(path, tools=tools)
    t = mt.parse_devin(path, tools=tools)
    db = os.path.join(os.path.dirname(os.path.dirname(path)), "sessions.db")
    row = sq.devin_index(db).get(t.session_id)
    if row:
        if int(mt._n(row.get("hidden"))):
            raise ValueError("Devin hides this session")
        if not t.title and mt._s(row.get("title")):
            t.title, t.title_kind = mt.title_of(row["title"]), "named"
        t.cwd = t.cwd or mt._s(row.get("working_directory"))
        t.model = t.model or mt._s(row.get("model"))
        t.created_at = t.created_at or mt.parse_time(row.get("created_at"))
        t.updated_at = t.updated_at or mt.parse_time(row.get("last_activity_at"))
    return t


PARSE: dict[str, Callable[..., Transcript]] = {
    "claude": parse_claude,
    "codebuddy": mt.parse_codebuddy,
    "qoder": mt.parse_qoder,
    "codex": parse_codex,
    "hermes": sq.parse_hermes,
    "pi": mt.parse_graph("pi"),
    "omp": mt.parse_graph("omp"),
    "prime-agent": mt.parse_graph("prime-agent"),
    "cursor": mt.parse_cursor,
    "gemini": mt.parse_gemini,
    "antigravity": mt.parse_antigravity,
    "rovo": mt.parse_rovo,
    "copilot": mt.parse_copilot,
    "opencode": _parse_opencode,
    "opencode2": sq.parse_opencode2,
    "zcode": sq.parse_zcode,
    "grok": mt.parse_grok,
    "openclaw": mt.parse_graph("openclaw"),
    "devin": _parse_devin,
    "droid": mt.parse_droid,
    "cline": mt.parse_cline,
    "kimi": mt.parse_kimi,
    "muse": mt.parse_muse,
    "jcode": mt.parse_jcode,
    "kiro": mt.parse_kiro,
    "dsh": mt.parse_dsh,
}
assert set(PARSE) == set(LABELS)


def parse(agent: str, path: str, *, tools: bool = False) -> Transcript:
    try:
        t = PARSE[agent](path, tools=tools)
    except sqlite3.Error as e:
        raise ValueError(f"{LABELS.get(agent, agent)} session store is unreadable: {e}") from None
    if not t.session_id.strip():
        raise ValueError("a session without an id")
    return t


def exists(path: str) -> bool:
    """A session file, or the database a "<database>#<id>" row lives in."""
    found = sq.split(path)
    return os.path.exists(found[0] if found else path)


# ------------------------------------------------------------------ resume

# orca defaultAiVaultResumeCommandBase (src/shared/ai-vault/resume/ai-vault-resume-command.ts:
# 177-191) with the launch words of src/shared/agent-launch/catalog/tui-agent-config.ts
BASE_COMMAND: dict[str, tuple[str, ...]] = {
    "claude": ("claude",),
    "codebuddy": ("codebuddy",),
    "qoder": ("qodercli",),
    "codex": ("codex",),
    "hermes": ("hermes",),
    "pi": ("pi",),
    "omp": ("omp",),
    "prime-agent": ("prime-agent",),
    "cursor": ("cursor-agent",),
    "gemini": ("gemini",),
    "antigravity": ("agy",),
    "rovo": ("acli", "rovodev", "run"),
    "copilot": ("copilot",),
    "opencode": ("opencode",),
    "opencode2": ("opencode2", "--standalone"),
    "zcode": ("zcode",),
    "grok": ("grok",),
    "openclaw": ("openclaw",),
    "devin": ("devin",),
    "droid": ("droid",),
    "cline": ("cline",),
    "kimi": ("kimi",),
    "muse": ("muse",),
    "jcode": ("jcode",),
    "kiro": ("kiro-cli", "chat", "--tui"),
    "dsh": ("dsh-tui",),
}
# buildAgentResumeInvocation (ai-vault-resume-command.ts:193-236): the words after the command
RESUME_WORDS: dict[str, tuple[str, ...]] = {
    "codex": ("resume", "{id}"),
    "muse": ("resume", "{id}"),
    "rovo": ("--restore", "{id}"),
    "opencode": ("--session", "{id}"),
    "opencode2": ("--session", "{id}"),
    "pi": ("--session", "{id}"),
    "kimi": ("--session", "{id}"),
    "copilot": ("--resume={id}",),
    "cline": ("--id", "{id}"),
    "antigravity": ("--conversation", "{id}"),
    "kiro": ("--resume-id", "{id}"),
    "dsh": ("--backend=dsh", "--resume", "{id}"),
}
OMP_PROFILE_DIR = re.compile(r"/profiles/([^/]+)/agent/sessions/|/omp/profiles/([^/]+)/sessions/")


def resume_argv(
    agent: str, session_id: str, command: str | None = None, path: str | None = None
) -> list[str]:
    """How the agent takes a past session up again. OMP and Prime Agent resume by transcript
    path; OMP and Hermes are told the profile the session is in, because neither reads it from
    the resumed path (src/shared/agent-launch/startup/omp-profile.ts:17-27, hermes-profile.ts:
    8-17)."""
    base = [command] if command else list(BASE_COMMAND.get(agent, (agent,)))
    target = session_id
    if agent in ("omp", "prime-agent") and path:
        target = path
    if agent == "omp" and path:
        found = OMP_PROFILE_DIR.search(path)
        profile = (found.group(1) or found.group(2)) if found else None
        if profile and profile != "default" and OMP_PROFILE.match(profile):
            base += ["--profile", profile]
    if agent == "hermes" and path:
        split = sq.split(path, "hermes")
        if split:
            base += ["-p", sq.hermes_profile(split[0]) or "default"]
    words = RESUME_WORDS.get(agent, ("--resume", "{id}"))
    return base + [w.replace("{id}", target) for w in words]


def resume_env(agent: str, path: str | None) -> dict[str, str]:
    """The home a session was found in, pinned for its resume: Kiro and DeepSeek Harness look for
    a session only under their own home (ai-vault-resume-command.ts:60-61,76-93)."""
    if not path:
        return {}
    parts = Path(path).parts
    if agent == "kiro" and "sessions" in parts:
        return {"KIRO_HOME": str(Path(*parts[: parts.index("sessions")]))}
    if agent == "dsh":
        sessions = Path(path).parent.parent.parent
        if sessions.name.lower() == "sessions":
            return {"DSH_HOME": str(sessions.parent)}
    return {}


def can_resume(agent: str, path: str) -> bool:
    """A Cursor ACP chat cannot be opened by `cursor-agent --resume`; every other listed session
    has a resume command (scanners/cursor/session-scanner-cursor-acp-sessions.ts:181-183)."""
    return not (agent == "cursor" and os.path.basename(path) == "store.db")


def roots_of(ctx: Ctx, agent: str) -> list[Path]:
    """The folders a session of `agent` may be deleted from (pepo.sessions.delete): orca
    validates a delete against the same roots it discovers from."""
    table: dict[str, list[Path]] = {
        "claude": [h / "projects" for h in ctx.claude_homes],
        "codebuddy": [ctx.home / ".codebuddy" / "projects"],
        "gemini": [ctx.home / ".gemini" / "tmp"],
        "copilot": [ctx.dir("COPILOT_HOME", ".copilot") / "session-state"],
        "cursor": [ctx.home / ".cursor" / "projects"],
        "devin": [d / sub for d in devin_cli_dirs(ctx) for sub in ("transcripts", "agent_logs")],
        "openclaw": openclaw_roots(ctx),
        "droid": [ctx.home / ".factory" / "sessions", ctx.home / ".factory" / "projects"],
        "pi": [pi_sessions_dir(ctx)],
        # the Pi walk labels the OMP transcripts it reads, so an OMP row can sit under Pi's roots
        "omp": [*omp_sessions_dirs(ctx), pi_sessions_dir(ctx)],
        "rovo": [ctx.home / ".rovodev" / "sessions"],
        "grok": [
            grok_home(ctx) / "sessions",
            grok_home(ctx) / "agent-host" / "projects",
            ctx.home / ".grok" / "agent-host-daemon" / "projects",
        ],
        "cline": [cline_sessions_dir(ctx)],
        "antigravity": [antigravity_brain(ctx)],
    }
    return table.get(agent, [])


def describe(value: Any) -> str:
    return LABELS.get(str(value), str(value))

-- v2.13 (docs/11-p5-accounts.html): AI provider accounts, usage read from the agents' own
-- records, pepo's own counters, and the plan usage the agents report.

-- ---------------------------------------------------------------- accounts

-- One row per signed-in account. `home` is the folder the agent runs with (CLAUDE_CONFIG_DIR /
-- CODEX_HOME); the sign-in itself stays where the agent's own login put it. No secret is here.
CREATE TABLE accounts (
  id                    TEXT PRIMARY KEY,
  provider              TEXT NOT NULL,
  email                 TEXT,
  organization          TEXT,
  organization_id       TEXT,
  plan                  TEXT,
  display_name          TEXT,
  home                  TEXT NOT NULL,
  created_at            INTEGER NOT NULL,
  updated_at            INTEGER NOT NULL,
  last_authenticated_at INTEGER
);
CREATE INDEX idx_accounts_provider ON accounts(provider);

-- The selected account per provider; no row or NULL = System default.
CREATE TABLE account_selection (
  provider   TEXT PRIMARY KEY,
  account_id TEXT REFERENCES accounts(id) ON DELETE SET NULL,
  updated_at INTEGER NOT NULL
);

-- Which account a pepo agent session started with (account_id NULL = System default).
CREATE TABLE account_sessions (
  agent_session_id TEXT PRIMARY KEY,
  provider         TEXT NOT NULL,
  account_id       TEXT,
  bound_at         INTEGER NOT NULL
);

-- ---------------------------------------------------------------- usage

-- One row per transcript file already read: where to go on from, and what the parser knew there.
CREATE TABLE usage_files (
  path         TEXT PRIMARY KEY,
  provider     TEXT NOT NULL,
  size         INTEGER NOT NULL,
  mtime_ns     INTEGER NOT NULL,
  inode        INTEGER NOT NULL DEFAULT 0,
  parsed_bytes INTEGER NOT NULL DEFAULT 0,
  state        TEXT NOT NULL DEFAULT '{}',
  scanned_at   INTEGER NOT NULL
);
CREATE INDEX idx_usage_files_provider ON usage_files(provider);

-- One row per billed response (Claude: one assistant message; Codex: one token_count step).
-- event_key is the provider's own identity for it, so a forked or copied transcript counts once.
CREATE TABLE usage_events (
  provider       TEXT NOT NULL,
  event_key      TEXT NOT NULL,
  file           TEXT NOT NULL,
  session_id     TEXT NOT NULL,
  at             INTEGER NOT NULL,
  day            TEXT NOT NULL,
  model          TEXT,
  cwd            TEXT,
  input          INTEGER NOT NULL DEFAULT 0,
  output         INTEGER NOT NULL DEFAULT 0,
  cache_read     INTEGER NOT NULL DEFAULT 0,
  cache_write    INTEGER NOT NULL DEFAULT 0,
  cache_write_1h INTEGER NOT NULL DEFAULT 0,
  reasoning      INTEGER NOT NULL DEFAULT 0,
  long_context   INTEGER NOT NULL DEFAULT 0,
  cost_usd       REAL,
  PRIMARY KEY (provider, event_key)
) WITHOUT ROWID;
CREATE INDEX idx_usage_events_at ON usage_events(provider, at);
CREATE INDEX idx_usage_events_file ON usage_events(file);
CREATE INDEX idx_usage_events_session ON usage_events(provider, session_id);

CREATE TABLE usage_scans (
  provider     TEXT PRIMARY KEY,
  started_at   INTEGER,
  completed_at INTEGER,
  error        TEXT
);

-- pepo's own counters (one row, id 1): raw events are not kept.
CREATE TABLE usage_stats (
  id             INTEGER PRIMARY KEY CHECK (id = 1),
  agents_spawned INTEGER NOT NULL DEFAULT 0,
  agent_time_ms  INTEGER NOT NULL DEFAULT 0,
  prs_created    INTEGER NOT NULL DEFAULT 0,
  counted_prs    TEXT NOT NULL DEFAULT '[]',
  first_event_at INTEGER
);

-- The newest plan usage an agent reported, per account (account_key '' = System default).
CREATE TABLE usage_limits (
  provider    TEXT NOT NULL,
  account_key TEXT NOT NULL,
  plan        TEXT,
  windows     TEXT NOT NULL DEFAULT '[]',
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (provider, account_key)
);

-- 004 (contracts v2.3, P3): automations, connectors, access requests, suggestions, bot settings.
-- Shapes: pepo/contracts/automations.py and pepo/contracts/connectors.py. Times are ms ints.

-- ---------------------------------------------------------------- bots and chats

ALTER TABLE bots ADD COLUMN look_around TEXT;          -- JSON models.LookAround; NULL = defaults
ALTER TABLE bots ADD COLUMN tidy_up TEXT;              -- JSON models.TidyUp; NULL = defaults
ALTER TABLE bots ADD COLUMN template_id TEXT;

-- bot_chats.kind gains 'look' and 'tidy'. SQLite cannot alter a CHECK, so rebuild the table.
CREATE TABLE bot_chats_new (
  id              TEXT PRIMARY KEY,
  bot_id          TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  chat_session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
  kind            TEXT NOT NULL CHECK(kind IN ('home','chat','thread','automation','look','tidy')),
  title           TEXT,
  created_at      INTEGER NOT NULL,
  closed_at       INTEGER
);
INSERT INTO bot_chats_new SELECT id, bot_id, chat_session_id, kind, title, created_at, closed_at
  FROM bot_chats;
DROP TABLE bot_chats;
ALTER TABLE bot_chats_new RENAME TO bot_chats;
CREATE INDEX idx_bot_chats_bot ON bot_chats(bot_id);

ALTER TABLE chat_sessions ADD COLUMN tool_policy TEXT NOT NULL DEFAULT 'default';

-- ---------------------------------------------------------------- automations (lane J)

CREATE TABLE automations (
  id                       TEXT PRIMARY KEY,
  name                     TEXT NOT NULL,
  prompt                   TEXT NOT NULL,
  bot_id                   TEXT REFERENCES bots(id) ON DELETE CASCADE,  -- copy of bot.bot_id
  bot                      TEXT,             -- JSON automations.BotTarget
  project                  TEXT,             -- JSON automations.ProjectTarget
  rrule                    TEXT,
  cron                     TEXT,
  dtstart                  INTEGER NOT NULL,
  timezone                 TEXT NOT NULL,
  once                     TEXT,             -- JSON automations.Once
  on_events                TEXT NOT NULL DEFAULT '[]',  -- JSON list of EventTrigger
  precheck                 TEXT,             -- JSON automations.Precheck
  enabled                  INTEGER NOT NULL DEFAULT 1,
  next_run_at              INTEGER,
  last_run_at              INTEGER,
  missed_run_policy        TEXT NOT NULL DEFAULT 'run_once_within_grace',
  missed_run_grace_minutes INTEGER NOT NULL DEFAULT 720,
  created_by               TEXT NOT NULL DEFAULT 'owner',
  created_at               INTEGER NOT NULL,
  updated_at               INTEGER NOT NULL,
  CHECK ((bot IS NULL) <> (project IS NULL))
);
CREATE INDEX idx_automations_due ON automations(next_run_at) WHERE enabled = 1;
CREATE INDEX idx_automations_bot ON automations(bot_id);

CREATE TABLE automation_runs (
  id                      TEXT PRIMARY KEY,
  automation_id           TEXT NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
  status                  TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','dispatching','dispatched','completed','skipped_precheck',
                     'skipped_missed','skipped_unavailable','dispatch_failed')),
  trigger                 TEXT NOT NULL CHECK(trigger IN ('scheduled','manual','event')),
  scheduled_for           INTEGER NOT NULL,
  event                   TEXT,             -- JSON ConnectorEvent
  bot_chat_id             TEXT,
  chat_session_id         TEXT,
  agent_session_id        TEXT,
  worktree_id             TEXT,
  error                   TEXT,
  result_text             TEXT,
  retryable_start_failure INTEGER NOT NULL DEFAULT 0,
  occurrence_count        INTEGER NOT NULL DEFAULT 1,
  created_at              INTEGER NOT NULL,
  started_at              INTEGER,
  dispatched_at           INTEGER,
  completed_at            INTEGER
);
CREATE INDEX idx_automation_runs_auto ON automation_runs(automation_id, scheduled_for DESC);
CREATE INDEX idx_automation_runs_open ON automation_runs(status)
  WHERE status IN ('pending','dispatching','dispatched');
CREATE INDEX idx_automation_runs_chat ON automation_runs(chat_session_id);

-- ---------------------------------------------------------------- connectors (lanes K L M)

CREATE TABLE connectors (
  id         TEXT PRIMARY KEY,
  bot_id     TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL CHECK(kind IN ('slack','telegram','discord','github','linear')),
  label      TEXT,
  settings   TEXT NOT NULL DEFAULT '{}',     -- JSON, never secrets
  enabled    INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX idx_connectors_bot ON connectors(bot_id);

CREATE TABLE external_threads (
  key             TEXT PRIMARY KEY,           -- Place.key
  connector_id    TEXT NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,
  bot_id          TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  bot_chat_id     TEXT NOT NULL,
  place           TEXT NOT NULL,              -- JSON Place
  created_at      INTEGER NOT NULL,
  last_inbound_at INTEGER NOT NULL
);
CREATE INDEX idx_external_threads_chat ON external_threads(bot_chat_id);

-- Poll cursors and seen-message keys, so a restart neither replays nor skips.
CREATE TABLE connector_cursors (
  connector_id TEXT NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,
  name         TEXT NOT NULL,                 -- cursor name, or "seen:<key>"
  value        TEXT NOT NULL,
  updated_at   INTEGER NOT NULL,
  PRIMARY KEY (connector_id, name)
);

-- ---------------------------------------------------------------- people and suggestions (lane N)

CREATE TABLE access_requests (
  id           TEXT PRIMARY KEY,
  bot_id       TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  connector_id TEXT NOT NULL,
  person_kind  TEXT NOT NULL,
  person_id    TEXT NOT NULL,
  person_name  TEXT,
  place        TEXT NOT NULL,                 -- JSON Place
  text         TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','denied')),
  count        INTEGER NOT NULL DEFAULT 1,
  created_at   INTEGER NOT NULL,
  updated_at   INTEGER NOT NULL,
  decided_at   INTEGER
);
CREATE UNIQUE INDEX idx_access_pending ON access_requests(bot_id, person_kind, person_id)
  WHERE status = 'pending';

CREATE TABLE bot_suggestions (
  id         TEXT PRIMARY KEY,
  bot_id     TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  title      TEXT NOT NULL,
  why        TEXT,
  ask        TEXT NOT NULL,
  link       TEXT,
  status     TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','started','dismissed')),
  created_at INTEGER NOT NULL,
  decided_at INTEGER
);
CREATE INDEX idx_bot_suggestions_bot ON bot_suggestions(bot_id, status, created_at DESC);

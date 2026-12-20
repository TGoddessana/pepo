-- pepo schema v1 (contracts-v1). One SQLite file, WAL. Times are ms ints. JSON columns are TEXT.
-- Table design follows orca where it exists:
--   bot items:     tmp/orca/src/main/bots/bot-items-schema.ts:30-77,108-150
--   orchestration: tmp/orca/src/main/runtime/orchestration/db/schema/create-core-tables-sql.ts:5-104,154-176
--                  tmp/orca/src/main/runtime/orchestration/db/schema/create-graph-tables-sql.ts:152-251
--   bot work:      tmp/orca/src/main/bots/bot-work-rows.ts:6-40 (per docs/02)

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- ---------------------------------------------------------------- workspace

CREATE TABLE projects (
  id           TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  path         TEXT NOT NULL UNIQUE,
  default_base TEXT,
  created_at   INTEGER NOT NULL
);

CREATE TABLE worktrees (
  id          TEXT PRIMARY KEY,
  project_id  TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  name        TEXT NOT NULL,
  path        TEXT NOT NULL UNIQUE,
  branch      TEXT NOT NULL,
  base        TEXT,
  comment     TEXT,
  is_main     INTEGER NOT NULL DEFAULT 0,
  created_at  INTEGER NOT NULL,
  archived_at INTEGER
);
CREATE INDEX idx_worktrees_project ON worktrees(project_id);

CREATE TABLE terminals (
  id          TEXT PRIMARY KEY,
  worktree_id TEXT REFERENCES worktrees(id) ON DELETE SET NULL,
  kind        TEXT NOT NULL DEFAULT 'shell' CHECK(kind IN ('shell','agent')),
  title       TEXT NOT NULL,
  cwd         TEXT NOT NULL,
  argv        TEXT NOT NULL,           -- JSON list
  cols        INTEGER NOT NULL DEFAULT 120,
  rows        INTEGER NOT NULL DEFAULT 36,
  pid         INTEGER,
  status      TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running','exited')),
  exit_code   INTEGER,
  created_at  INTEGER NOT NULL,
  exited_at   INTEGER
);
CREATE INDEX idx_terminals_worktree ON terminals(worktree_id);

CREATE TABLE agent_sessions (
  id                  TEXT PRIMARY KEY,
  agent               TEXT NOT NULL,
  mode                TEXT NOT NULL CHECK(mode IN ('terminal','chat')),
  worktree_id         TEXT REFERENCES worktrees(id) ON DELETE SET NULL,
  terminal_id         TEXT REFERENCES terminals(id) ON DELETE SET NULL,
  chat_session_id     TEXT REFERENCES chat_sessions(id) ON DELETE SET NULL,
  parent_session_id   TEXT,
  prompt              TEXT,
  state               TEXT CHECK(state IN ('working','blocked','waiting','done')),
  list_status         TEXT NOT NULL DEFAULT 'idle',
  state_at            INTEGER,
  last_tool           TEXT,
  last_text           TEXT,
  provider_session_id TEXT,
  caller_token        TEXT,             -- secret handed to the process (PEPO_CALLER_TOKEN)
  created_at          INTEGER NOT NULL,
  ended_at            INTEGER
);
CREATE INDEX idx_agent_sessions_worktree ON agent_sessions(worktree_id);
CREATE INDEX idx_agent_sessions_terminal ON agent_sessions(terminal_id);

-- Raw hook events, kept short-term for debugging and status replay.
CREATE TABLE hook_events (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_session_id TEXT,
  terminal_id      TEXT,
  source           TEXT NOT NULL,
  event_name       TEXT NOT NULL,
  payload          TEXT NOT NULL,
  at               INTEGER NOT NULL
);
CREATE INDEX idx_hook_events_session ON hook_events(agent_session_id, id);

-- ---------------------------------------------------------------- structured chat

CREATE TABLE chat_sessions (
  id                  TEXT PRIMARY KEY,
  agent               TEXT NOT NULL DEFAULT 'claude',
  cwd                 TEXT NOT NULL,
  title               TEXT,
  model               TEXT,
  permission_mode     TEXT NOT NULL DEFAULT 'default',
  system_prompt       TEXT,
  provider_session_id TEXT,
  status              TEXT NOT NULL DEFAULT 'idle',
  owner               TEXT NOT NULL DEFAULT 'user' CHECK(owner IN ('user','bot','worker','group')),
  caller_token        TEXT,
  created_at          INTEGER NOT NULL,
  updated_at          INTEGER NOT NULL
);

CREATE TABLE chat_events (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
  seq     INTEGER NOT NULL,
  kind    TEXT NOT NULL,
  data    TEXT NOT NULL,
  at      INTEGER NOT NULL,
  UNIQUE(chat_id, seq)
);

-- Open permission requests and questions, so Needs you survives a TUI restart (not a daemon one:
-- the SDK callback is in memory; on daemon restart open rows are marked expired).
CREATE TABLE chat_requests (
  request_id  TEXT PRIMARY KEY,
  chat_id     TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL CHECK(kind IN ('permission','question')),
  data        TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved','expired')),
  resolution  TEXT,
  created_at  INTEGER NOT NULL,
  resolved_at INTEGER
);
CREATE INDEX idx_chat_requests_open ON chat_requests(status) WHERE status = 'open';

-- ---------------------------------------------------------------- bots

CREATE TABLE bots (
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL UNIQUE COLLATE NOCASE,
  folder          TEXT NOT NULL UNIQUE,
  agent           TEXT NOT NULL DEFAULT 'claude',
  model           TEXT,
  permission_mode TEXT NOT NULL DEFAULT 'default',
  paused          INTEGER NOT NULL DEFAULT 0,
  members         TEXT NOT NULL DEFAULT '[]',
  stale_days      INTEGER DEFAULT 5,
  home_chat_id    TEXT,
  seen_event_id   INTEGER NOT NULL DEFAULT 0,  -- owner's last view of the Items tab
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);

CREATE TABLE bot_chats (
  id              TEXT PRIMARY KEY,
  bot_id          TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  chat_session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
  kind            TEXT NOT NULL CHECK(kind IN ('home','chat','thread','automation')),
  title           TEXT,
  created_at      INTEGER NOT NULL,
  closed_at       INTEGER
);
CREATE INDEX idx_bot_chats_bot ON bot_chats(bot_id);

CREATE TABLE bot_items (
  uid                  TEXT PRIMARY KEY,
  number               INTEGER NOT NULL UNIQUE,   -- one sequence per host, as orca
  owner_bot_id         TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  chat_id              TEXT NOT NULL,             -- bot_chats.id
  assignee             TEXT NOT NULL DEFAULT 'bot' CHECK(assignee IN ('bot','owner')),
  made_by              TEXT,                      -- JSON actor
  title                TEXT NOT NULL,
  description          TEXT,
  done_means           TEXT,
  status               TEXT NOT NULL
    CHECK(status IN ('planned','working','waiting','needs_you','done','canceled')),
  question_event       INTEGER,                   -- the commented event holding the ask
  close_note           TEXT,
  wait_event           INTEGER,                   -- the status event whose note says what it waits on
  version              INTEGER NOT NULL DEFAULT 1,
  last_event_id        INTEGER NOT NULL DEFAULT 0,
  others_last_event_id INTEGER NOT NULL DEFAULT 0,
  snoozed_until        INTEGER,
  last_activity_at     INTEGER NOT NULL,
  created_at           INTEGER NOT NULL,
  updated_at           INTEGER NOT NULL,
  closed_at            INTEGER
);
CREATE INDEX idx_bot_items_owner_open ON bot_items(owner_bot_id, status, last_activity_at DESC);
CREATE INDEX idx_bot_items_needs_you ON bot_items(owner_bot_id, last_activity_at) WHERE status = 'needs_you';

CREATE TABLE bot_item_links (
  item_uid    TEXT NOT NULL REFERENCES bot_items(uid) ON DELETE CASCADE,
  kind        TEXT NOT NULL CHECK(kind IN ('dispatch','pr','url','file','automation')),
  ref         TEXT NOT NULL,
  added_event INTEGER NOT NULL,
  PRIMARY KEY (item_uid, kind, ref)
);
CREATE INDEX idx_bot_item_links_ref ON bot_item_links(kind, ref);

CREATE TABLE bot_item_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  item_uid   TEXT NOT NULL REFERENCES bot_items(uid) ON DELETE CASCADE,
  kind       TEXT NOT NULL,
  actor      TEXT NOT NULL,                       -- JSON ItemActor
  data       TEXT NOT NULL,
  -- A change the item's own chat didn't make mails that chat: owed until it is in messages.
  mail       TEXT CHECK(mail IN ('owed','sent')),
  action     INTEGER NOT NULL,                    -- first event id of the write
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_bot_item_events_item ON bot_item_events(item_uid, id);
CREATE INDEX idx_bot_item_events_mail_owed ON bot_item_events(action) WHERE mail = 'owed';

CREATE TABLE bot_work (
  id           TEXT PRIMARY KEY,
  bot_id       TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  bot_chat_id  TEXT,
  item_uid     TEXT,
  dispatch_id  TEXT,
  worktree_id  TEXT,
  state        TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','closed')),
  close_reason TEXT CHECK(close_reason IN ('stopped','task_gone','workspace_gone','thread_gone',
                                           'owner_reset','superseded','bot_gone','start_failed')),
  created_at   INTEGER NOT NULL,
  closed_at    INTEGER
);
CREATE INDEX idx_bot_work_bot ON bot_work(bot_id, state);

CREATE TABLE bot_groups (
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL UNIQUE COLLATE NOCASE,
  reply_mode     TEXT NOT NULL DEFAULT 'mentions' CHECK(reply_mode IN ('bot','all','mentions')),
  default_bot_id TEXT,
  created_at     INTEGER NOT NULL
);

CREATE TABLE bot_group_members (
  group_id            TEXT NOT NULL REFERENCES bot_groups(id) ON DELETE CASCADE,
  bot_id              TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  chat_session_id     TEXT,
  stopped_through_seq INTEGER NOT NULL DEFAULT 0,
  seen_through_seq    INTEGER NOT NULL DEFAULT 0,
  turn                TEXT NOT NULL DEFAULT 'idle' CHECK(turn IN ('idle','reserved','working')),
  PRIMARY KEY (group_id, bot_id)
);

CREATE TABLE bot_group_messages (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id   TEXT NOT NULL REFERENCES bot_groups(id) ON DELETE CASCADE,
  author     TEXT NOT NULL CHECK(author IN ('owner','bot','pepo')),
  bot_id     TEXT,
  text       TEXT NOT NULL,
  mentions   TEXT NOT NULL DEFAULT '[]',
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_bot_group_messages_group ON bot_group_messages(group_id, seq);

-- ---------------------------------------------------------------- orchestration

CREATE TABLE runs (
  id                 TEXT PRIMARY KEY,
  objective          TEXT NOT NULL,
  coordinator_handle TEXT,
  created_at         INTEGER NOT NULL,
  updated_at         INTEGER NOT NULL
);

CREATE TABLE tasks (
  id           TEXT PRIMARY KEY,
  run_id       TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  parent_id    TEXT,
  title        TEXT,
  spec         TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','ready','dispatched','completed','failed','blocked')),
  deps         TEXT NOT NULL DEFAULT '[]',
  result       TEXT,
  created_by   TEXT,
  created_at   INTEGER NOT NULL,
  completed_at INTEGER
);
CREATE INDEX idx_tasks_run ON tasks(run_id, status);

CREATE TABLE dispatch_contexts (
  id               TEXT PRIMARY KEY,
  run_id           TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  task_id          TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  status           TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','dispatched','completed','failed','circuit_broken')),
  assignee_handle  TEXT,
  creator_handle   TEXT,
  failure_count    INTEGER NOT NULL DEFAULT 0,
  retry_of         TEXT,
  created_at       INTEGER NOT NULL,
  updated_at       INTEGER NOT NULL
);
CREATE INDEX idx_dispatch_task ON dispatch_contexts(task_id);

CREATE TABLE worker_dispatches (
  dispatch_id      TEXT PRIMARY KEY REFERENCES dispatch_contexts(id) ON DELETE CASCADE,
  state            TEXT NOT NULL DEFAULT 'starting'
    CHECK(state IN ('starting','ready','start_unknown','failed','succeeded',
                    'stopping','stop_unknown','stopped','abandoned')),
  worktree_id      TEXT,
  terminal_id      TEXT,
  agent_session_id TEXT,
  chat_session_id  TEXT,
  last_error       TEXT,
  created_at       INTEGER NOT NULL,
  updated_at       INTEGER NOT NULL
);

CREATE TABLE messages (
  seq          INTEGER PRIMARY KEY AUTOINCREMENT,
  id           TEXT NOT NULL UNIQUE,
  run_id       TEXT,
  from_handle  TEXT NOT NULL,
  to_handle    TEXT NOT NULL,
  subject      TEXT NOT NULL,
  body         TEXT NOT NULL DEFAULT '',
  type         TEXT NOT NULL DEFAULT 'status'
    CHECK(type IN ('status','dispatch','worker_done','merge_ready','escalation','handoff',
                   'decision_gate','question','heartbeat')),
  priority     TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('normal','high','urgent')),
  thread_id    TEXT,
  payload      TEXT,
  read         INTEGER NOT NULL DEFAULT 0,
  created_at   INTEGER NOT NULL,
  delivered_at INTEGER
);
CREATE INDEX idx_messages_inbox ON messages(to_handle, read);
CREATE INDEX idx_messages_thread ON messages(thread_id);

CREATE TABLE deliveries (
  id              TEXT PRIMARY KEY,
  mailbox_handle  TEXT NOT NULL,
  message_ids     TEXT NOT NULL,                  -- JSON list
  status          TEXT NOT NULL DEFAULT 'outstanding'
    CHECK(status IN ('outstanding','acknowledged','fenced')),
  created_at      INTEGER NOT NULL,
  acknowledged_at INTEGER
);

CREATE TABLE decision_gates (
  id          TEXT PRIMARY KEY,
  run_id      TEXT,
  task_id     TEXT,
  asker       TEXT NOT NULL,
  question    TEXT NOT NULL,
  options     TEXT NOT NULL DEFAULT '[]',
  status      TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','resolved','timeout')),
  resolution  TEXT,
  created_at  INTEGER NOT NULL,
  resolved_at INTEGER
);
CREATE INDEX idx_gates_status ON decision_gates(status);

-- ---------------------------------------------------------------- attention and layout

CREATE TABLE activity (
  id      TEXT PRIMARY KEY,
  kind    TEXT NOT NULL CHECK(kind IN ('needs_you','done','failed')),
  subject TEXT NOT NULL,
  title   TEXT NOT NULL,
  body    TEXT,
  read    INTEGER NOT NULL DEFAULT 0,
  at      INTEGER NOT NULL
);
CREATE INDEX idx_activity_at ON activity(at DESC);

CREATE TABLE layout (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,                     -- JSON LayoutValue
  rev        INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL
);

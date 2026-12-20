-- 006 (contracts v2.8): orchestration gaps (docs/07-orchestration.html section 5).
-- Every new column is optional or has the value the old rows already meant.

-- The coordinator's current Run is the one it bound last (run-create, run-use), not the newest.
ALTER TABLE runs ADD COLUMN bound_at INTEGER;
UPDATE runs SET bound_at = created_at;

-- follow_up_of: the Dispatch this one continues (send to a finished worker).
-- termination_reason: reported | exited | stopped | abandoned | start_failed | restarted | reset
-- A dispatch_contexts row with no worker_dispatches row is an unsupervised worker
-- (`orchestration dispatch` to an already open terminal).
ALTER TABLE dispatch_contexts ADD COLUMN follow_up_of TEXT;
ALTER TABLE dispatch_contexts ADD COLUMN termination_reason TEXT;
CREATE INDEX idx_dispatch_contexts_task ON dispatch_contexts(task_id, created_at);
CREATE INDEX idx_dispatch_contexts_follow_up ON dispatch_contexts(follow_up_of);

-- owns_terminal 0: a borrowed terminal (worker-start --terminal); pepo never closes it.
-- auto_close_at: when the finished worker closes; NULL while it works, is kept open or is closed.
-- release_state: NULL | 'pending' | 'unknown' | 'released' (closed_at is when it was released).
-- start_options: JSON {agent, mode, model, effort, permission_mode, worktree, ...} for a reopen,
-- a retry and a fresh start of the same worker.
ALTER TABLE worker_dispatches ADD COLUMN host TEXT NOT NULL DEFAULT 'local';
ALTER TABLE worker_dispatches ADD COLUMN owns_terminal INTEGER NOT NULL DEFAULT 1;
ALTER TABLE worker_dispatches ADD COLUMN keep_open INTEGER NOT NULL DEFAULT 0;
ALTER TABLE worker_dispatches ADD COLUMN auto_close_at INTEGER;
ALTER TABLE worker_dispatches ADD COLUMN closed_at INTEGER;
ALTER TABLE worker_dispatches ADD COLUMN release_state TEXT
  CHECK(release_state IS NULL OR release_state IN ('pending','unknown','released'));
ALTER TABLE worker_dispatches ADD COLUMN start_options TEXT;

-- ask: a working worker's question (until now the only use); gate: blocks a Task that has no
-- worker yet (gate-create).
ALTER TABLE decision_gates ADD COLUMN kind TEXT NOT NULL DEFAULT 'ask' CHECK(kind IN ('ask','gate'));

-- One row per permission prompt of a supervised worker (models.WorkerApproval).
CREATE TABLE worker_approvals (
  id               TEXT PRIMARY KEY,               -- "apr_<12 hex>", what approve/deny name
  dispatch_id      TEXT NOT NULL REFERENCES dispatch_contexts(id) ON DELETE CASCADE,
  task_id          TEXT,
  request_id       TEXT,                           -- chat worker: chat_requests.request_id
  chat_id          TEXT,
  terminal_id      TEXT,
  tool             TEXT,
  title            TEXT NOT NULL,
  detail           TEXT,
  reason           TEXT,
  allowed_actions  TEXT NOT NULL DEFAULT '["allow","deny"]',
  person_only      INTEGER NOT NULL DEFAULT 0,
  state            TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','answered','expired')),
  closed_by        TEXT CHECK(closed_by IS NULL OR closed_by IN ('person','coordinator','worker-chat',
                     'worker-terminal','auto','terminal-only','worker-ended','unknown')),
  decision         TEXT CHECK(decision IS NULL OR decision IN ('allow','deny')),
  outcome_reason   TEXT,
  reason_delivered INTEGER NOT NULL DEFAULT 0,
  message_id       TEXT,                           -- the escalation mail that reported it
  created_at       INTEGER NOT NULL,
  closed_at        INTEGER
);
CREATE INDEX idx_worker_approvals_dispatch ON worker_approvals(dispatch_id, state);

-- request-show and --retry-request: what one mutating request did, per caller.
CREATE TABLE mutation_receipts (
  request_id  TEXT NOT NULL,
  caller      TEXT NOT NULL,
  method      TEXT NOT NULL,
  params_hash TEXT NOT NULL,
  state       TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','completed')),
  receipt     TEXT,                                -- JSON result; while pending {"accepted": {"dispatch_id"}}
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (caller, request_id)
);
CREATE INDEX idx_mutation_receipts_updated ON mutation_receipts(updated_at);

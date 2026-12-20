-- 009 (contracts v2.11): P4 gaps (docs/09-p4.html). Every new column is optional: NULL keeps
-- what the old rows already meant.

-- Issues a workspace works on. orca: Worktree.linkedIssue / linkedLinearIssue
-- (tmp/orca/src/shared/worktree/types.ts:121). The PR draft names the GitHub issue, the board
-- moves the Linear issue with the card.
ALTER TABLE worktrees ADD COLUMN linked_issue INTEGER;
ALTER TABLE worktrees ADD COLUMN linked_linear TEXT;

-- Per-project cleanup policy as JSON: {"mode":"off"} or {"mode":"custom","rules":{...}}.
-- NULL inherits the global rules. orca: RepoWorkspaceCleanupPolicy
-- (tmp/orca/src/shared/workspace-cleanup/workspace-cleanup-policy.ts:32-36).
ALTER TABLE projects ADD COLUMN cleanup_policy TEXT;

-- "Ignore" on a cleanup row. The fingerprint (branch, head, clean, activity day) makes the
-- dismissal lapse when the workspace changes. orca: WorkspaceCleanupDismissal
-- (tmp/orca/src/shared/workspace-cleanup/workspace-cleanup.ts:77-83).
CREATE TABLE cleanup_dismissals (
 worktree_id TEXT PRIMARY KEY REFERENCES worktrees(id) ON DELETE CASCADE,
 fingerprint TEXT NOT NULL, dismissed_at INTEGER NOT NULL
);

-- Reports of automatic cleanup runs, newest 20 kept. orca: WorkspaceCleanupRun
-- (tmp/orca/src/shared/workspace-cleanup/workspace-cleanup-run.ts:70-90).
CREATE TABLE cleanup_runs (
 id TEXT PRIMARY KEY, trigger TEXT NOT NULL, started_at INTEGER NOT NULL,
 finished_at INTEGER NOT NULL, report TEXT NOT NULL
);
CREATE INDEX cleanup_runs_by_time ON cleanup_runs(started_at);

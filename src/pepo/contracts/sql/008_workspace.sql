-- P4. Child rows have the lifetime of a workspace. Existing workspaces inherit defaults.
CREATE TABLE diff_notes (
 id TEXT PRIMARY KEY, worktree_id TEXT NOT NULL REFERENCES worktrees(id) ON DELETE CASCADE,
 path TEXT NOT NULL, scope TEXT NOT NULL, base TEXT NOT NULL, side TEXT NOT NULL,
 start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, body TEXT NOT NULL,
 fingerprint TEXT NOT NULL, excerpt TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX notes_by_tree ON diff_notes(worktree_id, path);
ALTER TABLE worktrees ADD COLUMN lane TEXT NOT NULL DEFAULT 'in-progress';
ALTER TABLE worktrees ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE worktrees ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
ALTER TABLE worktrees ADD COLUMN changed_at INTEGER NOT NULL DEFAULT 0;

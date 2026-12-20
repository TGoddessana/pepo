-- 007 (contracts v2.9): settings and onboarding (docs/08-settings.html section 9).
-- Every new column is optional: NULL means what the old rows already meant.

-- The project page (docs/08 section 4, "Bots and Projects"): a name shown instead of `name`,
-- where its worktrees go, and local setup / archive scripts (rpc.ProjectHookSettings as JSON).
ALTER TABLE projects ADD COLUMN display_name TEXT;
ALTER TABLE projects ADD COLUMN worktree_dir TEXT;
ALTER TABLE projects ADD COLUMN hook_settings TEXT;

-- The permission an agent started with (rpc.WorkerPermission), shown in lists (docs/08 s5).
ALTER TABLE agent_sessions ADD COLUMN permission TEXT;

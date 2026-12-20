-- 003 (contracts v2.0): the tmux layout mode is gone; pepo is one app, in a tmux pane or not.
-- Drop the per-session tmux layouts and the fields only that mode used.
DELETE FROM layout WHERE key LIKE 'tmux:%';
UPDATE layout SET value = json_remove(value, '$.mode', '$.switch', '$.tmux', '$.widths');

-- 005 (contracts v2.6): what bots did, for the Bots home "Just now" list and the cards.
-- Shape: pepo/contracts/models.py BotActivityEntry. Times are ms ints. Words from outside are
-- stored shortened to one line (connectors.prompt.inline_untrusted); the TUI phrases each kind.
-- The service keeps at most 500 rows per bot (older rows are deleted on insert).

CREATE TABLE bot_activity (
  id             TEXT PRIMARY KEY,                 -- "bact_<12 hex>"
  bot_id         TEXT NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
  kind           TEXT NOT NULL CHECK(kind IN ('asked','posted','post_failed','suggested','tidied',
                                              'automation_done','needs_you','access_requested')),
  at             INTEGER NOT NULL,
  data           TEXT NOT NULL DEFAULT '{}'        -- JSON: the entry's other fields
);
CREATE INDEX idx_bot_activity_bot_at ON bot_activity(bot_id, at DESC);
CREATE INDEX idx_bot_activity_at ON bot_activity(at DESC);

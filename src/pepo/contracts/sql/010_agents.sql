-- P5 agent runtime (contracts v2.12, docs/10-p5.html). How an agent's last finished turn ended
-- (status.TurnOutcome): the hook that ends a turn says it, and where it does not the agent's
-- transcript does (pepo.agents.verdict). transcript_path is where that transcript is.
ALTER TABLE agent_sessions ADD COLUMN outcome TEXT;
ALTER TABLE agent_sessions ADD COLUMN transcript_path TEXT;

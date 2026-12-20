-- 002: chat session env, needed to resume a structured session after a daemon restart (lane E).
-- JSON object given to ChatService.start(env=...). It holds PEPO_CALLER_TOKEN, like caller_token.
ALTER TABLE chat_sessions ADD COLUMN env TEXT;

"""Structured chat sessions (lane E): Claude Agent SDK sessions driven through the daemon.

service.ChatManager  service('chat') = runtime.ChatService; rows in chat_sessions, chat_events,
                     chat_requests; Needs you source "chat".
adapter              SDK options, message -> ChatEvent mapping, permission / question replies.
fake                 FakeClaudeTransport, the token-free test double (agent "fake" or
                     PEPO_CHAT_FAKE=1).
notes                notes the agent reads with the owner's next message (v2.5: automation
                     results in a bot's Home Chat).
rpc                  chat.* handlers and setup().
"""

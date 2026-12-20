# S4 보고서: Claude 훅 주입과 SDK 승인

결론: (a), (b) 둘 다 통과. 막힌 것 없음. `~/.claude/settings.json`은 읽기만 했고 고치지 않았어요.
환경: Claude Code 2.1.341 (`~/.local/bin/claude`), claude-agent-sdk 0.2.190 (번들 CLI 2.1.337), macOS, tmux `-L pepo-test`.
쓴 토큰: 대화형 7턴 + SDK 4턴 (모두 haiku, 한 줄 프롬프트). SDK 4턴 합계 약 0.02 USD.

## 1. 결과 표

| 기준 | 결과 | 근거 |
|---|---|---|
| `claude --settings <파일>`로 실행별 훅 주입 | 통과 | `settings.sample.json`을 넘긴 세션에서 관찰 대상 훅 전부 발화 (`hooks-observed.jsonl`) |
| `--settings '<인라인 JSON>'`도 동작 | 통과 | 3.5KB 인라인 JSON으로 재실행, SessionStart(resume)부터 정상 수신 |
| 훅 명령이 stdin으로 JSON을 받음 | 통과 | `hook_recv.py`가 stdin JSON을 그대로 기록 |
| working / waiting / done 2초 안 | 통과 | 사용자 행동 후 첫 훅까지 35~96ms. 도구 호출 후 PermissionRequest까지 40ms (3절) |
| 사용자 자신의 훅도 같이 실행 (병합) | 통과 (프로젝트 설정으로 확인) | 임시 폴더 `.claude/settings.json`의 훅(tag `project`)과 `--settings` 훅(tag `pepo`)이 같은 이벤트에서 둘 다 실행. `~/.claude/settings.json`에는 원래 훅이 없어서 user 범위는 직접 보지 못했지만 같은 병합 경로 |
| `--session-id`, `--append-system-prompt` 같이 쓰기 | 통과 | 훅 payload의 `session_id`가 넘긴 UUID와 같음. 시스템 프롬프트 추가는 오류 없이 받아들여지고 답이 한 줄로 나옴 |
| `--resume` | 통과 (주의 1개) | SessionStart `source: "resume"`. 단 `--session-id`와 `--resume`을 같이 주면 CLI가 거부 (`--fork-session` 필요) |
| 거부 / Esc 중단이 훅으로 보임 | 통과 (새 이벤트) | 문서에 없던 `Interrupt` 이벤트가 있음: `reason: "permission_denied"` 또는 `"stop"`. Stop은 안 옴 |
| SDK `can_use_tool`로 권한 요청 가로채기 | 통과 | `sdk-a.jsonl`: Bash `touch a.txt`에서 콜백 호출, tool_name / input / context 받음 |
| 허용하면 도구 실행 | 통과 | 허용 후 tool_result 정상 |
| 입력을 바꿔서 허용 | 통과 | `touch a.txt`를 `touch b.txt`로 바꿔 허용, 폴더에 `b.txt`만 생김 |
| 메시지와 함께 거부, 모델이 봄 | 통과 | tool_result `is_error: true`에 우리 메시지 그대로, 모델 답 `DENIED_OK`. ResultMessage.permission_denials에도 기록 |
| AskUserQuestion 받기와 답하기 | 통과 | `can_use_tool("AskUserQuestion", {questions:[...]})`로 옴. `updated_input={**input, "answers": {질문: 라벨}}`로 허용하면 모델이 답을 받음 ("You picked blue.") |
| interrupt() | 통과 | 실행 중인 Bash를 interrupt, 33ms 뒤 ResultMessage `subtype=error_during_execution`, `terminal_reason=aborted_tools` |
| session id로 resume | 통과 | `resume=sid`로 새 클라이언트, 같은 session_id, 이전 답 기억 ("Blue.") |
| permission mode 바꾸기 | 통과 | `set_permission_mode("acceptEdits")` 후 `"default"`로 되돌림, 오류 없음 |
| 토큰 없는 테스트 더블 | 부분 | SDK에 공식 더블 없음 (`claude_agent_sdk.testing`은 session store 적합성 검사만). 대신 커스텀 `Transport`로 가짜 CLI를 만들 수 있음을 확인 (`fake_transport.py`, 허용 / 거부 / 질문 / interrupt 모두 토큰 없이 동작) |

## 2. 관찰한 훅 이벤트

`analyze_hooks.py`로 `pepo.contracts.status.claude_hook_state`에 그대로 넣은 결과:

| 이벤트 | 언제 | 핵심 필드 | 지금 매핑 |
|---|---|---|---|
| SessionStart | 신뢰 확인 뒤 시작, resume | `source` (startup / resume), `model` | done |
| UserPromptSubmit | 프롬프트 보냄 | `prompt`, `prompt_id`, `permission_mode` | working |
| PreToolUse | 도구 호출 직전 | `tool_name`, `tool_input`, `tool_use_id` | working, AskUserQuestion이면 waiting |
| PermissionRequest | 권한 창이 뜰 때 (PreToolUse 뒤 40ms) | `tool_name`, `tool_input`, `permission_suggestions` (tool_use_id 없음) | waiting |
| Notification | 권한 창 6초 뒤, 60초 놀면 | `notification_type`: `permission_prompt` / `idle_prompt`, `message` | waiting / done |
| PostToolUse | 도구 성공 | `tool_response`, `duration_ms` | working |
| PostToolUseFailure | 도구 실패 (exit 1) | `error`, `is_interrupt` | working |
| Stop | 턴 끝 | `last_assistant_message`, `stop_hook_active`, `background_tasks` | done |
| SessionEnd | `/exit` | `reason: "prompt_input_exit"` | done |
| **Interrupt** | Esc 중단, 권한 거부 "No" | `source: "user"`, `reason: "stop" / "permission_denied"`, `via: "terminal"` | **None (빠짐)** |

공통 필드: `session_id`, `transcript_path`, `cwd`, `scratchpad_dir`, `hook_event_name`, 대부분 `prompt_id`, `permission_mode`, `effort.level`.
AskUserQuestion도 대화형에서는 PermissionRequest와 Notification(`permission_prompt`)을 냄 (`elicitation_dialog` 아님).
StopFailure는 이 버전에 있음 (바이너리 설명: "API 오류로 턴이 끝나면 Stop 대신 발화, 출력 무시"). 직접 일으키지는 못함.
이 버전에서 더 있는 이벤트 (바이너리 문자열): PermissionDenied (auto mode 거부), PostToolBatch, UserPromptExpansion, PreSkillShellCommand, SubagentStart/Stop, PreCompact/PostCompact, PreModelSwitch/PostModelSwitch, TeammateIdle, TaskCreated/TaskCompleted, Elicitation/ElicitationResult, InstructionsLoaded, WorktreeCreate/Remove, CwdChanged, ConfigChange 등. 모르는 이벤트 키를 넣어도 설정이 깨지지 않음.

표본 payload (긴 값 줄임):

```json
{"hook_event_name":"PermissionRequest","session_id":"78eefc1b...","permission_mode":"default","tool_name":"Bash",
 "tool_input":{"command":"touch s4.txt && ls -la s4.txt","description":"Create s4.txt ..."},
 "permission_suggestions":[{"type":"addDirectories","directories":["/private/tmp/.../work"],"destination":"session"},
                           {"type":"setMode","mode":"acceptEdits","destination":"session"}]}
{"hook_event_name":"PreToolUse","tool_name":"AskUserQuestion","tool_use_id":"toolu_01V4...",
 "tool_input":{"questions":[{"question":"Pick red or blue?","header":"Color","multiSelect":false,
   "options":[{"label":"Red","description":"Choose red"},{"label":"Blue","description":"Choose blue"}]}]}}
{"hook_event_name":"PostToolUse","tool_name":"AskUserQuestion",
 "tool_input":{"questions":[...],"answers":{"Pick red or blue?":"Blue"},"annotations":{}}}
{"hook_event_name":"Notification","notification_type":"permission_prompt","message":"Claude needs your permission"}
{"hook_event_name":"Interrupt","source":"user","reason":"permission_denied","via":"terminal"}
{"hook_event_name":"PostToolUseFailure","tool_name":"Bash","error":"Exit code 1\nls: /nonexistent-s4: ...","is_interrupt":false,"duration_ms":41}
{"hook_event_name":"SessionStart","source":"startup","model":"claude-haiku-5-5"}
{"hook_event_name":"SessionEnd","reason":"prompt_input_exit"}
```

훅 프로세스는 claude의 환경 변수를 물려받음: 실행 때 넣은 `PEPO_TERMINAL_ID=term-s4`가 훅 안에서 보였어요.

## 3. 지연 시간 (tmux send-keys 시각부터 훅 기록 시각까지)

| 행동 | 첫 훅 | ms |
|---|---|---|
| 프롬프트 Enter (7번) | UserPromptSubmit | 35, 46, 68, 69, 70, 80, 90 |
| 권한 승인 Enter | PostToolUse / PostToolUseFailure | 72, 75 |
| 질문 답 Enter | PostToolUse(AskUserQuestion) | 41 |
| Esc 중단 | Interrupt | 96 |
| 권한 거부 "4" | Interrupt | 66 |
| `/exit` | SessionEnd | 51, 72 |

모델 쪽: PreToolUse 뒤 PermissionRequest까지 38~46ms. Notification(permission_prompt)은 6.0초 뒤라서 waiting 판단에 쓰면 2초 기준을 못 넘어요. PermissionRequest를 꼭 등록해야 해요. idle_prompt는 Stop 뒤 정확히 60초.
SDK: ToolUseBlock 메시지 뒤 can_use_tool 호출까지 6~35ms, 거부 뒤 tool_result까지 11ms, interrupt() 뒤 ResultMessage까지 33ms.

## 4. pepo가 주입할 설정 JSON

`claude --settings '<JSON>'` (인라인 권장, 정리할 파일 없음). 실행 환경에 `PEPO_TERMINAL_ID`, `PEPO_SOCKET`을 넣고 명령은 고정 문자열로:

```json
{
  "hooks": {
    "SessionStart":       [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "UserPromptSubmit":   [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "PreToolUse":         [{"matcher": "*", "hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "PermissionRequest":  [{"matcher": "*", "hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "PostToolUse":        [{"matcher": "*", "hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "PostToolUseFailure": [{"matcher": "*", "hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "Notification":       [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "Stop":               [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "StopFailure":        [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "Interrupt":          [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "SessionEnd":         [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}],
    "PostCompact":        [{"hooks": [{"type": "command", "command": "pepo hook claude", "timeout": 5}]}]
  }
}
```

`pepo hook claude`는 절대 경로로 쓰는 편이 안전해요 (PATH가 다른 셸에서 실행될 수 있음). 실행 예:
`claude --settings "$JSON" --session-id <uuid> --append-system-prompt "<pepo 안내>" [--permission-mode default]`, 재개는 `--resume <uuid>` (이때 `--session-id` 빼기).

## 5. SDK API 정리 (0.2.190)

- 옵션: `ClaudeAgentOptions(model, cwd, permission_mode, can_use_tool, resume, session_id, fork_session, max_turns, system_prompt={"type":"preset","preset":"claude_code","append":...}, settings, setting_sources, include_partial_messages, hooks, cli_path, env)`.
- 콜백: `async def can_use_tool(tool_name: str, input: dict, ctx: ToolPermissionContext) -> PermissionResultAllow | PermissionResultDeny`.
  - `ctx`: `tool_use_id`(항상 있음), `suggestions: list[PermissionUpdate]`, `blocked_path`, `decision_reason`, `title`, `display_name`, `description`, `agent_id`. 실제 값 예: `display_name="Bash"`, `description="Create empty file a.txt with touch"`, `blocked_path=".../a.txt"`, `title=None`.
  - 허용: `PermissionResultAllow(updated_input=None|dict, updated_permissions=None|list[PermissionUpdate])`.
  - 거부: `PermissionResultDeny(message="...", interrupt=False)`. `interrupt=True`면 턴도 멈춤.
  - 제안(suggestions)의 `addRules`는 대상이 `localSettings`(저장소의 `.claude/settings.local.json`)로 와요. "이번 세션만 허용"은 destination을 `"session"`으로 바꿔서 돌려줘야 저장소 파일을 안 건드려요.
- 콜백이 안 불리는 경우: `allowed_tools`, 설정의 `permissions.allow`, 읽기 전용 명령 자동 허용 (`ls`, `echo`, `sleep`은 default 모드에서도 묻지 않음), `acceptEdits` / `bypassPermissions` / `auto` 모드.
- **중요**: `permission_mode`를 비우면 사용자 설정의 `defaultMode`를 따라감. 이 PC는 `"auto"`라서 승인 카드가 안 뜰 수 있어요 (대화형 claude도 처음에 auto로 떠서 `--permission-mode default`를 줘야 했음). pepo는 항상 명시해서 넘겨야 해요.
- AskUserQuestion: 별도 경로 없음. `can_use_tool`에 `tool_name == "AskUserQuestion"`, `input = {"questions": [{"question","header","options":[{"label","description"}],"multiSelect"}]}`로 옴. 답은 `PermissionResultAllow(updated_input={**input, "answers": {"<question 원문>": "<label 또는 자유 입력>"}})`. 도구 결과 문구: `Your questions have been answered: "red or blue?"="Blue"...`. 대화형 CLI에서도 같은 모양(`answers`, `annotations`)이었어요. multiSelect 답의 형식(쉼표로 이은 문자열인지)은 확인 못 함.
- 메시지 스트림 (`receive_response()`는 ResultMessage에서 끝남): `SystemMessage(subtype="init", data{session_id, tools, permissionMode, model})`, `AssistantMessage[TextBlock | ThinkingBlock | ToolUseBlock]`, `UserMessage[ToolResultBlock(tool_use_id, content, is_error)]`, `ResultMessage(subtype, is_error, session_id, total_cost_usd, duration_ms, terminal_reason, permission_denials, result)`, `RateLimitEvent`, `SystemMessage(subtype="thinking_tokens")`, 옵션으로 `StreamEvent`(`include_partial_messages=True`), `HookEventMessage`(`include_hook_events=True`).
- 중단: `await client.interrupt()`. 대기 중인 can_use_tool 콜백은 CLI가 `control_cancel_request`를 보내면 asyncio 취소됨 (소스 `_internal/query.py:474`). 콜백 쪽에서 CancelledError를 받으면 카드를 닫아야 해요.
- 재개: `ClaudeAgentOptions(resume=sid)`. 같은 session_id 유지. 갈라지려면 `fork_session=True`.
- 모드 변경: `await client.set_permission_mode(mode)`, 모델 변경: `set_model()`. 상태 조회: `get_server_info()`에 `current_permission_mode`, `claude_code_version` 있음.
- SDK가 쓰는 CLI는 기본으로 번들 2.1.337 (사용자 claude 2.1.341과 다름). `cli_path`로 바꿀 수 있음.
- `updated_input`으로 바꿔 허용해도 모델은 바뀐 걸 모름 (b.txt를 만들었는데 "Created a.txt"라고 답함). 수정 허용을 쓰면 다음 메시지 등으로 알려줘야 해요.
- 테스트 더블: `claude_agent_sdk.testing`에는 `run_session_store_conformance`만 있음. `ClaudeSDKClient(options, transport=FakeTransport())`가 확장점이라 (`_internal.transport.Transport`, custom transport 용도로 문서화됐지만 바뀔 수 있다는 경고 있음) 가짜 CLI를 만들면 토큰 없이 승인 / 질문 / interrupt 흐름을 돌릴 수 있음. `fake_transport.py`가 실제로 그렇게 동작함.

## 6. 결정

레인 C (agents / hooks):
1. 훅은 `--settings` 인라인 JSON으로만 주입. `~/.claude/settings.json` 관리 블록 방식(대안)은 쓰지 않음.
2. 이벤트 12종 등록 (4절). waiting은 PermissionRequest와 PreToolUse(AskUserQuestion)로 판단, Notification은 보조.
3. 터미널 식별은 훅 명령 인자가 아니라 PTY 환경 변수(`PEPO_TERMINAL_ID`)로. `session_id`는 pepo가 `--session-id`로 미리 정해서 넘김.
4. `Interrupt` 이벤트를 받으면 done + interrupted (알림 없음). 거부 뒤에는 Stop이 오지 않으므로 이게 없으면 waiting에 갇혀요.
5. PermissionRequest의 tool_name이 AskUserQuestion이면 "권한"이 아니라 "질문"으로 표시 (`agent_list_status(..., permission=False)`).
6. 처음 보는 폴더는 신뢰 확인 창이 먼저 뜨고, 그 전에는 SessionStart도 안 옴. 실행 후 몇 초 안에 SessionStart가 없으면 화면을 보고 blocked로 표시. pepo가 만든 worktree가 신뢰 범위에 드는지는 P1에서 확인 필요.
7. 훅 명령은 Claude를 막으므로 `pepo hook claude`는 소켓에 한 번 쓰고 바로 끝내기 (목표 50ms 이하, timeout 5).
8. 나중 옵션: PermissionRequest 훅이 JSON으로 allow/deny를 돌려줄 수 있음 (바이너리 설명으로 확인, 실험 안 함). 터미널 세션도 승인 카드로 답하게 만들 수 있지만 훅이 응답을 기다리며 막히므로 P1 범위 밖.

레인 E (chat):
1. `ClaudeSDKClient` 하나를 채팅 세션 하나에 붙여 계속 씀 (`query()` 반복, `receive_response()`로 턴 단위 읽기).
2. `permission_mode`는 항상 명시. 기본 `"default"`.
3. `can_use_tool`은 Future를 만들어 `permission_request` 또는 `question` ChatEvent를 내고, `chat.permission.respond` / `chat.question.answer`가 오면 Future를 풂. 요청 id는 `ctx.tool_use_id` 사용.
4. allow_session은 `updated_permissions`에 제안을 destination `"session"`으로 바꿔 넣기.
5. interrupt 시 열린 카드는 취소로 닫고 `permission_resolved{decision:"canceled"}` 같은 이벤트 남기기.
6. 테스트는 `FakeClaudeTransport` (이 스파이크의 `fake_transport.py`를 다듬어서 `tests/` 또는 `tools/`로) 로 토큰 없이.
7. `cli_path`는 사용자 `claude`를 우선 쓰고 없으면 번들. 터미널 세션과 버전을 맞추기 위해서 (결정은 통합 담당에게).

## 7. 계약 변경 요청 (`src/pepo/contracts`)

1. `status.py`: `CLAUDE_HOOK_EVENTS`에 `"Interrupt"` 추가, `claude_hook_state`에 `case "Interrupt": return AgentState.DONE` 추가. 호출 쪽은 이 경우 `ended_on_purpose=True` / `interrupted=True`로 처리해서 알림이 안 나가게 (`reason == "permission_denied"`도 같음).
2. `status.py`: PermissionRequest가 AskUserQuestion이면 질문으로 보도록 도우미 추가 제안: `claude_hook_waiting_kind(event, payload) -> "permission" | "question" | None`.
3. `models.py` `PermissionMode`: SDK 0.2.190은 `"dontAsk"`, `"auto"`도 있음. 둘 추가 (사용자 기본값이 auto일 수 있음).
4. `models.py` `PermissionDecision`: `updated_input: dict | None = None` 추가 (수정 후 허용). allow_session은 레인 E가 session 범위 규칙으로 바꾼다고 주석.
5. `models.py` ChatEvent `permission_request` data: `{request_id(=tool_use_id), tool_name, input, title?, display_name?, description?, blocked_path?, decision_reason?, suggestions?}`. `permission_resolved.decision`에 `"canceled"` (interrupt로 닫힘) 허용.
6. `models.py` `Question`: SDK 모양과 1:1로 맞음. `text`<-`question`, `header`<-`header`, `options[].label/description`, `multi`<-`multiSelect`. `QuestionAnswerParams.answers`의 키는 질문 원문 (SDK도 같은 키). list 답을 SDK로 보낼 때 문자열로 합치는 규칙은 레인 E에서 정함.
7. `rpc.py` `HookIngestParams`: 변경 없음. PermissionRequest payload에는 `tool_use_id`가 없으니 PreToolUse와 짝지을 때 `(session_id, tool_name, tool_input)`으로.

## 8. 파일

- `hook_recv.py`: 훅 수신기 (stdin JSON + 시각을 JSONL로).
- `make_settings.py`: 주입할 설정 JSON 생성. `settings.sample.json`이 그 결과.
- `run_claude.sh`: 부모 Claude 환경 변수를 지우고 `claude --settings ... --session-id ... --model haiku --append-system-prompt ...` 실행.
- `drive.py`: tmux `-L pepo-test`로 키 보내고 시각 기록.
- `analyze_hooks.py`: 관찰 로그를 `claude_hook_state`로 매핑하고 지연 계산.
- `hooks-observed.jsonl`, `hooks-run0.jsonl`, `actions.jsonl`: 원본 기록.
- `sdk_probe.py`, `sdk-a.jsonl`, `sdk-b.jsonl`: SDK 실험과 기록.
- `fake_transport.py`: 토큰 없는 SDK 테스트 더블 시제품.

재현: `PYTHONPATH=src .venv/bin/python spikes/s4/analyze_hooks.py spikes/s4/hooks-observed.jsonl spikes/s4/actions.jsonl`, `.venv/bin/python spikes/s4/fake_transport.py`.

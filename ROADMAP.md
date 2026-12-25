# pepo ROADMAP

> In English: the project's roadmap and decision log, written in Korean. A short English summary of what is built, what is not and what is next is in the Status section of [README.md](README.md); changes per release are in [CHANGELOG.md](CHANGELOG.md).

pepo는 여러 코딩 에이전트를 각자의 git worktree에서 병렬로 돌리고, 봇(Bots)이 일을 받아 처리하는 **터미널 전용** 도구예요.
Inspired by [stablyai/orca](https://github.com/stablyai/orca) (MIT). 코드나 문서를 그대로 옮겨 오는 파일이 생기면 `THIRD_PARTY_NOTICES.md`에 orca의 MIT 고지를 넣어요.

자세한 분석과 그림은 `docs/index.html`에 있어요.

## 확정된 결정

| 항목 | 결정 |
|---|---|
| 언어, UI | Python 3.12+ / Textual (버전 고정, 로직은 데몬에 두고 UI는 얇게) |
| 구조 | `pepo daemon`(PTY, 봇, 상태, 스케줄러 보유) + TUI 클라이언트. Unix 소켓 JSON-RPC 2.0 |
| 화면 | orca 배치 유지: 사이드바 / 탭 영역 / 오른쪽 패널 / 상태 바. 읽기 쉬운 스타일(docs/05) |
| tmux | pepo 앱 하나가 tmux pane 안에서도, 밖에서도 똑같이 잘 돌아야 함(키, 입력, 화면). pepo는 tmux 창을 나누거나 tmux 옵션을 쓰지 않음. 터미널 탭은 앱 안의 pyte 위젯, 마우스와 이미지가 필요하면 `Ctrl+]` `a` 전체 화면 attach. 필요한 tmux 설정은 `pepo doctor`가 알려 줌 (계약 v2.0) |
| 범위 | orca 거의 전체 이식(아래 제외 목록 빼고) |
| 클라우드 | 쓰지 않음. 커넥터는 직접 연결 |
| 에이전트 | orca가 지원하는 것 전부. 터미널로는 orca 카탈로그의 47개 전부가 뜨고(Claude Agent Teams 포함), 채팅으로는 Claude(Agent SDK), Codex(app-server), ACP 에이전트 22개가 떠요 (`pepo agent catalog`) |
| 로그인 정보 | pepo는 에이전트의 로그인 정보를 복사하지도, 저장하지도, 보여 주지도 않아요. 읽는 곳은 셋이에요. (1) 계정에 이름을 붙이려고 그 폴더가 누구로 로그인되어 있는지를 읽어요(Claude는 `.claude.json`의 `oauthAccount`, Codex는 `auth.json`의 id 토큰에 적힌 이메일과 요금제 이름, Grok / Copilot / Gemini / Cursor / Antigravity는 로그인한 이름). (2) 요금제 사용량을 물어볼 때 Claude, Codex, Grok의 토큰을 요청 직전에 읽어 그 제공자의 사용량 API 요청 하나에 쓰고 버려요(orca와 같은 방식, 2026-12-20 라운드 2에서 바뀜. Claude는 `pepo usage polling off`로 끄고, Codex / Grok / Copilot은 Settings > Agents에서 그 에이전트를 Off로 두면 묻지 않아요. 리다이렉트는 따라가지 않아요). Copilot은 `gh`가 자기 로그인으로 물어요. (3) pepo가 직접 로그인한 MCP 서버의 토큰은 pepo의 토큰 저장소에 둬요. 계정은 폴더 하나예요. 읽고 쓰는 파일과 키체인 항목의 전체 목록은 `docs/11-p5-accounts.html` 10.6절과 `SECURITY.md`에 있어요 |
| 팀원 | 봇을 부를 수 있음. who-can-ask는 데몬이 검사 |
| 지원 OS | macOS(Apple Silicon, Intel) + Linux(x86_64, arm64). Python 3.12 ~ 3.14 |
| UI 언어 | 영어 기본, 문구는 처음부터 번역 파일로 분리(`en.json`) |
| orca 기준 | 커밋 `19f0a42` (2026-12-09)에 고정. 이후 변경은 골라서 반영 |
| 일정 기준 | AI 병렬 워커 속도. 시간 단위로 계획 |

## 단계

| 단계 | 내용 | 상태 |
|---|---|---|
| 계약 | RPC 메서드, SQLite 스키마, 데이터 모델, 상태 표 | 1차, 됨 (v2.0: tmux 배치 모드 삭제). 지금은 v2.15, DB 011 |
| P0 | 위험 검증: PTY 데몬과 attach, tmux pane 배치, pyte 위젯, Claude 훅, Agent SDK 승인 가로채기 | 1차, 됨 (보고서만 `spikes/`에 남김) |
| P1 | 작업 공간: 프로젝트, worktree, orca.yaml 훅, 터미널, Claude 실행, 상태, 알림, 레이아웃, 팔레트 | 1차, 됨 |
| P2 | 채팅 화면, 봇 코어(Home, 아이템, Needs you, 아이템 창, 그룹 방), 오케스트레이션, 스킬 설치 | 1차, 됨 (손맛 확인 대기, TRY.md) |
| P3 | 자동화(rrule, cron, once, 이벤트), Slack, Telegram, GitHub, Linear, 팀원 접근, Look around, Tidy up, 템플릿 | 2차, 됨 (계약 v2.3~v2.7). Linear는 실제 계정 확인이 남음. Discord는 미룸 |
| 오케스트레이션 보완 | P2에서 빠진 orca 동작 채우기. 아래 "오케스트레이션 보완" 목록 | 2차, 끝남 (2026-12-13) |
| 설정과 온보딩 | orca와 같은 설정 화면, 처음 켤 때의 온보딩, 설정 안내 체크리스트(스킬 설치). 아래 "설정과 온보딩" 목록 | 끝남 (2026-12-14) |
| P4 | Source Control, diff, diff 노트 → 에이전트, AI 커밋 / PR, PR 페이지, Checks, 정리, 보드, 포트, 파일 탐색기 | 2차, 끝남 (2026-12-20, 계약 v2.11, 라운드 2에서 남은 네 가지를 채움) · [기능별 동작과 검증](docs/09-p4.html) |
| P5 | Codex app-server, ACP 공통 계층, 에이전트 카탈로그와 상태 훅, 사용량, 세션 기록과 검색, **계정 핫스왑**, MCP 서버 관리. Codex 워커의 상태, 질문, 끊기, 권한을 app-server로 지원 | 2차, 끝남 (2026-12-20, 계약 v2.12 ~ v2.15, 라운드 2 포함) · [에이전트 런타임](docs/10-p5.html), [계정과 데이터](docs/11-p5-accounts.html). 진짜 계정으로 로그인해서 바꿔 보는 확인은 사용자가 처음 해요 |
| 설치와 배포 | 한 줄 설치 스크립트, uv / pipx / Homebrew, `pepo doctor`의 준비물 점검, CI와 릴리스, 공개 전 정리 | 끝남 (2026-12-20), v0.1.0 출시 (2026-12-26, GitHub Releases와 Homebrew 탭) · [설치와 배포](docs/12-packaging.html), [INSTALL](docs/INSTALL.md), [RELEASING](docs/RELEASING.md) |
| P6 | 원격(서버 데몬 + ssh), Google, 로컬 웹훅, VM 레시피, pepo 플러그인 시스템, Jira / GitLab / Bitbucket / Azure / Gitea, 봇 가져오기 | 2차 |

**직접 쓰기 시작하는 때 (2026-12-13 결정):** P5까지 되면 사용자가 pepo를 실제 일에 직접 써요. 2026-12-20에 P5가 끝났으니 지금부터예요. 처음 해 볼 순서는 `TRY.md`에 있어요.

1차 완료 기준("쓸 만함")은 `docs/06-mvp-plan.html`에 있고, 직접 써 보는 순서는 `TRY.md`에 있어요.

## 오케스트레이션 보완

2026-12-13에 설계하고 같은 날 만들었어요. 기본 방침은 **orca `19f0a42`와 똑같이**이고, 결정과 이유, CLI 명령표, 계약 v2.8, 테스트 장면, 실제 결과는 `docs/07-orchestration.html`에 있어요.

0. [x] **준비**: 실험 4개(권한 훅 응답, full-access 첫 화면, 일하는 중 입력과 Esc, 이전 대화로 다시 열기), 계약 v2.8, `service.py`를 나누고 워커 부품(`WorkerBackend`) 뼈대 만들기
1. [x] **A. Run과 Task**: 실패 보고는 `failed`로 끝내고 횟수에 안 더하기, 직접 멈춘 Task는 `blocked`, `--retry-of`일 때만 횟수 잇기, 3번 실패한 Task 다시 열기, Run 명령 4개, gate 명령 3개, `dispatch`, `dispatch-show`, `brief`, `request-show`, `reset`
2. [x] **B. 워커의 일생**: 보고 2분 뒤 자동으로 닫기(새 worktree의 워커는 열어 두고, 봇이 띄운 워커는 닫기), `worker-keep-open`, `worker-release`, `worker-abandon`, 끝난 워커에게 `send`하면 새 Task로 이어 하기, 껐다 켰을 때 이어서 시키거나 알리기. worktree는 자동으로 지우지 않음
3. [x] **C. 메일과 읽기**: 일하는 터미널 워커에게도 바로 알리기, `send --interrupt`, `send --delivery immediate`, `send --chat`, `@all` / `@idle` / `@<agent>` / `@worktree:<id>`, `worker-show`, `worker-read`
4. [x] **D. 권한**: 터미널 에이전트가 띄운 워커의 기본은 full-access(설정으로 바꿀 수 있음), 채팅이 띄운 채팅 워커는 그 채팅의 권한 물려받기, 봇의 워커는 채팅으로 시작해서 봇의 권한(기본 묻기) 따르기, 권한 요청을 조율하는 에이전트에게 알리기, `deny`는 항상, `approve`는 설정을 켰을 때만(기본 꺼짐), 채팅 워커의 `pepo` 명령 자동 허용(`terminal send`, `agent stop`, `reset`, `approve`는 카드로 묻기)
5. [x] **E. CLI와 안내문**: 명령 31개, 짧은 출력과 `Next:`, `--full`, 가이드 갱신. 봇 지시문이 안내하지만 지금은 없는 옵션(`send --chat`, `worker-start --terminal`) 고치기
6. [x] **F. 화면**: 워커 목록에 실패와 나를 기다리는 워커, 하나씩 멈추기 / 열기 / 치우기, 곧 닫힐 워커의 남은 시간과 Keep open, 봇에 팀원을 추가할 때 경고(full-access면 더 강하게)

**Codex 워커 (2026-12-20, P5에서 풀림).** Codex 워커는 app-server를 거치는 채팅으로 떠요. 상태, 질문과 승인, 끊기, 메일로 깨우기가 Claude 워커와 같아요. `--mode terminal`로 띄운 Codex는 실행할 때만 붙는 훅으로 상태를 알려요. 라운드 2부터는 메일도 받고(알림 한 줄을 쳐 넣고 Enter를 따로 눌러요. 물음이 떠 있거나 사람이 치는 중이면 기다려요), Esc로 턴을 멈추고, 승인은 PermissionRequest 훅으로 답해요.

**남은 제한: 상태 훅이 없는 터미널 에이전트.** Aider처럼 훅이 없는 에이전트(카탈로그의 17개)는 터미널로 시작은 되지만 pepo가 상태를 읽지 못해요. 시작할 때와 `worker-show`에 경고가 나오고 `worker-read`로 확인해요. 자동으로 닫지도 않아요.

미룬 것: 원격 워커와 `--on`은 P6. 오케스트레이션 MCP 도구는 만들지 않기로 했어요(2026-12-20). orca `19f0a42`에도 없고, orca의 오케스트레이션은 CLI로만 돼요. 이유는 `docs/10-p5.html` 5절에 있어요.

**끝난 뒤 바꾼 것 (2026-12-14):** `worker-start`에 `--worktree`가 없으면 orca처럼 부른 쪽의 worktree(`current`)에서 일해요. 새 worktree는 `--worktree new-child`로 만들어요. 자세한 것은 `docs/07-orchestration.html` 9절에 있어요.

## 설정과 온보딩

2026-12-14에 시안을 확인하고 설계했어요. P4 전에 해요. 기본 방침은 **orca `19f0a42`와 똑같이**이고, 결정과 이유, 섹션별 항목, 계약 v2.9, 테스트 장면, 실제 결과는 `docs/08-settings.html`에 있어요.

사용자 결정(2026-12-14, 모두 orca와 같게): pepo가 시작하는 에이전트의 기본 권한은 **Full access**(Yolo 모드 켜짐), **밝은 테마**와 System / Dark / Light, **단축키 바꾸기**(`keybindings.json`과 편집 화면).

0. [x] **준비**: 계약 v2.9(설정 모델, `agent.detect`, `project.update`, `notify.test`, DB 007), 단축키 동작 표, 설정 화면 틀
1. [x] **A. 설정 화면 틀**: orca의 메뉴 묶음과 순서, 검색, 좁은 창, 아직 없는 기능의 단계 표시, 오케스트레이션 창을 섹션으로 옮기기
2. [x] **B. Agents와 권한**: 에이전트 찾기, 기본 에이전트, Chat / Terminal, Full access 기본값과 에이전트별 덮어쓰기, Orchestration 섹션의 스킬 설치와 Nested worker depth
3. [x] **C. 모양과 알림**: 밝은 테마, System(터미널 배경으로), 글자 모양, 알림 켜고 끄기 4개와 소리, 테스트 알림
4. [x] **D. 단축키**: `PEPO_HOME/keybindings.json`, 키 기록, 겹침과 tmux 검사, Shortcuts in terminal
5. [x] **E. 온보딩과 체크리스트**: 5쪽, 건너뛰기, 이어 하기, 다시 보기, 체크리스트 7개, 사이드바 줄, 스킬 설치
6. [x] **F. 나머지 섹션**: General, Integrations, Terminal, Automations, Advanced, 봇마다 한 쪽, 프로젝트마다 한 쪽

**만들면서 정한 것 (2026-12-14):** 터미널 탭의 단축키는 Terminal first가 기본(pepo 키는 셸이 쓰는 Ctrl 키라서). 이미 쓰던 사용자도 Full access. 동작이 없는 설정 줄(일부 Confirmations, Word separators 등)은 넣지 않음. 자세한 것은 `docs/08-settings.html` 13절.

## P4와 P5 마무리

2026-12-20에 네 갈래(P4 남은 것, P5 에이전트 런타임, P5 계정과 데이터, 설치와 배포)를 나란히 만들고 하나로 합쳤어요. 계약은 v2.13이고 DB는 009(P4), 010(에이전트), 011(계정과 사용량) 순서로 올라가요. 기본 방침은 그대로 **orca `19f0a42`와 똑같이**예요.

- [x] **P4 남은 것** (`docs/09-p4.html`): 동기화 메뉴 전체와 멈춘 작업(merge, rebase, cherry-pick, revert) 이어 하기 / 그만두기, 이미지와 인코딩 diff, 큰 패치 나눠 보기, 줄을 따라가는 노트, 생성 에이전트 14개와 직접 정한 명령, PR 페이지의 나머지(본 파일, 라벨, 담당자, 반응, 스레드, 스택 병합), 정리 규칙과 자동 실행, 보드의 내 상태와 Linear 양방향 동기화, 포트 주인 찾기, 내용 검색, 휴지통으로 지우고 되돌리기
- [x] **P5 에이전트 런타임** (`docs/10-p5.html`): Codex app-server 채팅과 워커, ACP 공통 계층과 에이전트 22개, 카탈로그 46개, 상태 훅 17개(Claude와 Codex는 실행할 때만 붙이고, 15개는 사용자가 켤 때만 그 에이전트의 설정에 씀), 기록을 읽어 내리는 끝남 판정. 라운드 2에서 47개와 29개가 됐어요(아래)
- [x] **P5 계정과 데이터** (`docs/11-p5-accounts.html`): Stats & Usage와 요금제 사용량, Agent Session Search와 이어 하기, AI Provider Accounts(계정 핫스왑), MCP servers
- [x] **설치와 배포** (`docs/12-packaging.html`): 설치 스크립트, `pepo --version`, `pepo doctor` 준비물 점검, Intel Mac에서 깔리게 고침, CI와 릴리스 흐름, 공개 저장소 문서

**확인 (2026-12-20):** 마지막 점검에서 고친 뒤 전체 테스트 2,580건 통과, 실패 0건, 제외 1건(약 14분, 커밋 `33bae8f`). 그 앞의 합친 직후 실행은 2,566건 통과였어요. `ruff check`와 `ruff format --check` 통과. 합친 소스로 만든 휠이 소스와 같고 `scripts/smoke.sh`가 통과했어요. 돌리는 방법은 `docs/09-p4.html`의 "회귀 검사와 재현 명령"에 있어요.

**합치면서 정한 것 (2026-12-20):**

- 고른 계정은 에이전트가 뜨는 모든 길에 적용돼요. 터미널 에이전트, Claude 채팅, Codex app-server 채팅, 봇의 채팅, 그리고 커밋 메시지와 PR 글을 쓰는 생성 에이전트까지예요. orca도 생성할 때 같은 계정 환경을 준비해요(`text-generation/execution/commit-message-agent-environment.ts`). ACP 에이전트는 계정 기능이 없어서 아무것도 더하지 않아요
- 계정을 바꿀 때 Codex 터미널도 대화 id를 알면 새 계정으로 다시 열어요. 세션 기록에서 이어 하기도 Codex를 보통의 pepo 에이전트로 열어요. 둘 다 카탈로그의 재개 표를 써요
- 데몬이 켜질 때 계정과 사용량 서비스가 에이전트보다 먼저 준비돼요. 다시 켠 뒤 이어서 시키는 워커도 고른 계정으로 떠요
- `pepo --help`에 `account`는 한 줄만 나와요(`accounts`는 같은 명령의 다른 이름). 팔레트의 Orchestration 설정 줄도 하나예요. `pepo doctor`의 에이전트 줄은 몇 개만 이름을 대고 나머지는 `pepo agent catalog`를 가리켜요

**알아 둘 바뀐 동작:** 켜 둔 정리 규칙은 이제 orca처럼 스스로 지워요(데몬 시작 2분 뒤, 그 뒤 한 시간마다). 처음부터 켜져 있는 규칙은 "끝난 봇 작업 공간" 하나이고, 보호 조건이 하나라도 걸리면 지우지 않아요. 브랜치는 그 일이 기준 브랜치에 들어간 것이 증명될 때만 폴더와 함께 지워요(조상 관계, squash나 rebase로 들어간 것, 병합된 PR). 증명되지 않으면 브랜치는 남아요. 강제로 지울 때와 보관할 때도 브랜치는 남아요. "병합된 것" 규칙은 자기 커밋이 기준에 들어간 작업 공간만 골라요. 방금 만들어서 커밋이 없는 작업 공간은 "변경 없는 것"이라서 그 규칙의 날수를 채워야 지워져요.

**공개 전 마지막 점검 (2026-12-20):** 합친 뒤에 코드 점검과 "처음 온 사람" 점검을 따로 받아 24가지를 다시 확인했어요. 고친 것과 이유는 `docs/12-packaging.html` 12절에 있어요. 큰 것만 적으면:

- "병합된 것" 정리 규칙이 방금 만든 작업 공간까지 지우던 것을 orca와 같게 고쳤어요
- `~/.pepo`는 이제 주인만 읽어요(폴더 0700, DB와 터미널 기록 0600). 상태 훅을 깔아도 에이전트 설정 파일의 권한이 그대로예요. "Clear search data"는 디스크에서도 지워요
- 앱을 켠 채로 데몬을 다시 켜도 터미널 탭이 스스로 다시 붙어요. 붙기 전에 저장된 커서도 따라와서 화면 앞줄이 지워지지 않아요
- Source Control과 PR 화면이 창 전체를 덮고, 대화 상자를 닫은 뒤의 키 안내가 맞아요
- 워크플로의 액션을 커밋 SHA로 고정했고, PyPI에 올라가는 README의 그림 주소를 릴리스가 바꿔 줘요
- 문서의 "로그인 정보를 읽지 않는다"를 사실대로 고쳤어요(누구로 로그인했는지만 읽어요)

## 라운드 2: P4와 P5에 남겨 둔 것 닫기

2026-12-20, 공개 전에 "P4와 P5를 빠진 것 없이"로 다시 돌았어요. 두 갈래(에이전트 런타임과 P4 남은 것, 계정과 데이터)를 나란히 만들고 합쳤어요. 계약은 v2.14(에이전트)와 v2.15(데이터)이고 DB는 011 그대로예요(012와 013은 쓰지 않았어요). 새 의존성은 없어요. **이 컴퓨터에 없는 에이전트는 orca 소스의 값과 형식을 그대로 옮기고, 그 에이전트의 진짜 형식(훅 payload, 플러그인 진입점, 세션 파일, 설정 파일)으로 쓴 대역으로 확인했어요.**

- [x] **상태 훅** (`docs/10-p5.html` 4절, 9절): orca의 훅 대상 23개 전부와 에이전트 안 플러그인 6개, 모두 29개예요. 실행할 때만 붙는 것이 7개(Claude, Codex, OpenCode, OpenCode 2, MiMo Code, Pi, OMP), 사용자가 켤 때만 설정에 쓰는 설치형이 22개예요. 새로 옮긴 설치기: antigravity, amp, hermes, dsh, jcode, kiro, prime-agent
- [x] **Claude Agent Teams**: 카탈로그가 47개 중 47개가 됐어요. orca처럼 Claude의 PATH에 대역 `tmux`를 두고, 팀원은 pepo의 터미널 탭으로 떠요(`pepo agent teams`)
- [x] **Claude가 아닌 훅 터미널 에이전트**: 메일을 쳐 넣고, Esc로 멈추고, 승인은 Claude와 Codex는 훅으로, Antigravity는 화면의 대화 상자를 읽어 한 번짜리 답의 숫자 키로 답해요(늘 허용 같은 규칙은 고르지 않아요)
- [x] **ACP**: 시작 전 최소 버전 확인, 모델 목록(`pepo agent models`), 에이전트 22개의 지시문 전달, 하위 에이전트 / 배경 작업 / 사용 한도 알림, 공유 ACP 서버(설정 `acp_shared_servers`, 기본 꺼짐)
- [x] **도구 정책**: Codex는 default / read_only / none, ACP는 default / none. Look around는 Claude와 Codex에서, Tidy up은 채팅이 있는 모든 에이전트에서 돌아요. 봇의 채팅은 Codex 워커와 "묻기" 모드가 있는 ACP 에이전트 9개의 워커를 카드 없이 시작해요
- [x] **P4 남은 네 가지** (`docs/09-p4.html`): PR 댓글의 @멘션 자동 완성(Tab), 보드 상태 아이콘 16개(orca의 id, ASCII 대체 포함), Antigravity 생성 출력의 중괄호 복구, 데몬을 다시 켜도 남는 휴지통 되돌리기 목록
- [x] **세션 기록** (`docs/11-p5-accounts.html` 10절): orca가 읽는 에이전트 26개 전부, 지우기(휴지통으로), Claude 하위 에이전트 기록, pepo의 채팅이 가진 Cursor ACP 세션
- [x] **사용량**: Muse 토큰, 요금제 사용량 물어보기(Claude, Codex, Grok, GitHub Copilot. 한 번도 띄우지 않은 계정도), Claude의 월 지출 한도와 추가 사용량
- [x] **계정**: OpenCode와 Devin 계정, 읽기만 하는 로그인 줄 5개(Antigravity, Gemini, Grok, Cursor, Copilot), 관리 계정에서 로그인 변수 빼기, 한도에서 자동 전환(`pepo account auto`, 기본 꺼짐), 쉬는 워커도 Dispatch를 지닌 채 옮기기
- [x] **MCP**: 다리 명령(`pepo mcp connect`, 서버가 먼저 보내는 알림 포함), pepo가 하는 OAuth 로그인, 잘 알려진 서버 21개 목록, Claude local 범위 서버, 프로젝트별 켜고 끄기

**합치면서 정한 것 (라운드 2):**

- 관리 계정의 로그인 변수는 빈 값이 아니라 "빼기 목록"으로 가요. 터미널과 Codex / ACP 프로세스는 그 변수 없이 뜨고, 더하기만 되는 Claude Agent SDK에는 빈 값으로 가요
- 계정을 바꿀 때와 세션 기록에서 이어 할 때, 무엇으로 재개할지는 카탈로그가 정해요(대부분 대화 id, Pi와 Prime Agent는 세션 파일)
- 훅으로 읽는 터미널 워커(Codex 등)도 훅이 대화를 알려 줬으면 그 대화로 다시 열어요. 그래서 계정을 바꾸면 Claude 워커처럼 옮겨 가요
- Claude Agent Teams의 리드는 Claude 계정을 따라요
- 두 갈래가 "못 했다"고 적은 것 중 통합 때 만든 것: 여러 줄 jcode 훅 배열, DSH 프로필의 훅 패키지 검사, agy가 키를 받지 않았을 때 승인 다시 열기, MCP 다리의 서버 알림 스트림, Cursor ACP 세션, Claude 추가 사용량, Copilot 사용량

**확인 (라운드 2):** 합친 뒤 전체 테스트를 한 번에 돌려 2,774건 통과, 실패 0건, 제외 1건(기존의 것), 경고 18건, 스냅샷 25개 통과, 955.91초(15분 55초)였어요(커밋 `d7b0419`의 코드). 그 앞의 합친 직후 실행은 2,764건 통과에 1건 실패였어요(한 갈래의 테스트가 계약 버전을 2.14.0으로 못박아 둔 것, 고침). `ruff check`와 `ruff format --check` 통과. 합친 소스로 만든 휠(파일 524개)이 소스와 같고, 임시 폴더에 `uv tool install`로 깨끗이 깐 것에 `scripts/smoke.sh`가 통과했어요. Linux는 이번에도 돌리지 못했어요(`docker version`이 15초 안에 답하지 않았어요).

**마지막 점검 (라운드 2 뒤, 2026-12-20):** 만든 사람이 아닌 쪽에서 라운드 2의 코드를 orca 소스와 다시 맞춰 보고, 임시 홈의 진짜 데몬과 따로 띄운 tmux에서 CLI와 화면을 돌려 봤어요. 찾아서 고친 것:

- 사용량 요청과 MCP 다리가 리다이렉트를 따라가면서 로그인 토큰이 든 헤더를 다른 호스트로 넘길 수 있었어요(Python urllib의 동작. orca가 쓰는 fetch는 넘기지 않아요). 이제 사용량 요청은 리다이렉트를 따라가지 않고, MCP 다리와 MCP 로그인은 같은 주소 안에서만 따라가요. 같은 주소 안의 307 / 308(`/mcp`를 `/mcp/`로 옮기는 서버)은 orca의 fetch처럼 같은 요청을 그대로 다시 보내요. 서버가 알려 주는 로그인 주소도 http / https만 열어요 (`src/pepo/httpguard.py`)
- Codex, Grok, Copilot의 사용량 물어보기를 끌 방법이 없었어요. orca처럼 에이전트의 켬 / 끔을 따르게 했어요. Settings > Agents에서 Off인 에이전트는 묻지 않아요 (`provider-usage-policy.ts`)
- 상태 훅 설치와 MCP 서버 쓰기가 사용자의 설정 파일을 고칠 때 앞의 판을 남기지 않았어요. orca처럼 `<파일>.bak` 하나를 같은 권한으로 남겨요. pepo가 만든 파일에는 남기지 않아요
- Hermes 훅 설치가 `config.yaml`에 `plugins:` 구역이 있으면 거절했어요. orca처럼 그 목록에 한 줄을 넣고 빼요
- 세션 파일 하나를 읽다가 예상 밖의 오류가 나면 세션 기록 전체가 갱신되지 않았어요. 이제 그 파일 하나만 빠져요. Rovo Dev 읽기의 그런 오류 하나도 고쳤어요
- 문서: OpenCode 플러그인 폴더의 경로, "Codex와 Grok은 스위치가 없다"는 설명, README의 "`pepo usage polling off`로 끈다"(Claude만 꺼져요)를 사실대로 고쳤어요. 쓰지 않는 옛 문구 하나와 테스트 경고 하나(계정 화면)도 없앴고, Stats & Usage 설명에 Muse를 넣었어요

고친 뒤 전체 테스트를 한 번에 돌려 2,783건 통과, 실패 0건, 제외 1건(기존의 것), 경고 17건, 스냅샷 25개 통과, 981.69초(16분 21초)였어요. 고치기 전의 같은 실행은 2,774건 통과였어요(통합 때의 숫자와 같아요). `ruff check`와 `ruff format --check` 통과. 휠을 다시 만들어 `scripts/check_wheel.py`와 임시 폴더의 깨끗한 설치 + `scripts/smoke.sh`를 다시 돌렸어요. README의 Stats & Usage 그림은 화면 문구가 바뀌어서 다시 찍었어요. Linux는 이번에도 돌리지 않았어요.

**사용자가 정할 것 (공개 전):** 요금제 사용량 물어보기는 orca처럼 처음부터 켜져 있어요. 데몬이 켜지면 Claude, Codex, Grok의 로그인 토큰을 읽어 각 제공자에게 보내요(1차 때는 "토큰을 꺼내 쓰지 않는다"였어요). 공개 전에 이 기본값을 그대로 둘지 정해 주세요. 그리고 git 기록에 남은 옛 파일과 커밋 이메일을 어떻게 할지(첫 push 전에만 가능), 비공개 저장소에서 CI를 먼저 초록으로 만들기, 저장소의 Private vulnerability reporting 켜기, PyPI 이름 확인. 순서는 `docs/RELEASING.md`의 "Before the repository goes public"에 있어요.

**남은 차이 (만들지 않았거나 확인하지 못한 것, 라운드 2 뒤):**

- 진짜 계정으로 `pepo account add`부터 바꾸기까지 해 본 적이 없어요. 대역으로만 확인했어요. 제공자의 진짜 사용량 API, 진짜 MCP 서버 로그인, 진짜 GitHub PR 쓰기, 진짜 Linear 계정도 같아요
- 이 컴퓨터에 깔린 에이전트는 Claude Code, Codex, OpenCode, 옛 버전 Antigravity(ACP 없음)뿐이에요. 나머지 에이전트의 훅, 플러그인, 세션 형식, ACP 방언은 대역으로만 확인했어요. Antigravity의 진짜 승인 화면과 진짜 Claude Agent Team(팀원마다 모델을 부르고 `~/.claude`에 써요)도 돌려 보지 못했어요
- 사용량 물어보기는 데몬이 떠 있는 동안 15분마다 돌아요(앱 창이 닫혀 있어도). orca는 창이 떠 있을 때 돌고, 상태 바의 칸을 끄는 것으로도 멈춰요. pepo는 그 칸이 없어서 에이전트의 Off와 Claude 스위치만 있어요
- 요금제 사용량을 물어보는 제공자는 넷이에요(Claude, Codex, Grok, Copilot). orca의 나머지 아홉(Cursor, Gemini, Kimi, MiniMax, DeepSeek, ZCode, OpenCode Go, Muse 요금제, Antigravity 할당량)과 그 키 입력 칸은 옮기지 못했어요. 제공자마다 로그인을 꺼내는 방법이 따로 있어요
- Antigravity 계정 바꾸기는 만들지 않았어요. orca는 agy 로그인을 복사해 두고 OS 키체인 항목을 바꿔 써요. 로그인 정보를 복사하지 않는다는 pepo의 결정과 맞지 않아요. 로그인되어 있는지만 보여 줘요
- 자동 계정 전환은 사용량 값이 100%일 때 움직여요. orca는 세션이 한도에서 끊긴 순간에 움직여요
- Hermes의 이름 붙은 프로필, 떠 있는 게이트웨이의 플러그인 다시 읽기, 세션별 도구 환경은 옮기지 않았어요. `HERMES_HOME`으로 그 프로필의 홈을 주면 돼요. `config.yaml`의 `plugins:`가 한 줄 표기(`{...}`)이거나 `~`이면 pepo-status를 손으로 넣어야 해요
- 다시 연 훅 터미널 워커가 재개 명령에서 바로 죽으면 새 에이전트로 넘어가지 않아요(깔려 있지 않은 에이전트의 재개 플래그는 orca의 표를 옮긴 것이고 진짜 CLI로 돌려 보지 못했어요)
- Codex의 한도 초기화 크레딧과 Claude의 초기화 요청은 없어요(제공자에게 "쓰겠다"는 요청을 보내는 기능이에요)
- MCP 다리는 메시지를 받은 순서대로 하나씩 보내요. orca는 나란히 보내고, 세션이 끊기면 초기화를 다시 돌려요
- orca 채팅 창에만 있는 조작(모델의 노력 단계, 컨텍스트 막대, 대화 복사, 도는 프롬프트에 끼어들기, 하위 에이전트 하나만 멈추기)은 pepo 채팅에 자리가 없어요
- 훅 설치의 Windows 스크립트와 ssh 너머 설치는 범위 밖이에요(Windows는 제외, 원격은 P6)
- Linux는 CI에서 처음 돌아요. 이 컴퓨터에서는 Docker가 답하지 않아 돌려 보지 못했어요. 진짜 Intel Mac도 아직이에요(Rosetta의 x86_64 Python으로 확인)

## 나중 후보 (지금은 기록만, 만들지 않음)

- Discord 커넥터 (2026-12-11 미룸). orca에는 로컬 구현이 없고 Cloud를 거쳐요. 제안했던 설계: 봇마다 Discord 앱 하나, 데몬이 Gateway WebSocket에 직접 연결, DM과 @멘션과 봇이 연 스레드의 답글을 받고, 서버 채널의 첫 멘션에는 공개 스레드를 열어 스레드마다 봇 채팅 하나, who-can-ask는 Discord user id. 계약에는 자리(`ConnectorKind` "discord", 이벤트 종류)가 이미 있어요
- 토큰 저장소의 Linux Secret Service, Windows 자격 증명 관리자 백엔드 (`connectors/tokens.py`의 `register_backend` 한 번이면 붙어요)

- P5에서 남긴 것(라운드 2 뒤): 요금제 사용량 제공자 아홉 개(Cursor, Gemini, Kimi, MiniMax, DeepSeek, ZCode, OpenCode Go, Muse 요금제, Antigravity 할당량)와 그 키 입력 칸, Antigravity 계정 바꾸기, 세션이 한도에서 끊긴 순간의 자동 전환, Hermes 프로필과 게이트웨이, Codex / Claude의 한도 초기화 크레딧, MCP 다리의 나란히 보내기와 세션 다시 열기
- 업그레이드 뒤 아무 일도 안 하고 있을 때 데몬을 스스로 다시 켜기(지금은 앱이 알려 주기만 해요)

- **Run 화면**: Run마다 Task, 순서, 워커, 결과를 보여 주는 TUI 화면. 지금은 없이 가지만 결국 만들 가능성이 커요(2026-12-13). 데이터는 `run-show`가 이미 다 돌려주게 만들어 둬요
- 에이전트 도구 CLI
  - `pepo browser`: Playwright로 화면 없이 약 95개 동사(goto, click, snapshot ...)
  - `pepo computer`: 네이티브 앱 조작(macOS 접근성 권한, Swift 헬퍼)
  - `pepo emulator`: simctl / adb 조작(화면 스트리밍 없음)
- Composio 커넥터(사용자 키로 쓰는 외부 서비스)
- 음성 입력(받아쓰기)

## 제외

- 내장 브라우저 화면, 디자인 모드
- 내장 코드 에디터(Monaco). `$EDITOR`로 대체
- 모바일 앱. Slack / Telegram DM으로 대체
- 파일 드래그 앤 드롭
- WSL / Windows 호스트
- Orca Cloud 전용: Orca 계정, 팀 정책, 아티팩트 / 스킬 클라우드 공유, 봇을 Orca 계정과 공유
- 텔레메트리, 저절로 깔리는 업데이트(새 버전 알림과 `pepo update`는 2026-12-24에 넣음), 크래시 리포트, 펫, 별점 요청, 기능 안내

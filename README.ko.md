<p align="center">
  <img src="assets/banner.png" alt="pepo: agents in parallel, in your terminal" width="640">
</p>

<p align="center">
  <b>코딩 에이전트 여러 개를 각자의 git worktree에서 나란히 돌려요. 터미널 앱 하나로요.</b><br>
  봇이 일을 맡고, 에이전트가 동시에 처리하고, 내가 정해야 할 때만 나에게 물어요.
</p>

<p align="center">
  <a href="https://github.com/TGoddessana/pepo/actions/workflows/ci.yml"><img src="https://github.com/TGoddessana/pepo/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3fb950" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.12, 3.13, 3.14">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-8b93a1" alt="macOS and Linux">
  <img src="https://img.shields.io/badge/runs%20in-your%20terminal%20%2B%20tmux-64e8c0" alt="Runs in your terminal and in tmux">
</p>

<p align="center">
  <a href="README.md">English</a> · <b>한국어</b>
</p>

<p align="center">
  <img src="assets/screens/main.png" alt="worktree 세 개에서 에이전트 세 개가 도는 pepo 화면. 하나는 권한을 묻고, 하나는 일하고, 하나는 끝났어요" width="100%">
</p>

pepo는 [stablyai/orca](https://github.com/stablyai/orca)(MIT)를 터미널 전용으로 다시 만든 도구예요.
Python과 [Textual](https://textual.textualize.io/)로 썼어요. 뒤에서 도는 작은 데몬이 터미널, 에이전트,
봇, 예약 작업을 계속 살려 두고, 앱과 `pepo` 명령은 그 데몬에 붙는 얇은 클라이언트예요.
창을 닫고 내일 다시 열어도 그대로 있어요.

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
pepo doctor   # 빠진 것과, 그것을 고치는 명령을 알려 줘요
pepo          # 앱 열기
```

화면의 글자는 영어예요. 이 문서만 한국어예요.

## 왜 pepo인가요

- **에이전트를 나란히, 서로 건드리지 않게.** 작업 공간 하나가 자기 브랜치를 가진 git worktree
  하나예요. 한 곳에서 Claude Code를, 다른 곳에서 Codex를, 또 다른 곳에서 세 번째 에이전트를 띄우고
  사이드바만 보면 돼요. 일하는 중, 나를 기다림, 끝남이 보여요.
- **일을 맡는 봇.** 봇은 오래 사는 에이전트예요. Home Chat과 아이템 목록, 그리고 맡은 일이 있어요.
  워커를 띄우고, 진행 중인 일을 챙기고, 내 답이 꼭 필요할 때만 **Needs you**에 질문을 올려요.
- **지금 쓰는 터미널 안의 앱 하나.** Electron도 브라우저 탭도 없어요. 보통 터미널에서도 tmux pane
  안에서도 똑같이 돌아요. tmux 창을 나누지 않고 tmux 옵션도 바꾸지 않아요. 있으면 좋은 설정은
  `pepo doctor`가 알려 줘요.
- **띄우는 데서 끝나지 않아요.** diff 보기, 블록 단위로 올리기, 리뷰 노트를 에이전트에게 돌려보내기,
  커밋 메시지와 PR 글을 에이전트로 쓰기, 체크 결과 읽기, 보드, 끝난 worktree 정리까지 해요.
- **내 것.** 계정도 클라우드도 텔레메트리도 없어요. 커넥터(Slack, Telegram, GitHub, Linear)는 내
  컴퓨터에서 그 서비스로 바로 연결해요. pepo는 에이전트의 로그인 정보를 복사하지도, 저장하지도
  않아요. 계정에 이름을 붙이려고 그 폴더가 누구로 로그인되어 있는지를 읽어요. 그리고 요금제
  사용량을 보여 주려고 로그인 토큰을 읽어 그 제공자의 사용량 API에 요청 하나를 보내요
  (Claude는 `pepo usage polling off`로 끄고, 다른 에이전트는 Settings > Agents에서 그 에이전트를
  Off로 두면 묻지 않아요). 무엇을 어디서 읽는지는 [SECURITY.md](SECURITY.md)에 있어요.
- **가벼워요.** Apple M1에서 앱과 데몬을 합쳐 123~137MB였어요. 터미널을 12개까지 열었을 때이고,
  프로세스는 2~3개예요(2026-12-20에 `bench/bench_pepo.sh`로 한 번 잰 값). 같은 컴퓨터, 같은 네
  상황에서 orca v1.4.304는 695~1,483MB였어요(2026-12-11에 세 번 잰 중앙값). 에이전트 CLI가 쓰는
  메모리는 양쪽 모두 뺐어요. 스크립트와 방법은 [bench/](bench/README.md)에 있어요.

## 설치

macOS(Apple Silicon, Intel)와 Linux(x86_64, arm64)에서 돌아요. Python은 3.12, 3.13, 3.14이고,
없으면 설치 스크립트가 받아 와요.

Homebrew로(macOS와 Linux):

```sh
brew install TGoddessana/pepo/pepo
```

또는 한 줄로(Ubuntu, Debian을 포함해 지원하는 macOS와 Linux 어디서나):

```sh
curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
```

이 스크립트는 `sudo`를 쓰지 않고 홈 폴더 안에만 써요. [uv](https://docs.astral.sh/uv/)를 찾거나
설치하고, pepo를 따로 떨어진 환경에 깔고, `~/.local/bin/pepo`를 연결해요.
먼저 읽어 보려면 [scripts/install.sh](scripts/install.sh)를 보세요.

다른 방법도 있어요. 어느 것으로 깔아도 같은 `pepo` 명령이 생겨요.

```sh
uv tool install git+https://github.com/TGoddessana/pepo      # uv
pipx install git+https://github.com/TGoddessana/pepo         # pipx (Python 3.12 이상)
```

**업데이트.** 새 버전이 나오면 앱이 한 번 알려 줘요. `pepo update`는 깔린 방법(Homebrew, 스크립트, uv,
pipx)에 맞춰 새 버전을 깔고 데몬을 다시 켤지 물어봐요. pepo가 저절로 바뀌는 일은 없어요. 확인은
하루에 한 번 GitHub에 보내는 요청이고 사용자 정보는 담지 않아요. `pepo update --notices off`로 꺼요.

저장소를 받아서 개발하려면:

```sh
git clone https://github.com/TGoddessana/pepo && cd pepo
uv sync
uv run pepo
```

pepo 말고 필요한 것:

| 필요한 것 | 이유 |
|---|---|
| git 2.31 이상 | 프로젝트는 git 저장소이고 작업 공간은 worktree예요 |
| 에이전트 CLI | pepo는 에이전트를 띄울 뿐, 로그인해서 쓸 에이전트를 담고 있지 않아요. Claude Code와 Codex를 가장 잘 알아요 |
| `gh` (선택) | PR, 체크, 이슈, GitHub 커넥터 |
| tmux (선택) | 터미널 창을 닫아도 앱이 화면에 남아요 |

pepo는 아직 PyPI에 없어요. 그래서 `pip install pepo`로는 이 프로그램이 깔리지 않아요. 옵션,
업그레이드, 지우기, 문제 해결, 그리고 어느 OS에서 무엇을 확인했는지는
[docs/INSTALL.md](docs/INSTALL.md)(영어)에 있어요.

## 빨리 시작하기

아무것도 없는 상태에서 에이전트가 일하기까지 명령 다섯 개예요. 경로와 id는 내 것으로 바꿔요.

```sh
pepo doctor                          # 1. 준비물과 터미널 설정 확인
pepo daemon start                    # 2. 뒤에서 도는 데몬 켜기
pepo project add ~/code/my-repo      # 3. git 저장소를 프로젝트로 추가

# 4. 자기 브랜치를 가진 worktree 만들기. id(wt_...)가 나와요
pepo worktree create --project my-repo --name fix-login --plain

# 5. 그 worktree에서 에이전트 시작
pepo agent launch --worktree wt_0123456789ab "fix the login redirect, test first"
```

그다음 앱을 열어서 지켜봐요.

```sh
pepo
```

이 모든 것을 앱 안에서 해도 돼요. `pepo`는 데몬을 스스로 켜고, 처음 켜면 짧은 설정 다섯 쪽을
보여 주고, `Ctrl+N`으로 작업 공간을 만들면서 에이전트를 띄워요. 아무것도 추가하지 않고 구경만
하려면 `pepo tui demo`가 데몬 없이 예시 데이터로 앱을 열어 줘요.

> [!NOTE]
> pepo는 orca처럼 에이전트를 기본으로 **full access**로 띄워요. 에이전트가 묻지 않고 명령을 실행하고
> 파일을 고쳐요. 믿는 프로젝트에서 쓰거나, Settings > Agents > Permissions에서 기본값을 바꾸세요
> (Ask for approval, Accept edits, Approve for me).

끝낼 때: 앱을 닫아도(`Ctrl+Q`) 데몬과 에이전트는 계속 돌아요. `pepo daemon stop`은 데몬만 끄고
터미널은 남겨요. `pepo daemon stop --all`은 터미널까지 끝내요.

## 둘러보기

> 화면 사진은 실제 앱을 시험용 저장소에서 찍은 거예요. 사진 속 에이전트는 이 저장소가 테스트에 쓰는,
> 토큰을 쓰지 않는 대역(`tools/fake-agent`)이에요. 그래서 터미널에 "Fake Agent"라고 나와요.
> 그려서 만든 화면은 하나도 없어요.

### 작업 공간, worktree, 에이전트

맨 위 사진이 기본 화면이에요. 왼쪽에 봇과 프로젝트, 가운데에 에이전트의 터미널, 오른쪽에 나를
기다리는 일이 있어요.

- **프로젝트**는 git 저장소예요. **작업 공간**은 그 저장소의 worktree이고 자기 브랜치를 가져요.
  `~/pepo/workspaces` 아래에 만들어지고, 저장소의 `orca.yaml`이나 `pepo.yaml` 훅으로 준비돼요.
- 에이전트 **47개**, 곧 orca 카탈로그의 전부를 알맞은 프롬프트와 권한 옵션으로 터미널에 띄울 수
  있어요(`pepo agent catalog`). Claude(Claude Agent SDK), Codex(`codex app-server`), 그리고 ACP를 쓰는
  에이전트 22개는 **채팅**으로도 열려요. 채팅에서는 메시지, diff, 질문, 권한 카드가 화면에 맞게
  그려져요. Claude Code Agent Teams는 팀원이 pepo의 터미널 탭으로 떠요(`pepo agent teams`).
- 사이드바는 **상태 훅**으로 에이전트를 따라가요. 일하는 중, 권한을 기다림, 끝남이 보여요.
  이렇게 알려 주는 에이전트는 29개예요. orca의 훅 대상 23개 전부와, 에이전트 안의 플러그인으로
  알려 주는 6개예요. 그중 7개(Claude, Codex, OpenCode, OpenCode 2, MiMo Code, Pi, OMP)의 훅은 실행할
  때만 붙어요. 이 에이전트들의 설정 파일에는 아무것도 쓰지 않아요. 나머지 22개의 훅은 그
  에이전트의 설정 파일에 들어가는데, 직접 켤 때만 그래요(`pepo agent hooks install`). pepo가 스스로 쓰는 것은 하나예요. orca처럼, pepo가 만든 worktree를
  Claude Code가 믿는 폴더로 적어 둬요. Settings > Agents에서 끌 수 있어요.
- 터미널은 따로 떨어진 작은 프로세스에 있어서 데몬을 다시 켜도 살아 있어요. `Ctrl+]` `a`를 누르면
  터미널 하나를 전체 화면으로 붙여요.

### 봇과 Needs you

<p align="center">
  <img src="assets/screens/bot-home.png" alt="봇의 Home Chat. 주인이 부탁하고, 봇이 알아낸 것과 필요한 것을 말해요" width="100%">
</p>

- 봇에게는 **Home Chat**, **아이템**(Planned, In progress, Waiting, Needs you, Done), 그리고 무엇을
  하는 봇인지 적힌 `SOUL.md`가 있어요. `pepo bot create scout --purpose "..."`로 만들어요.
- 봇은 결정이 필요하면 선택지와 추천을 붙여서 물어요. 질문은 **Needs you**에서 기다리고, 키 하나로
  답하면 봇이 이어서 일해요.

<p align="center">
  <img src="assets/screens/needs-you.png" alt="Needs you 카드. 봇의 질문과 선택지 세 개, 추천 하나" width="100%">
</p>

- **그룹 방**에서는 봇 여러 개가 한 대화에 있고, `@이름`으로 다른 봇에게 차례를 넘겨요.
- **팀원**이 Slack이나 Telegram에서 봇에게 물어볼 수 있어요. 누가 물어도 되는지는 데몬이 검사해요.
- **Look around**와 **Tidy up**은 봇이 정해진 때에 할 일을 찾아보고 자기 메모를 정리하게 해요.

### 오케스트레이션

조율하는 에이전트가 `pepo orchestration`(명령 31개)으로 워커를 띄우고, 일을 나눠 주고, 메일을
주고받고, 확인 지점에서 기다리고, 결과를 검토해요. 워커는 새 worktree에서도, 자기 worktree에서도
일할 수 있어요. 워커는 자기를 띄운 에이전트나 봇 아래에 상태와 함께 보이고, 끝난 워커는 닫히기까지
남은 시간이 보여요. 함께 들어 있는 스킬 두 개가 에이전트에게 이 CLI를 가르쳐요.
`pepo skills install pepo-orchestration pepo-cli`

### 자동화와 커넥터

- **자동화**는 봇이나 프로젝트의 에이전트를 정해진 때(미리 만든 주기, cron, RRULE, 한 번)나 커넥터에서
  일이 생겼을 때 돌려요. 먼저 돌려 보는 확인 명령을 달아서, 그 명령이 실패하면 건너뛰게 할 수 있어요.
- **커넥터**: Slack(Socket Mode), Telegram, GitHub(`gh` 사용), Linear. 내 컴퓨터에서 바로 연결해요.
  토큰은 macOS 키체인에, Linux에서는 나만 읽을 수 있는 파일에 저장돼요.

### Source control, PR, 체크

<p align="center">
  <img src="assets/screens/source-control.png" alt="Source Control. 왼쪽에 바뀐 파일, 오른쪽에 diff. 파일이나 블록 단위로 올려요" width="100%">
</p>

- 바뀐 파일을 올린 것과 안 올린 것으로 나눠 보고, 파일이나 블록 단위로 올리거나 버려요. 동기화
  메뉴에는 fetch, pull, push, force push with lease, 기준 브랜치로 rebase, publish가 있고, 멈춘
  merge, rebase, cherry-pick, revert를 이어 하거나 그만둘 수 있어요.
- diff의 줄에 붙인 **리뷰 노트**는 파일이 바뀌어도 그 줄을 따라가요. 그 작업 공간에서 일하는
  에이전트에게 보낼 수 있어요.
- 커밋 메시지, PR 글, 브랜치 이름을 **AI가 초안으로** 써 줘요. 생성 에이전트 14개 중에서 고르거나
  직접 정한 명령을 써요.
- **PR 페이지**에서 체크와 로그, 본 파일, 라벨, 담당자, 리뷰 스레드, 쌓인 PR 병합을 다뤄요.
  GitHub CLI를 거쳐요.
- 작업 공간마다 듣고 있는 **포트** 목록과 파일 **탐색기**도 있어요. 탐색기는 파일 내용을 찾고,
  지울 때는 휴지통으로 보내서 되돌릴 수 있어요. 파일은 내 `$EDITOR`로 열려요.

### 보드와 정리

<p align="center">
  <img src="assets/screens/board.png" alt="Workspace Board. 작업 공간이 상태별로 묶여 있고 에이전트 상태가 함께 보여요" width="100%">
</p>

작업 공간은 모두 보드의 상태 하나에 속해요. 상태를 직접 만들고, 고정하고, 정렬하고, 묶고, 걸러 볼
수 있어요. Linear 이슈와 상태를 양쪽으로 맞추는 것은 선택이에요. 프로젝트마다 둔 정리 규칙이 끝난
worktree를 스스로 지워요. 미리 보기, 보관, 되살리기가 있고, 저장하지 않은 작업이 남은 worktree는
지우지 않아요.

### 사용량, 세션 기록, 계정, MCP

<p align="center">
  <img src="assets/screens/usage.png" alt="설정의 Stats and Usage. 계정별 요금제 사용량, 사용량 물어보기 스위치, Refresh" width="100%">
</p>

- **사용량**: Claude, Codex, OpenCode, Muse의 토큰과 예상 비용을 제공자, 모델, 프로젝트, 날짜별로
  보여 줘요(`pepo usage`). 내 컴퓨터에 있는 에이전트의 세션 기록을 읽어서 계산해요. 토큰 추적은
  직접 켜기 전에는 꺼져 있어요. 요금제 사용량(5시간, 주간, 월간 창)은 Claude, Codex, Grok, GitHub
  Copilot에 계정마다 물어봐요. 아직 아무것도 돌리지 않은 계정도요(`pepo usage limits`,
  `pepo usage polling`).
- **세션 기록**: 에이전트 26개(orca가 읽는 것 전부)의 지난 세션을 보고, 대화 내용을 찾고, 그 세션이
  돌던 worktree에서 이어 하고, 휴지통으로 지워요. Claude의 하위 에이전트 기록은 부모 세션 아래에
  보여요(`pepo sessions`, `pepo search <낱말>`).

<p align="center">
  <img src="assets/screens/session-history.png" alt="Agent Session History. 지난 세션, 프로젝트, 브랜치, 지난 시간" width="100%">
</p>

- **계정**: Claude, Codex, OpenCode, Devin 로그인을 여러 개 두고, 에이전트가 도는 중에도 바꿔요
  (`pepo account`). 계정 하나가 폴더 하나예요. 로그인은 그 폴더에서 에이전트 자신의 로그인 명령이
  해요. 한도를 다 쓰면 스스로 다음 계정으로 바꾸게 할 수 있어요(`pepo account auto on`, 기본은
  꺼짐). Antigravity, Gemini, Grok, Cursor, Copilot은 누구로 로그인했는지만 보여 주고 아무것도 바꾸지
  않아요.
- **MCP 서버**: 목록은 하나이고 에이전트 11개에 닿아요(`pepo mcp`). 각 에이전트의 설정 파일에 그
  형식으로 써 주거나, 다리 명령으로 넘겨서 서버의 비밀 값이 pepo에만 남게 해요. HTTP 서버에는
  pepo가 직접 로그인(OAuth)할 수 있고, 잘 알려진 서버 21개를 이름으로 더할 수 있고
  (`pepo mcp catalog`), 프로젝트마다 켜고 끌 수 있어요.

## 키

모든 것이 팔레트에 있어요. `Ctrl+K`를 누르고 글자를 쳐요. `?`는 지금 있는 곳의 키를 보여 줘요.

| 키 | 하는 일 |
|---|---|
| `Ctrl+K` | 전부 찾기: 작업 공간, 에이전트, 봇, 화면, 설정 |
| `Ctrl+N` | 새 작업 공간 |
| `Ctrl+B` / `Ctrl+L` | 사이드바 / 오른쪽 패널 보이기, 숨기기 |
| `Tab` / `Shift+Tab` | 포커스 옮기기 |
| `Enter` | 커서가 있는 작업 공간이나 에이전트 열기 |
| `?` | 키 도움말 |
| `Ctrl+Q` | 앱 닫기 (데몬과 에이전트는 계속 돌아요) |

터미널 탭 안에서는 키가 그 안의 프로그램으로 가요. 그래서 pepo의 키는 `Ctrl+]` 다음에 눌러요.

| 키 | 하는 일 |
|---|---|
| `Ctrl+]` `k` | 전부 찾기 |
| `Ctrl+]` `w` | 새 작업 공간 |
| `Ctrl+]` `n` / `p` / `1`-`9` | 다음 탭 / 이전 탭 / 그 번호의 탭 |
| `Ctrl+]` `s` | 사이드바로 포커스 |
| `Ctrl+]` `b` / `l` | 사이드바 / 오른쪽 패널 보이기, 숨기기 |
| `Ctrl+]` `a` | 터미널을 전체 화면으로 붙이기 (`Ctrl+]`로 돌아와요) |
| `Ctrl+]` `o` | 끝난 워커를 닫지 않고 두기 |
| `Ctrl+]` `]` | 프로그램에 진짜 `Ctrl+]` 보내기 |
| `Ctrl+]` `q` | 앱 닫기 |

키는 모두 Settings > Shortcuts나 `~/.pepo/keybindings.json`에서 바꿀 수 있어요.

## 명령줄

앱이 하는 일은 모두 데몬을 거쳐요. `pepo` 명령으로도 같은 일을 할 수 있어요.

| 명령 | 쓰는 곳 |
|---|---|
| `pepo` | 앱 |
| `pepo doctor` | git, 에이전트 CLI, 터미널과 tmux 설정 확인 (읽기만 해요) |
| `pepo status` | 무엇이 돌고 있고 무엇이 나를 기다리는지 |
| `pepo project`, `pepo worktree`, `pepo terminal`, `pepo attach` | 프로젝트, worktree, 데몬의 터미널 |
| `pepo agent` | 에이전트 시작과 목록, 카탈로그, 상태 훅 |
| `pepo chat` | Claude, Codex, ACP 에이전트와의 채팅 |
| `pepo bot` | 봇, 봇의 채팅, 아이템, 그룹 방, 팀원 |
| `pepo orchestration` | 워커, 할 일, 확인 지점, 에이전트 메일 |
| `pepo automations`, `pepo connectors` | 예약, 이벤트, Slack / Telegram / GitHub / Linear |
| `pepo workspace` | source control, PR, 포트, 파일, 보드, 정리 |
| `pepo usage`, `pepo sessions`, `pepo search` | 토큰과 비용, 지난 세션, 대화 내용 찾기 |
| `pepo account`, `pepo mcp`, `pepo skills` | 제공자 계정, MCP 서버, 함께 들어 있는 스킬 |
| `pepo daemon` | 켜기, 끄기, 상태, 로그 |

## 구조

```
  pepo (TUI) ──┐
  pepo <cmd> ──┼── JSON-RPC over a Unix socket ──▶ pepo daemon ──▶ SQLite (~/.pepo)
  agents, bots ┘                                    │  agents, chats, bots, scheduler,
  calling `pepo`                                    │  connectors, git, usage
                                                    └──▶ pty host ──▶ your terminals
```

로직은 데몬에 있어요. 앱과 CLI는 데몬을 부르고 답을 그리기만 해요. 둘 사이의 약속(pydantic 모델,
RPC 메서드 표, 앞으로만 가는 SQL 마이그레이션)은 `src/pepo/contracts`에 있어요. 설계 문서는
[docs/](docs/) 폴더에 한국어로 있어요. HTML 문서라서 저장소를 받은 뒤 `docs/index.html`을
브라우저로 열어요.

## pepo와 orca

pepo는 [stablyai/orca](https://github.com/stablyai/orca)에서 시작했고, 일부러 orca를 가깝게 따라가요.
설계에서 고를 일이 생기면 기본 답은 "orca 커밋 `19f0a42`가 하는 대로, 터미널에 맞게"예요. 이름도
orca의 말을 그대로 쓰고, 저장소의 `orca.yaml` 훅도 읽어요. pepo는 따로 만든 프로젝트이고, orca나 그
만든 사람들과 관계가 없어요.

다른 점:

| | orca | pepo |
|---|---|---|
| 실행 형태 | 데스크톱 앱(Electron) | 터미널 앱 하나. tmux pane 안에서도 돌아요 |
| 언어 | TypeScript | Python 3.12 이상, Textual |
| 계정과 클라우드 | Orca 계정과 Orca Cloud 기능 | 없음. 계정도 클라우드도 없고 커넥터는 직접 연결 |
| 에디터와 브라우저 | 앱 안에 있음 | 없음. 내 `$EDITOR`와 내 브라우저를 써요 |
| 텔레메트리 | 익명 사용 데이터(끌 수 있음) | 없음 |
| 업데이트 | 자동 업데이트 | 알림만 주고, 원할 때 `pepo update` |
| OS | macOS, Windows, Linux, 모바일 앱 | macOS와 Linux |

orca의 표, 스키마, 글을 가깝게 옮긴 파일은 코드에 orca의 경로와 줄 번호를 적었어요. 그 파일들은
orca의 MIT 고지와 함께 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 적혀 있어요.

## 지원 환경

| | 지원 |
|---|---|
| macOS | 11 이상, Apple Silicon(arm64)과 Intel(x86_64) |
| Linux | x86_64와 arm64(aarch64), glibc 2.17 이상 |
| Python | 3.12, 3.13, 3.14 |
| 지원하지 않음 | Windows, WSL, Alpine/musl, 32비트 CPU |

새로 깔면 디스크를 약 450MB 써요. 거의 전부가 Claude Agent SDK예요. 채팅 화면에 쓰려고 Claude Code
CLI 사본을 함께 담고 와요. pepo 자신의 코드는 약 5MB예요.

## 지금 상태

pepo는 **0.1.0**, 처음 공개하는 버전이에요. 빠르게 만들었어요. 그게 무슨 뜻인지 그대로 적어요.

- **만들고 테스트한 것**: 위에서 둘러본 것 전부예요. 테스트는 약 2,800개이고 모두 대역으로 돌아요.
  진짜 모델, 진짜 GitHub, 진짜 Slack을 부르는 테스트는 없어요.
- **macOS, Apple Silicon에서 돌려 본 것**: 공개 전에 해 볼 수 있는 설치 방법(로컬 휠, uv, pipx, 설치
  스크립트)과 그 뒤의 짧은 동작 확인이에요. 목록은 [docs/INSTALL.md](docs/INSTALL.md)에 있어요. 앱은
  tmux 안과 밖에서 돌려 봤어요. 진짜 Claude Code와 Codex는 만드는 동안 짧은 실험에만 썼어요. 만든
  사람이 매일 쓰는 것은 이번 공개부터예요.
- **아직 확인하지 못한 것**: Linux는 CI 워크플로만 있고, 저장소를 공개하기 전에는 돌아간 적이
  없어요. 진짜 Intel Mac에서도 해 보지 못했어요(Rosetta의 x86_64 Python으로는 해 봤어요). 진짜
  계정을 더하고 바꾸는 것, 제공자의 진짜 사용량 API, 진짜 MCP 로그인, 진짜 GitHub PR에 쓰는 것,
  진짜 Linear 작업 공간은 대역으로만 확인했어요. 카탈로그의 에이전트 47개 중 만든 사람의 컴퓨터에
  깔린 것은 Claude Code, Codex, OpenCode, 옛 버전의 Antigravity뿐이에요. 나머지의 훅, 플러그인,
  세션 형식, 채팅 방언은 orca의 소스에서 옮기고, 각 에이전트의 진짜 형식으로 쓴 대역으로
  확인했어요. 진짜 Claude Code Agent Team은 돌려 보지 못했어요.
- **없는 것**: Discord(옵션은 있지만 "not available yet"이라고 답해요). Cursor, Gemini, Kimi, MiniMax,
  DeepSeek, ZCode, OpenCode Go, Muse, Antigravity의 요금제 사용량, 저장해 둔 Antigravity 계정 사이를
  바꾸기, 상태 훅에서 Hermes의 이름 붙은 프로필. 카탈로그의 17개는 훅이 없는 에이전트예요. 그런
  에이전트도 잘 뜨지만 pepo가 상태를 읽지 못해요.
- **일부러 뺀 것**: 앱 안의 브라우저와 에디터, 드래그 앤 드롭, 모바일 앱, Orca Cloud 기능,
  텔레메트리, 저절로 깔리는 업데이트.
- **다음**: ssh로 붙는 원격 호스트, 다른 git 호스트, Google, 로컬 웹훅.

날짜와 결정이 들어간 전체 목록은 [ROADMAP.md](ROADMAP.md)와 [CHANGELOG.md](CHANGELOG.md)(영어)에
있어요. 무언가 안 되면 그건 고칠 버그예요.
[이슈](https://github.com/TGoddessana/pepo/issues)로 알려 주세요.

## 기여하기

이슈와 PR을 환영해요. [CONTRIBUTING.md](CONTRIBUTING.md)(영어)에 준비 방법, CI가 돌리는 검사, 코드
구조, 그리고 꼭 지킬 규칙 하나가 있어요. 테스트와 실험은 진짜 환경을 건드리지 않아요. 보안 문제는
[SECURITY.md](SECURITY.md)를, 서로 지킬 것은 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)를 보세요.

## 라이선스

[MIT](LICENSE). orca에서 옮긴 부분은 orca의 MIT 라이선스를 따르고, 그 고지는
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 있어요.

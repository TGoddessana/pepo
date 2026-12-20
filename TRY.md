# 손맛 확인: tmux pane 안의 pepo 앱 하나

> In English: a hands-on checklist for trying pepo by hand on temp folders, written in Korean. For install and first run in English, see [README.md](README.md) and [docs/INSTALL.md](docs/INSTALL.md).

docs/06의 "쓸 만함" 기준 5가지와, 이번에 고친 tmux pane 안의 키, 입력, 화면을 직접 써 보는 순서예요.
pepo의 상태는 모두 임시 폴더에 저장돼요. `~/.pepo`, `~/pepo`, `~/.claude/settings.json`, `~/.claude/skills`는 건드리지 않아요.
pepo는 tmux 창을 나누지 않고 tmux 옵션도 바꾸지 않아요. 앱 하나가 지금 pane 안에서 떠요.
**tmux 설정은 바꾸지 않아도 돼요.** 바꾸면 더 좋아지는 것만 `pepo doctor`가 "선택"으로 알려 줘요.
진짜 Claude를 쓰므로 토큰이 조금 들어요. 짧은 프롬프트와 `--model haiku`를 권해요.

## 0. 준비

지금 쓰는 tmux에서 새 창을 열어요: `tmux new-window -n pepo-try`

(선택) doctor의 선택 설정을 넣었을 때를 보고 싶으면, 내 `~/.tmux.conf`는 그대로 두고 별도 서버로 해 봐요:

  ```sh
  cat > /tmp/pepo-try.tmux.conf <<'EOF'
  set -s extended-keys on
  set -s extended-keys-format csi-u
  set -as terminal-features ',xterm-ghostty:extkeys'
  set -as terminal-features ',xterm-ghostty:RGB'
  set -s set-clipboard on
  set -g focus-events on
  set -s escape-time 10
  EOF
  tmux -L pepo-try -f /tmp/pepo-try.tmux.conf new -s try
  ```

그 pane에서:

```sh
export PEPO_TRY=$(mktemp -d)
export PEPO_HOME=$PEPO_TRY/home PEPO_WORKSPACES=$PEPO_TRY/ws PEPO_SKILLS_HOME=$PEPO_TRY/skills
export PEPO_AGENT_HOME=$PEPO_TRY/agent-home
export PATH="$PWD/.venv/bin:$PATH"   # pepo 저장소 폴더에서 실행. 에이전트와 봇이 `pepo`를 부를 수 있게

# 시험용 저장소
git init -q $PEPO_TRY/repo && cd $PEPO_TRY/repo
printf 'def add(a, b):\n    return a - b\n' > calc.py
git add . && git commit -qm init

pepo daemon start
pepo project add $PEPO_TRY/repo
pepo doctor          # 읽기만 해요. 필요한 tmux 설정과 이유를 알려 줘요
```

- [ ] `pepo doctor`가 지금 tmux의 설정을 보여 줘요. 모자란 것은 warn이 아니라 info(선택)로 나오고, 없을 때 pepo에서 대신 쓰는 방법을 알려 줘요. tmux 설정은 바뀌지 않아요.
- [ ] 예전 pepo(tmux 배치 모드)를 쓴 tmux라면 "old tmux layout"이 보여요. `pepo doctor --undo-old-layout`이 지울 명령을 보여 주고 물어본 뒤 지워요. pane이나 세션을 닫는 명령은 보여 주기만 해요. 끝나면 창 크기를 바꿔도 `pepo tui reflow ... returned 2`가 더는 안 떠요.

폴더 신뢰: pepo는 자기가 만든 worktree에서 Claude를 띄울 때 그 폴더를 믿는다고 Claude 설정에 미리 써요(orca와 같아요).
쓰는 곳은 `$PEPO_AGENT_HOME/.claude.json`이고, `CLAUDE_CONFIG_DIR`가 있으면 그 폴더예요(그러면 진짜 설정에 써져요).
이 시험에서는 그 파일이 임시 폴더라 Claude가 읽지 않아서, 새 worktree에서 "이 폴더를 믿나요?" 창이 그대로 떠요.
그때 사이드바에는 `blocked`로 보이고, 터미널 탭에서 Enter로 승인하면 이어서 진행돼요.
끄려면 `$PEPO_HOME/settings.json`에 `{"agent_workspace_trust": false}`를 써요.

## 1. tmux pane 안의 앱 하나

```sh
pepo
```

- [ ] 지금 pane 안에 사이드바 | 탭 | 오른쪽 패널이 한 앱으로 떠요. tmux 창은 나뉘지 않아요.
- [ ] 창 폭을 줄이면 패널, 사이드바 순서로 접혀요. 패널 탭 줄은 두 줄로 접히지 않고 한 줄로 옆으로 움직여요(`‹` `›`).
- [ ] tmux prefix(`Ctrl+B` 등)는 tmux가 그대로 가져가요. pepo 쪽은 `Ctrl+]` `b`(사이드바), `Ctrl+]` `l`(패널), `Ctrl+]` `k`(검색)로 열고 닫아요.
- [ ] `?`로 도움말을 열면 `^] b`, `^] l` 줄이 보여요.

## 2. worktree 여러 개에서 Claude 동시 실행, 키, 상태와 알림

`Ctrl+N`을 두 번 눌러요.
- 이름: `fix-add`, 에이전트: claude, 메모: "calc.py add 고치기"
- 이름: `docs`, 에이전트: claude

각 터미널 탭에서 짧게 부탁해요. 예: "calc.py를 고치고 python으로 확인해 줘".

- [ ] **줄바꿈**: Claude 입력창에서 `Ctrl+J`는 줄바꿈, Enter는 전송이에요. tmux 설정 없이 돼요(Claude Code, Codex와 같은 키).
- [ ] (참고) Shift+Enter는 tmux가 바깥 터미널의 `extkeys`를 알 때만 pepo까지 와요. Ghostty는 기본으로 아니라서 Enter와 같아요. pepo는 이걸 되살릴 수 없어서 `Ctrl+J`를 써요.
- [ ] **한글**: 조합 중인 글자가 Claude 입력창의 커서 자리에 보여요.
- [ ] **Esc**로 Claude 작업을 멈출 때 바로 반응해요.
- [ ] **붙여넣기**: 여러 줄을 붙여 넣으면 한 번에 들어가고 줄마다 전송되지 않아요.
- [ ] **Ctrl+C**, **Tab**, **Shift+Tab**(Claude 모드 전환)이 Claude에 그대로 가요.
- [ ] **색**: Claude 화면의 색이 바깥 터미널에서 보는 것과 같아요(트루컬러).
- [ ] **이모지**: 👍🏽, 🇰🇷가 들어간 줄의 칸이 밀리지 않아요.
- [ ] **마우스**: 사이드바 줄과 패널 줄을 클릭하면 골라지고, 목록에서 휠 스크롤이 돼요.
- [ ] **사이드바로 만들기**: `BOTS`와 `PROJECTS` 옆 `+`를 누르면 New bot, New group, New workspace, Add project가 나와요. 프로젝트 줄의 `+`는 그 프로젝트의 New workspace를 바로 열고, 펼친 봇 아래 `+ New chat`은 그 봇과 새 채팅을 열어요. 줄을 골라도 글자가 옆으로 밀리지 않아요. 키보드로는 `Space`가 접고 펴기, `+`가 만들기예요.
- [ ] **프로젝트 추가**: Add project를 누르면 폴더 탐색기가 떠요. git 저장소가 맨 위에 모이고, `Enter`는 저장소면 추가하고 일반 폴더면 들어가요. `왼쪽`은 위 폴더, `오른쪽`은 저장소 안으로도 들어가기예요. 글자를 치면 걸러지고, `~`나 `/`로 시작하면 그 경로로 가요. 이미 추가한 저장소는 `added`로 보여요.
- [ ] **Claude 안 스크롤**: 긴 대화에서 Claude 탭 위에 마우스 휠을 굴리면 Claude가 자기 대화를 위로 올려 보여 줘요(머리줄도 다시 보여요).
- [ ] **셸 스크롤백**: 셸 탭에서 `seq 500`을 친 뒤 휠을 위로 굴리거나 Shift+PgUp(맥: Shift+Fn+↑)을 누르면 지나간 줄이 보이고 오른쪽 위에 `↑ N lines · Esc to return`이 떠요. Esc나 아무 글자를 치면 맨 아래로 돌아와요.
- [ ] **창 크기**: tmux pane을 나누거나 줄여도 Claude 화면이 새 크기로 다시 그려져요.
- [ ] 사이드바의 에이전트 줄이 working, 권한 대기(노란 !), done으로 2초 안에 바뀌어요.
- [ ] 끝나면 데스크톱 알림이 와요.
- [ ] (선택) 내 status-right에 Needs you 개수 넣기: `set -ag status-right '#(n=$(pepo status --needs-count); [ "${n:-0}" -gt 0 ] && echo "! $n need you ")'`. 권한을 기다리면 `! N need you`가 떠요. tmux 서버의 PATH에 pepo가 없으면 전체 경로를 써요.

## 3. 전체 화면 attach와 클립보드

- [ ] Claude 탭에서 `Ctrl+]` `a`를 누르면 전체 화면 attach로 바뀌어요. `Ctrl+]`로 돌아오면 pepo 화면이 그대로이고, Shift+Enter가 여전히 줄바꿈이에요.
- [ ] **복사**: pepo 터미널 탭 안의 Claude에서 복사하면(Claude의 복사 기능) 그대로 붙여넣을 수 있어요. pepo가 `pbcopy`로 직접 넣어서 tmux `set-clipboard`와 상관없어요.

## 4. 봇: Home Chat, 아이템, 워커, Needs you

```sh
pepo bot create scout --purpose "calc 저장소의 버그를 맡아 고치는 봇" --model haiku
```

- [ ] 사이드바 BOTS에 scout가 생겨요. 고르면 가운데에 scout의 Home Chat이 열려요.
- [ ] **화면에서 만들기**: `BOTS` 옆 `+`의 New bot은 지금 화면 위에 창으로 떠요. 이름만 적고 Create를 누르면 창이 닫히고, 봇이 Home Chat에서 먼저 인사하며 질문 하나를 해요. `Template`(`Ctrl+T`)에서 고르면 이름과 하는 일이 채워져요.
- [ ] **연결 카드**: 새 봇에게 "팀이 Slack에서 너한테 물어볼 수 있게 해 줘"라고 하면 채팅에 Connect Slack 카드가 떠요. `s`로 건너뛰면 봇이 그 없이 이어서 말하고, `c`로 연결하면 이어서 일해요. 토큰은 채팅에 남지 않아요. 카드 없이 연결하려면 오른쪽 Connectors 패널의 `+ Connect a service`를 눌러요.

Home Chat에 이렇게 보내 봐요.

> calc 저장소의 add 버그를 아이템으로 만들고, 고치기 전에 어느 방식으로 고칠지 나에게 물어봐. 답을 받으면 워커를 새 worktree에서 띄워서 고쳐.

- [ ] 오른쪽 Home 패널 NEEDS YOU에 질문이 떠요. 고르면 아이템 창이 열리고, 답을 고를 수 있어요.
- [ ] 답하면 아이템이 In progress로 바뀌고, 봇이 다시 움직여요.
- [ ] 봇이 띄운 워커가 사이드바에서 scout 아래에 들여쓰기돼요.
- [ ] 도구 권한을 물으면 채팅 안에 승인 카드가 떠요. `y`(한 번), `a`(이번 세션), `n`(거부)로 답해요.
- [ ] 봇이 `pepo ...` 명령 하나만 실행할 때는 카드 없이 바로 돌아요. `;`, `&&`, `|`, `>` 같은 것이 붙으면 다시 물어요.
- [ ] Home 패널의 "2m" 같은 시간이 2분쯤 지나면 바뀌어요. 그동안 고른 줄과 스크롤은 그대로예요.
- [ ] `Ctrl+]` `k`에서 "Activity"로 인박스를 열 수 있어요.

## 5. 오케스트레이션 스킬

스킬을 임시 폴더에 설치하고, 시험 저장소 안에서 Claude가 읽도록 연결해요(사용자의 `~/.claude/skills`는 그대로).

```sh
pepo skills install pepo-orchestration pepo-cli --agent claude
mkdir -p $PEPO_TRY/repo/.claude/skills
ln -s $PEPO_SKILLS_HOME/pepo-orchestration $PEPO_SKILLS_HOME/pepo-cli $PEPO_TRY/repo/.claude/skills/
git -C $PEPO_TRY/repo add .claude && git -C $PEPO_TRY/repo commit -qm "pepo skills"
```

새 작업 공간 `coord`(claude)를 만들고, 터미널에서 이렇게 부탁해요.

> pepo-orchestration 스킬로 워커 2개를 띄워서 하나는 calc.py에 sub 함수를, 하나는 README를 쓰게 하고, 결과 메일을 받으면 요약해 줘.

- [ ] 사이드바에 워커 2개가 coord 아래로 들여쓰기돼요. worktree 카드도 2개 생겨요.
- [ ] 워커가 끝나면 coord 터미널에 메일 줄이 들어오고, 머리줄에 `in worktree <이름>`이 보여요. coord가 요약해요.
- [ ] 다른 pane에서 `pepo orchestration worker-list`를 하면 `worktree=<이름>`이 보여요.

## 6. 닫았다 열기, 데몬 다시 켜기

- [ ] `Ctrl+Q`로 pepo를 닫았다가 같은 pane에서 `pepo`를 다시 켜요. 에이전트와 봇이 그대로예요. 쉘에서 Shift+Enter를 눌러도 이상한 글자(`^[[13;2u`)가 안 나와요.
- [ ] Claude가 일하는 중에 다른 pane에서 `pepo daemon stop`을 해요. "N terminal(s) keep running"이 나와요. `pepo`를 다시 켜면 Claude 화면이 그대로 보이고 바로 입력할 수 있어요.
- [ ] 봇, 아이템, 그룹, 채팅 기록, worktree도 남아요. 데몬이 꺼진 동안 끝난 터미널은 종료 코드와 함께 exited로 보여요.
- [ ] 터미널까지 모두 끝내려면 `pepo daemon stop --all`을 써요.

pepo를 `kill -9`로 죽이면 pane에 키 모드가 남을 수 있어요. 그때는 쉘에서 `printf '\033[>4m'`로 되돌려요.

## 7. P4 작업 공간 도구

### 계정 없이 재현하기

pepo 소스 폴더에서 아래 명령을 실행해요. 위에서 준비한 실습용 저장소와 별도로 임시 HOME, DB, 저장소와 로컬 bare 원격을 만들어요. GitHub CLI와 AI 응답은 테스트 대역으로 제공해요. tmux가 설치되어 있으면 별도 서버에서 두 가지 화면 흐름도 실행해요.

```sh
(
  unset TMUX TMUX_PANE NO_COLOR
  export PEPO_HOME="$(mktemp -d)" PEPO_NO_CLIPBOARD=1
  .venv/bin/pytest -q tests/test_p4_*.py tests/e2e/test_p4_workspace.py
)
```

### 화면에서 확인하기

위 0절의 시험용 프로젝트로 돌아와서 새 worktree 두 개를 만들어요. 팔레트는 `Ctrl+K` 또는 터미널에서 `Ctrl+]` 다음 `k`로 열어요. 오른쪽 패널에서는 해당 탭의 Open을 눌러요.

1. **Explorer**에서 `n`으로 `실험 파일.txt`를 만들고 Enter로 외부 편집기를 열어 저장해요. `/`로 찾고 `c`와 `a`로 상대·절대 경로를 복사해요. `h`, `i`, `g`로 숨김·무시·변경 필터를 확인해요. `m`으로 이름을 바꾸고 `x`를 누른 다음 Esc로 삭제를 취소해요.
2. **Source Control**에서 Untracked 행을 선택하고 `Ctrl+S`로 올려요. 같은 파일을 다시 수정하면 Staged와 Unstaged에 각각 보여요. 다른 worktree로 이동해 같은 변경이 없는지 확인해요. 두 군데를 멀리 떨어뜨려 수정한 텍스트 파일에서는 `Ctrl+J/K`로 블록을 옮기고 Hunk로 하나만 올렸다 내려요. Discard는 시험용 변경만 골라 먼저 취소해 봐요.
3. **노트**는 diff에서 Shift와 방향키로 같은 쪽의 여러 줄을 선택하고 `Ctrl+N`으로 작성해요. Notes에서 수정하고 파일을 외부에서 바꿔 Stale과 전송 거부를 확인해요. 새 노트는 같은 작업 공간의 실행 중인 에이전트를 골라 보내요. 실제 에이전트로 보내면 코드가 전달되고 사용료가 들 수 있어요.
4. **Git & Source Control**에서 에이전트와 모델을 고르고 AI draft를 실행해요. Esc로 취소한 뒤 다시 생성하고, 편집 중 `Ctrl+G`로 재생성해요. 메시지를 수정하고 `Ctrl+S`로 커밋해요. Compare에는 시험용 기본 브랜치를 지정해요.
5. **Pull requests와 Checks**의 원격 변경은 위 자동 테스트에서 재현할 수 있어요. 별도 시험용 GitHub 저장소를 연결한 경우에만 Sync에서 게시하고 PR의 기준 브랜치와 Draft를 확인한 뒤 생성해요. Checks에서 실패한 작업의 로그와 링크, Send failure, Rerun failed 결과를 확인해요. PR 생성이 실패해도 앞선 push는 남을 수 있어요.
6. **Ports**는 시험용 worktree에서 `python3 -m http.server 0 --bind 127.0.0.1`을 실행하고 열어요. 서버가 출력한 포트와 PID, 프로젝트를 대조하고 Enter로 열어요. 방금 실행한 서버만 `x`와 `yes`로 종료해요. 목록에서 사라지는지 확인해요.
7. **Workspace Board**에서 좌우로 열 이동, `p`로 고정, `s`로 정렬, `g`로 묶기, `/`로 검색하고 Enter로 돌아가요. 데몬을 다시 켠 뒤에도 카드 위치와 노트가 남는지 확인해요.
8. **Workspace Cleanup** 화면은 규칙을 켜지 않아도 열 수 있어요. 고정한 작업 공간과 변경이 남은 작업 공간이 보호되는지 확인해요. Space로 하나 또는 `a`로 보이는 추천을 선택하고 `x`로 경로와 브랜치 영향을 읽어요. Esc는 취소예요. `y`는 폴더를 지우므로 버려도 되는 시험용 경로인지 확인해요. 실행 후 항목별 결과와 사이드바, 탭을 대조해요.

### 2026-12-20에 더한 것 확인하기

모두 시험용 프로젝트에서 해요. 켜 둔 정리 규칙은 이제 스스로 지워요. 실제 일에 쓰는 프로젝트에서는 규칙을 켜기 전에 9번의 미리 보기부터 보세요.

1. **Sync 메뉴**: 로컬 bare 원격을 하나 달고(`git init --bare ../remote.git && git remote add origin ../remote.git`) Publish Branch로 올려요. 다른 복제본에서 같은 줄을 고쳐 push한 다음 Pull을 누르면 "merge in progress · 1 conflict(s)"가 보여요. 파일을 고치고 Resolved를 누른 뒤 Sync 맨 위의 Continue merge를 골라요. 다시 만들어 이번에는 Abort merge를 골라 원래대로 돌아오는지 봐요.
2. **그림과 인코딩**: 작은 PNG 하나와 `printf '\xb0\xa1\n' > legacy.txt`(cp949 "가")를 만들어요. 그림은 형식과 크기가, 글 파일은 "Decoded as cp949"가 보여요. More의 Encoding에서 latin-1을 골라 글이 깨져 보이는지, auto로 돌아오는지 확인해요.
3. **큰 패치**: 수천 줄짜리 파일의 처음과 끝을 고치고 `Ctrl+D`로 다음 쪽에 가서 Hunk로 끝쪽 블록만 올려요. `git diff --cached`에 그 블록만 있어야 해요.
4. **노트 따라가기**: 줄 노트를 붙인 뒤 그 파일 맨 위에 줄을 몇 개 넣어요. Notes에 Moved와 새 줄 번호가 보여요. 노트를 붙인 줄 자체를 고치면 Stale이 돼요.
5. **브랜치 이름**: Sync의 Rename branch에 이름을 넣어 바꿔요. 이름을 비우면 설정한 생성 에이전트가 변경 내용으로 이름을 지어요(실제 에이전트면 사용료가 들 수 있어요).
6. **생성 에이전트**: Settings의 Git & Source Control에서 Generation agent 버튼을 눌러 목록을 보고, Model 버튼으로 그 에이전트가 답한 모델 목록을 봐요. 설치하지 않은 에이전트는 내장 목록과 이유가 나와요. `pepo workspace assist models claude --refresh`도 같은 답을 줘요.
7. **Explorer**: `s`로 파일 안을 찾고 Enter로 그 줄에서 편집기를 열어요. 결과에서 `C`, `w`, `e`를 눌러 봐요. 시험용 파일에 `x`와 `yes`를 입력해 휴지통으로 보내고 `u`로 되돌려요.
8. **보드**: `c`로 상태를 하나 추가하고, Space로 카드 둘을 표시해 좌우 키로 함께 옮겨요. `a`, `h`, `f`를 겹쳐 눌러 필터가 제목 줄에 쌓이는지 봐요. Linear를 봇에 연결해 두었다면 `l`로 시험용 이슈를 연결하고 카드를 옮겨 이슈 상태가 바뀌는지, Linear에서 상태를 바꾸고 `y`를 눌러 카드가 따라오는지 확인해요. 실제 이슈가 바뀌니 시험용 팀에서만 해요.
9. **정리 규칙**: `pepo workspace board preview --data '{"project_id":"<id>","policy":{"mode":"custom","rules":{"merged":true}}}'`로 지워질 것을 미리 봐요. 아무것도 지우지 않아요. 정리 화면에서 보호된 줄에 `f`를 누르면 잃는 것이 나오고, 작업 공간 이름을 그대로 입력해야 지워져요. `A`와 `y`로 보관하고 `v`에서 `u`로 되살려요. `R`은 켜 둔 규칙을 지금 돌리고 `t`는 지난 실행을 보여 줘요.
10. **재접속**: Source Control을 연 채 다른 터미널에서 `pepo daemon stop`과 `pepo daemon start`를 해요. 화면이 닫히지 않고 몇 초 뒤 새로 읽어요.

## 8. P5: 에이전트 카탈로그, 사용량, 세션, 계정, MCP

0절의 임시 폴더 그대로 해요. `PEPO_AGENT_HOME`이 임시 폴더라서 이 절의 명령은 진짜 `~/.claude`, `~/.codex`를 읽지도 쓰지도 않아요. 그래서 사용량과 세션 목록은 이 시험에서 띄운 에이전트 것만 나오거나 비어 있어요. 진짜 기록으로 보는 방법은 절 끝에 있어요.

1. **카탈로그**: `pepo agent catalog --installed`로 이 컴퓨터에 깔린 에이전트를, `pepo agent catalog`로 47개 전체를 봐요. `pepo agent show codex`는 채팅 방식, 고를 수 있는 권한, 이어 하기, 상태 훅을 보여 줘요. Settings의 Agents에서도 같은 줄이 보여요. ACP 에이전트가 깔려 있으면 `pepo agent models <id>`가 그 에이전트의 모델 목록을 보여 줘요(에이전트를 잠깐 띄워 물어보고 끝내요, 프롬프트는 보내지 않아요).
2. **Codex 채팅**(Codex가 깔려 있고 로그인돼 있을 때): 새 에이전트를 만들 때 Codex와 Chat을 골라요. 답이 채팅 말풍선으로 나오고, 권한을 Ask로 두고 파일을 만들라고 하면 승인 카드가 떠요. 사용료가 드니 짧게 해요.
3. **상태 훅**: `pepo agent hooks status`를 봐요. 29개 에이전트가 나와요. Claude, Codex, OpenCode, OpenCode 2, MiMo Code, Pi, OMP는 `per-run`이에요(실행할 때만 붙이고 그 에이전트의 설정 파일은 건드리지 않아요). 다른 22개는 `pepo agent hooks install <agent>`를 해야만 그 에이전트의 설정에 쓰고, `pepo agent hooks remove <agent>`로 pepo가 쓴 것만 지워요.
4. **사용량**: `pepo usage enable claude` 다음 `pepo usage`. 처음에는 꺼져 있어요. `pepo usage stats`는 pepo가 띄운 에이전트 수와 일한 시간을, `pepo usage limits`는 요금제 사용량을 보여 줘요. `pepo usage polling`은 pepo가 제공자에게 직접 물어보는지를 보여 주는데, 이 시험의 임시 홈에서는 "This pepo runs on a sandbox agent home: no provider is asked."라고 나오고 아무 데도 묻지 않아요. Settings의 Stats & Usage가 같은 화면이에요.
5. **세션 기록**: `pepo sessions`는 지난 세션을, `pepo sessions index on` 뒤의 `pepo search <낱말>`은 대화 내용을 찾아요. `repo:<이름>`, `path:<글>`, `"따옴표 문구"`를 섞을 수 있어요. 앱에서는 팔레트의 Agent Session History예요. Enter로 대화를 읽고 이어 하기를 누르면 그 세션이 돌던 worktree에서 다시 열려요. `Ctrl+D`는 확인을 받고 그 세션을 휴지통으로 옮겨요(CLI는 `pepo sessions delete <id>`). Claude 세션에서 `Ctrl+U`는 하위 에이전트 기록을 보여 줘요. 목록에는 orca가 읽는 26개 에이전트의 세션이 나와요.
6. **계정**: `pepo account list`가 지금 로그인을 보여 줘요. `pepo account add claude --print`는 계정 폴더를 만들고 실행할 로그인 명령만 보여 줘요(실행하지 않아요). 진짜로 더하려면 `--print` 없이 해요. 그러면 Claude 자신의 로그인이 그 폴더에서 돌아요. `pepo account select claude <이메일>`로 바꾸면 쉬는 터미널 에이전트는 새 계정으로 다시 열리고, 일하는 에이전트는 붙잡아 두고 알려 줘요. `pepo account select claude default`로 돌아와요. OpenCode와 Devin도 같은 방식이에요(`pepo account add opencode`). `pepo account auto`는 한도에서 자동으로 바꾸는 기능의 상태예요(기본 꺼짐).
7. **MCP 서버**: `pepo mcp add docs -- npx -y some-docs-mcp`처럼 더하고 `pepo mcp list`를 봐요. 파일은 `$PEPO_AGENT_HOME` 아래 에이전트별 설정에 그 에이전트의 형식으로 써져요(`cat $PEPO_AGENT_HOME/.claude.json`, `cat $PEPO_AGENT_HOME/.codex/config.toml`). `pepo mcp disable docs --agent codex`, `pepo mcp rm docs`로 pepo가 쓴 것만 사라지는지 확인해요. `pepo mcp catalog`는 이름으로 더할 수 있는 서버 21개를 보여 줘요. `pepo mcp add docs --bridge -- npx -y some-docs-mcp`처럼 `--bridge`를 주면 에이전트 설정에는 `pepo mcp connect ...` 한 줄만 들어가고 명령과 환경 값은 pepo에 남아요.

진짜 기록으로 보려면 `PEPO_AGENT_HOME`만 풀고(`unset PEPO_AGENT_HOME`) 데몬을 다시 켜요. 그러면 4번과 5번은 진짜 `~/.claude`, `~/.codex`와 다른 에이전트 폴더의 기록을 읽기만 해요. 이때부터는 요금제 사용량도 15분마다 제공자에게 물어봐요: Claude, Codex, Grok은 그 로그인 토큰을 읽어 요청 하나에 쓰고(macOS는 키체인 접근을 물을 수 있어요), Copilot은 `gh`가 물어요. 원하지 않으면 먼저 `pepo usage polling off`를 해요(Claude 요청을 꺼요). Codex, Grok, Copilot은 Settings > Agents에서 그 에이전트를 Off로 두면 묻지 않아요. 6번의 계정 폴더는 `$PEPO_HOME/accounts`에 생겨요. 7번은 진짜 에이전트 설정에 쓰니 이 상태에서는 하지 마세요.

## 정리

```sh
pepo daemon stop --all     # 터미널과 pty host까지 끝내요
rm -rf "$PEPO_TRY"
tmux -L pepo-try kill-server 2>/dev/null   # 0-B를 썼다면
```

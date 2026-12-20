# 메모리 벤치마크: pepo vs orca

같은 작업을 시켰을 때 pepo와 원본 orca가 메모리를 얼마나 쓰는지 재요. 누구나 다시 돌릴 수 있게 스크립트를 그대로 둬요.

## 결과 (2026-12-11, 앱 하나)

- 환경: Apple M1, 16GB, macOS 26.6.2
- 비교 대상: orca v1.4.304 공식 릴리스(기준 커밋 19f0a42에 가장 가까운 릴리스), pepo `one-app` 브랜치(tmux 배치 모드를 지운 뒤, pty host 포함)
- 값: 각 3번 잰 중앙값. 활동 모니터가 보여 주는 메모리(phys_footprint)이고, 괄호 안은 RSS예요.
- orca 값은 같은 날 앞서 잰 값을 그대로 썼어요(받아 둔 orca 빌드가 없어서 다시 재지 않았어요). pepo만 다시 쟀어요.

| 상황 | pepo | orca | 줄어든 메모리 |
|---|---|---|---|
| A. 대기 (프로젝트 1개) | 88MB (116) | 695MB (1,281) | 87% |
| B. worktree 2개, 터미널 4개 | 101MB (138) | 1,006MB (1,468) | 90% |
| C. 터미널 12개 | 103MB (141) | 882MB (1,351) | 88% |
| D. 터미널 12개, 탭 8개를 한 번씩 열어 봄 | 106MB (143) | 1,483MB (1,464) | 93% |

- 프로세스: pepo는 데몬(36~38MB), 앱(52~58MB), 터미널이 있으면 pty host(약 10MB)로 2~3개예요. orca는 8~9개예요.
- pty host는 데몬을 다시 켜도 터미널(Claude)이 살아 있게 하는 프로세스예요. 터미널 수와 상관없이 약 10MB이고, 터미널이 없으면 뜨지 않아요.
- 시작: `pepo`를 친 뒤 사이드바가 그려질 때까지 0.3초(tmux pane 안에서, 데몬은 이미 켜짐).
- pepo는 3번 모두 ±1MB 안이었어요. orca는 탭을 열 때 GPU 프로세스가 출렁여서 D가 1,100~1,525MB 사이였어요.
- 설치 크기: orca 앱 649MB(받는 파일 271MB). pepo는 코드와 라이브러리 약 45MB에 Python 60MB예요. Claude Agent SDK가 함께 담고 오는 Claude CLI 사본 393MB는 뺐어요(pepo는 사용자의 `claude`를 먼저 써요).

### 다시 잰 값 (2026-12-20, 0.1.0)

P4와 P5가 들어간 뒤 `bench/bench_pepo.sh`를 한 번 돌린 값이에요(같은 Apple M1, Python 3.14). orca는 다시 재지 않았어요. 위 표의 orca 값과 견주면 돼요.

| 상황 | pepo (phys_footprint, 괄호는 RSS) | 프로세스 |
|---|---|---|
| A. 대기 (프로젝트 1개) | 123MB (151) | 2 |
| B. worktree 2개, 터미널 4개 | 133MB (171) | 3 |
| C. 터미널 12개 | 135MB (173) | 3 |
| D. 터미널 12개, 탭 8개를 한 번씩 열어 봄 | 137MB (175) | 3 |

- 12월 11일보다 약 30~35MB 늘었어요. 데몬이 53~54MB, 앱이 70~73MB, pty host가 약 10MB예요.
- 시작은 0.5초였어요(데몬이 이미 켜진 상태에서 사이드바가 그려질 때까지).
- 한 번만 잰 값이라 중앙값이 아니에요. README의 숫자는 이 표에서 가져왔어요.

### 이전 측정과 비교 (tmux 배치 모드가 있던 6e2eace)

| 상황 | tmux 배치 모드 | 그때 인라인 모드 | 지금 앱 하나 |
|---|---|---|---|
| A | 144MB | | 88MB |
| D | 247MB | 96MB | 106MB |

tmux 배치 모드는 pane마다 Python 앱이 떠서(사이드바, 패널, 가운데, stash) 4~13개 프로세스였어요. 지금 D가 그때 인라인보다 10MB 많은 것은 pty host 몫이에요.

## 무엇을 재나

- 두 도구 모두 AI 에이전트 없이 셸 터미널만 써요. 에이전트 CLI의 메모리는 둘 다 같아서 비교에서 빼요.
- 셸과 그 안에서 도는 프로그램, 잠깐 떴다 사라지는 도구(git, ps, codesign)는 양쪽 모두 빼요.
- pepo: 데몬, 앱 하나(터미널은 앱 안의 pyte 위젯), pty host(데몬 소켓 옆의 pidfile로 찾음)
- orca: 메인, 렌더러, GPU, 유틸리티 헬퍼, 사이드카, 터미널 호스트

## 다시 돌리기

```sh
bench/fetch_orca.sh            # orca 공식 빌드를 bench/app에 받기 (gh CLI 필요)
bench/run_all.sh 3             # 두 도구를 번갈아 3번씩, 끝나면 중앙값 출력
```

- `bench_pepo.sh`는 별도 tmux 서버(`-L pepo-test-bench`)의 pane 하나에서 앱을 띄우고, 임시 `PEPO_HOME`을 써요. 끝에 `pepo daemon stop --all`로 터미널과 pty host까지 끝내요.
- `bench_orca.sh`는 임시 HOME과 `--user-data-dir`, `ORCA_USER_DATA_PATH`로 사용자 환경과 떼어 놓아요. 텔레메트리는 끄고(`DO_NOT_TRACK`, `ORCA_TELEMETRY_DISABLED`), 로그인 키체인은 쓰지 않아요(`--use-mock-keychain`).
- macOS 앱 설정 파일은 HOME과 상관없이 진짜 `~/Library/Preferences`에 써져요. 측정 전에 없던 파일이면 끝날 때 지워요.
- orca는 실행 중에 `github.com/stablyai/orca`에서 git으로 받는 동작이 있어요(네트워크 사용).
- 결과는 `bench/runs/<시각>/`에 JSON 줄로 남아요(git 제외).

## 파일

| 파일 | 하는 일 |
|---|---|
| `measure.py` | 프로세스 트리의 RSS, phys_footprint, CPU 시간 합계 |
| `bench_pepo.sh` | pepo 시나리오 A~D |
| `bench_orca.sh` | orca 시나리오 A~D (CLI로 저장소, worktree, 터미널을 만듦) |
| `open_tab.py` | pepo 레이아웃에서 특정 탭을 열기 (D, E 시나리오) |
| `wt_path.py` | orca CLI 출력에서 worktree 경로 꺼내기 |
| `fetch_orca.sh`, `run_all.sh`, `summarize.py` | 받기, 반복 실행, 중앙값 |

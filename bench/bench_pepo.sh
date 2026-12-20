#!/bin/zsh
# pepo memory bench: the one pepo app in a pane of a throwaway tmux server (-L pepo-test-bench).
# Prints JSON lines per scenario.
# Needs tmux and `uv sync` in this checkout. Temp PEPO_HOME; nothing outside it is touched.
set -u
B=${0:A:h}
T=$(mktemp -d)
export PEPO_HOME=$T/home PEPO_WORKSPACES=$T/ws PEPO_SKILLS_HOME=$T/sk PEPO_AGENT_HOME=$T/ah
export PEPO_SOCKET=$T/s.sock PEPO_NO_NOTIFY=1
export PATH=${0:A:h:h}/.venv/bin:$PATH   # this checkout's pepo
unset TMUX TMUX_PANE PEPO_CALLER PEPO_CALLER_TOKEN
SOCK=pepo-test-bench
tm() { tmux -L $SOCK -f /dev/null "$@"; }
m() { python3 $B/measure.py pepo $PEPO_HOME $SOCK | python3 -c "import json,sys;d=json.load(sys.stdin);d['scenario']='$1';print(json.dumps(d,ensure_ascii=False))"; }

git init -q $T/repo && git -C $T/repo -c user.name=b -c user.email=b@example.invalid commit -q --allow-empty -m init
pepo daemon start >/dev/null
PRJ=$(pepo project add $T/repo | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')

ENVS=(-e PEPO_HOME=$PEPO_HOME -e PEPO_WORKSPACES=$PEPO_WORKSPACES -e PEPO_SOCKET=$PEPO_SOCKET -e PEPO_NO_NOTIFY=1 -e "PATH=$PATH")
tm new-session -d -s bench -x 200 -y 50 "${ENVS[@]}" zsh -f
sleep 0.5
T0=$(python3 -c 'import time;print(time.time())')
tm send-keys -t bench "pepo" Enter
# startup: until the sidebar shows PROJECTS
for i in $(seq 1 100); do
  tm capture-pane -p -t bench:0.0 2>/dev/null | grep -q PROJECTS && break; sleep 0.05
done
echo "{\"scenario\":\"startup\",\"seconds\":$(python3 -c "import time;print(round(time.time()-$T0,2))")}"
sleep 8; m "A idle (1 project)"

W1=$(pepo worktree create --project $PRJ --name w1 --no-setup | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
W2=$(pepo worktree create --project $PRJ --name w2 --no-setup | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
for w in $W1 $W1 $W2 $W2; do pepo terminal create --worktree $w >/dev/null; done
sleep 3; python $B/open_tab.py main $W1 0
sleep 6; m "B 2 worktrees, 4 terminals (1 shown)"

for i in $(seq 1 8); do w=$([ $((i % 2)) = 0 ] && echo $W1 || echo $W2); pepo terminal create --worktree $w >/dev/null; done
sleep 3; python $B/open_tab.py main $W1 0
sleep 6; m "C 12 terminals (1 shown)"

for i in 0 1 2 3; do python $B/open_tab.py main $W1 $i; sleep 1; done
for i in 0 1 2 3; do python $B/open_tab.py main $W2 $i; sleep 1; done
sleep 6; m "D 12 terminals, 8 tabs opened"

tm kill-server 2>/dev/null
pepo daemon stop --all >/dev/null
rm -rf $T

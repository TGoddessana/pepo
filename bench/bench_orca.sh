#!/bin/zsh
# orca memory bench with an isolated HOME and user-data-dir. Same scenarios as bench_pepo.sh.
# The app comes from fetch_orca.sh (bench/app/Orca.app) or ORCA_APP. Telemetry off (DO_NOT_TRACK,
# ORCA_TELEMETRY_DISABLED), no login keychain (--use-mock-keychain). macOS writes the app's
# defaults to the real ~/Library/Preferences whatever HOME says; removed at the end if new.
set -u
B=${0:A:h}
APP=${ORCA_APP:-$B/app/Orca.app}
PLIST=$HOME/Library/Preferences/com.stablyai.orca.plist
[ -e $PLIST ] && HAD_PLIST=1 || HAD_PLIST=0
OH=$(mktemp -d)
W=$OH/bench   # scratch files of this run
mkdir -p $W
mkdir -p $OH/ud
REAL_HOME=$HOME
export HOME=$OH DO_NOT_TRACK=1 ORCA_TELEMETRY_DISABLED=1 ORCA_USER_DATA_PATH=$OH/ud
unset TMUX TMUX_PANE
O=$APP/Contents/Resources/bin/orca
m() { python3 $B/measure.py orca $APP | python3 -c "import json,sys;d=json.load(sys.stdin);d['scenario']='$1';print(json.dumps(d,ensure_ascii=False))"; }
j() { python3 -c "import json,sys;d=json.load(sys.stdin);print(eval(sys.argv[1]))" "$1"; }

git init -q $OH/repo && git -C $OH/repo -c user.name=b -c user.email=b@example.invalid commit -q --allow-empty -m init

T0=$(python3 -c 'import time;print(time.time())')
$APP/Contents/MacOS/Orca --user-data-dir=$OH/ud --use-mock-keychain >$W/orca-app.log 2>&1 &
APID=$!
for i in $(seq 1 600); do
  $O repo list --json 2>/dev/null | grep -q '"ok": *true' && break; sleep 0.1
done
echo "{\"scenario\":\"startup\",\"seconds\":$(python3 -c "import time;print(round(time.time()-$T0,2))"),\"pid\":$APID}"
$O status --json > $W/orca-status.json 2>&1

$O repo add --path $OH/repo --json > $W/orca-repo.json 2>&1
sleep 8; m "A idle (1 project)"

RID=$(python3 -c "import json;print(json.load(open('$W/orca-repo.json'))['result']['repo']['id'])")
$O worktree create --repo id:$RID --name w1 --json > $W/orca-w1.json 2>&1
$O worktree create --repo id:$RID --name w2 --json > $W/orca-w2.json 2>&1
W1=$(python3 $B/wt_path.py $W/orca-w1.json w1)
W2=$(python3 $B/wt_path.py $W/orca-w2.json w2)
echo "{\"scenario\":\"worktrees\",\"w1\":\"$W1\",\"w2\":\"$W2\"}"
: > $W/orca-terms.txt
for w in $W1 $W1 $W2 $W2; do $O terminal create --worktree path:$w --json >> $W/orca-terms.txt 2>&1; done
sleep 8; m "B 2 worktrees, 4 terminals"

for i in $(seq 1 8); do w=$([ $((i % 2)) = 0 ] && echo $W1 || echo $W2); $O terminal create --worktree path:$w --json >> $W/orca-terms.txt 2>&1; done
sleep 8; m "C 12 terminals"

python3 - $W/orca-terms.txt > $W/orca-handles.txt <<'EOF'
import json, re, sys
txt = open(sys.argv[1]).read()
for h in re.findall(r'"handle"\s*:\s*"([^"]+)"', txt):
    print(h)
EOF
for h in $(head -8 $W/orca-handles.txt); do $O terminal switch --terminal $h --json >/dev/null 2>&1; sleep 1; done
sleep 6; m "D 12 terminals, 8 tabs opened"

$O diagnostics memory --json > $W/orca-diag.json 2>&1
kill -TERM $APID 2>/dev/null; sleep 4; kill -KILL $APID 2>/dev/null
pkill -f "$APP" 2>/dev/null; sleep 1
export HOME=$REAL_HOME
[ $HAD_PLIST = 0 ] && { defaults delete com.stablyai.orca >/dev/null 2>&1; rm -f $PLIST; }
rm -rf $OH

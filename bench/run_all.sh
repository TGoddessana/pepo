#!/bin/zsh
# Run both benches N times (default 3), one app at a time, then print medians.
set -u
B=${0:A:h}
N=${1:-3}
OUT=$B/runs/$(date +%Y%m%d-%H%M%S)
mkdir -p $OUT
for i in $(seq 1 $N); do
  $B/bench_pepo.sh > $OUT/pepo-$i.jsonl 2>>$OUT/err.txt
  $B/bench_orca.sh > $OUT/orca-$i.jsonl 2>>$OUT/err.txt
done
python3 $B/summarize.py $OUT

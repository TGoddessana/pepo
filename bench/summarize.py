"""Medians per tool and scenario from bench runs: summarize.py <runs dir>."""

import collections
import glob
import json
import statistics as st
import sys

res: dict = collections.defaultdict(lambda: collections.defaultdict(list))
for f in sorted(glob.glob(f"{sys.argv[1]}/*.jsonl")):
    tool = f.rsplit("/", 1)[-1].split("-")[0]
    for line in open(f):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if "rows" in d:
            for k in ("footprint_mb", "rss_mb", "processes"):
                res[tool][(d["scenario"], k)].append(d[k])
        elif d.get("scenario") == "startup":
            res[tool][("startup", "seconds")].append(d["seconds"])

for tool, rows in res.items():
    print(tool)
    for (scenario, k), v in rows.items():
        print(
            f"  {scenario[:55]:<55} {k:<13} median={st.median(v):8.1f} "
            f"min={min(v):8.1f} max={max(v):8.1f} n={len(v)}"
        )

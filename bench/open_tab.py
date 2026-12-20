"""open_tab.py <layout_key> <worktree_id> <tab_index>: make that worktree's Nth terminal tab active."""

import sys

from pepo.client import SyncClient

key, wt, idx = sys.argv[1], sys.argv[2], int(sys.argv[3])
with SyncClient() as c:
    for _ in range(5):
        st = c.call("layout.get", {"key": key})
        v = st["value"]
        g = next((g for g in v["groups"] if g["id"] == wt), None)
        if g is None or not g["tabs"]:
            terms = [t for t in c.call("terminal.list", {})["terminals"] if t["worktree_id"] == wt]
            tabs = [{"id": f"t-{t['id']}", "kind": "terminal", "target": t["id"]} for t in terms]
            if g is None:
                g = {"id": wt, "tabs": tabs, "active": None}
                v["groups"].append(g)
            else:
                g["tabs"] = tabs
        g["active"] = g["tabs"][idx % len(g["tabs"])]["id"]
        v["active_group"] = v["selected_worktree"] = wt
        try:
            c.call("layout.set", {"key": key, "value": v, "if_rev": st["rev"]})
            break
        except Exception as e:  # rev conflict: retry
            print(e, file=sys.stderr)

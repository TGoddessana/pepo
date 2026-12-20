# S2 spike report: tmux layout

(Saved by the integrator from the spike agent's hand-back; the agent could not write report files.)

**Verdict: pass, no blocker.** All measured on `tmux -L pepo-test`.
That server's config had `base-index 1` / `pane-base-index 1`, which confirms panes must be found by
`@pepo_role`, never by index.

## Results

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | One command, 3 panes 32 / rest / 38 | Pass | `pepo_s2.py up` in a 200-col window: `%5 sidebar w=32`, `%6 center w=128`, `%7 panel w=38` |
| 2 | Tab strip on center border, current highlighted | Pass | window options `pane-border-status top` + `pane-border-format "#{?#{==:#{@pepo_role},center},#{@pepo_tabline},...}"`. Current tab bold+underline. Status is per window, so sidebar/panel show a name label instead. |
| 3 | Replace only center; respawn vs swap | Pass | key `3` in the Textual sidebar swaps center to `top`; other pane ids unchanged |
| 4 | Restart restores | Pass | `restore_test.py` ALL PASS for: reuse same pane ids; recreate only center if closed; rebuild from JSON if window gone (32/38 restored); switch to saved tab if differs |
| 5 | status-right needs-you within 2 s | Pass | `#(status.sh)` + `status-interval 1`: max 0.79 s (interval 15 misses 4/5). `refresh-client -S` from daemon: 56 ms. Daemon sets user option `#{@pepo_needs}` with `set -t <session>`: max 32 ms, independent of interval |
| 6 | Popup, keys, $TMUX, narrow | All checked | see below |

Bonus:
- Popup: `display-popup -E -w 92 -h 28 -T ' New workspace '` shows a Textual modal in ~0.15 s. Called from a command line it blocks until closed (exit code = inner command's), so open it from a key binding or in the background with `-c <client>`.
- Keys: session option `key-table` works but disables the user's `bind -n` bindings in that session. Root bindings guarded with `if -F '#{@pepo_window}' ... 'send-keys <key>'` work only in the pepo window.
- `$TMUX`: processes in panes and hook run-shell inherit it, so they reach the same server without `-L`.
- Narrow: `window-resized` hook reflows in 100-220 ms. 120 cols hide panel, 90 cols sidebar 28, 70 cols center only, back at 200 restore. Hidden panes kept with `break-pane` and restored with `join-pane`, so the Textual apps stay alive.

## respawn vs swap (200x50, 4 tabs x 8 rounds)

| Method | Visible (median / p90) | Visible, heavy start (~110 ms attach) |
|---|---|---|
| respawn | 76 / 79 ms | 148 / 151 ms |
| swap | 41 / 47 ms | 42 / 46 ms |

tmux commands alone: respawn 12.9 ms, swap 11.2 ms (2 tmux calls: one state read, one batch).
respawn pitfall: `respawn-pane -k` keeps the old scrollback (`hist=471` stayed 471) so `clear-history` is required, losing per-tab scrollback.
swap: keeps per-tab scrollback and copy-mode; focus kept. Cost: one live attach client per open tab, a stash session visible in `tmux ls`, stash window size must match center (else SIGWINCH redraw each time).

**Recommendation: swap by default, respawn as fallback.** First open of a tab = new window in the stash session, then swap. Recreate if missing/dead. LRU of ~8 stashed panes. respawn + `clear-history` alone also passes the first-build criteria.

## tmux options pepo sets (never `-g`)
- pane: `@pepo_role` (sidebar, center, panel, stash), `@pepo_tab` (moves with swap, rewrite right after).
- window: `@pepo_window`, `@pepo_tabline` (prebuilt, `#` escaped as `##`), `pane-border-status top`, conditional `pane-border-format`, `set-hook -w window-resized`; optionally window-scoped `automatic-rename off`.
- session: `status-right` = badge + original (read with `show -Av`, saved in `@pepo_orig_status_right`; the spike only read `-gv`); larger `status-right-length` (40 truncates); `@pepo_needs` set by the daemon.
- stash session: `destroy-unattached off`, `status off`, `resize-window -x -y` per window.
- `down` undoes everything with `-u`.

## Decisions for lane D (tui/tmux.py)
1. Find panes/windows only by options; read all state with one `list-panes -a -F`.
2. Batch commands `a ; b ; c` in one call (~5 ms per tmux exec). Control mode (`tmux -C`, 0.1 ms round trip, no resize, `%layout-change`) is a later optimization.
3. Server from `PEPO_TMUX`, else `$TMUX`.
4. `pepo` uses the pane it was started in as the sidebar, runs the app in the foreground (not exec); on exit back to the shell; running `pepo` again reuses existing panes.
5. Status via `@pepo_needs` pushed by the daemon.
6. Keys: `prefix` + `P` enters a `pepo` key table: b, l, n, k, 1-9, [ ]. Optional Alt shortcuts guarded by `@pepo_window`. No session `key-table`, no Ctrl+B.
7. Reflow needs a lock/debounce (overlapping hooks briefly showed a 5-col sidebar).
8. Clean stash sessions whose origin session is gone.

## Contract requests (layout.get / layout.set)
1. Model the value: `version`, `mode` (tmux|inline), `switch` (swap|respawn), `widths{sidebar,panel}`, `visible{sidebar,panel}`, `groups[{id, active, tabs[{id, kind, terminal_id, title}]}]`, `active_group`, `tmux{session, window, pane ids}` (hints only).
2. Tabs store `kind` + target id, not commands; `title` is a cache.
3. Daemon must know the tmux socket/session (`value.tmux.socket` or a new method).
4. Concurrent writers: `LayoutState.rev` + `LayoutSetParams.if_rev`.
5. Keys: `"tmux:<session_name>"`, outside tmux `"main"` (ids change across server restarts).
6. Split tree later as a `split` field, hence `version`.

## Open questions
Mouse click on the tab strip untested; can't tell a sidebar pane that fell back to a shell (need `@pepo_pid`); cost of many stashed attach clients on the daemon (see S1 / lane C).

## 요약
tmux 창 하나를 사이드바 | 가운데 | 패널 세 pane으로 나누고, 가운데만 바꾸고, 다시 켜면 복원하는 것까지 모두 됐어요. 탭 전환은 swap 방식(약 41ms)을 기본으로, respawn(약 76ms)을 예비로 추천해요. 상태 표시는 데몬이 tmux 사용자 옵션을 바로 바꾸면 32ms 안에 반영돼요.

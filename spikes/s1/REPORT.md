# S1 spike report: PTY daemon + tmux `attach`

(Saved by the integrator from the spike agent's hand-back; the agent could not write report files.)

**Verdict: no blocker.** Re-attach restores the Claude Code screen with either method. Only the pyte
snapshot also re-enables the input modes (kitty keys, modifyOtherKeys, bracketed paste, focus).
Without them, Shift+Enter and the Ctrl+] detach key break after a re-attach. So the snapshot is
required, and SIGWINCH is the backup.

Tested with real Claude Code 2.1.341 under tmux 3.7c, `-L pepo-test` only. One tiny prompt
("say hi in one word", `--model haiku`).

## Results

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1a | Re-attach with resize trick only | Pass for Claude, fail for apps that don't repaint | Claude repaints on SIGWINCH (`ESC[2J` + frame), pane == pyte. Input modes not restored: Ctrl+] arrived as `\x1d` not `ESC[93;5u`. bash shows only the prompt. |
| 1b | Re-attach with pyte snapshot then live bytes | Pass | Text identical; only SGR 2 (dim) missing (pyte has no dim). Shift+Enter right after attach sent `ESC[13;2u`, newline inserted. htop, vim alt screen restored. Attach during model output: panes identical. |
| 1 | Recommended | Snapshot + resize, nudge as backup | `BOTH_SAME` for Claude |
| 2 | Resize | Pass | `resize-pane -x 72` -> PTY 72x36, Claude redrew |
| 3 | Korean input | Pass | `안녕 한글 입력`, emoji, Korean in bash and vim; pyte wide chars OK |
| 4 | Shift+Enter (extended-keys csi-u) | Pass, raw forwarding enough | tmux sends `ESC[13;2u`; needs the pane to have seen Claude's `ESC[>5u ESC[>4;2m`, so snapshot must replay them |
| 5 | Detach / keep running / re-attach / two clients | Pass | Ctrl+], kill-pane, kill -9, kill -HUP all leave the agent running; two clients mirror; most recent attach/resize sets size |

## What Claude Code 2.1.341 does on the terminal
- Alt screen `?1049h`; mouse 1000/1002/1003/1006, focus 1004, bracketed paste 2004, mode 2031,
  kitty keyboard flags 5 (`<u >5u`), modifyOtherKeys 2.
- Queries `ESC[>0q`, `ESC[?u`, `OSC 7501;?`; works unanswered.
- On SIGWINCH: full repaint + mouse modes again, NOT keyboard/paste/focus modes.
- Truecolor when `TMUX` is absent from env. Frame ~2 KB.

## Bugs found (lane C must carry the fixes)
1. pyte misreads `CSI >`, `CSI <`, `CSI =` (e.g. `ESC[>4;2m` turns on underline). Strip before pyte, track in a ModeTracker in stream order.
2. pyte raises TypeError on `ESC[?4m` (vim XTQMODKEYS). Strip `CSI ?` unless final byte is h/l/J/K; send bytes to clients before feeding pyte; wrap feed in try/except.
3. pyte has no alt screen: AltScreen swaps buffers on 47/1047/1049; snapshot paints main, `?1049h`, then alt.
4. pyte has no dim (SGR 2): add a flag or rely on the nudge repaint.
5. The nudge resizes only the PTY, not pyte (pyte drops its top row on shrink).
6. Take snapshot and register the client in one synchronous step (no await between).
7. Under extended keys Ctrl+] arrives as `ESC[93;5u`; match `\x1d`, `ESC[93;5u`, `ESC[27;5;93~`.
8. Client must reset pane modes on exit and handle SIGHUP/SIGTERM (kill-pane, respawn-pane -k).

## Decisions for lane C
- Daemon owns the PTY (ptyprocess + add_reader). Child env: drop TMUX/TMUX_PANE, TERM=xterm-256color, COLORTERM=truecolor. Keep a raw byte log per terminal.
- Attach redraw: response line -> one `d` frame snapshot (sync update on, main buffer, alt switch + alt buffer, SGR pen, cursor, DEC modes 1/7/12/1000-1006/1015/2004, `>4;N m`, kitty push stack, cursor visibility) -> register client in same step -> resize PTY to client size; if unchanged nudge rows-1 then back (skip when other clients attached).
- Several clients: most recent attach/resize wins; on detach of the sizing client fall back to the most recent remaining.
- Input: forward raw. `pepo doctor` checks `extended-keys on|always` + `extended-keys-format csi-u`.
- Not built: bounded per-client queues (drop + fresh snapshot when behind); duplicate query replies with two clients (daemon could answer DA/XTVERSION itself).

## Contract change requests
1. `TerminalAttachParams.redraw: Literal["auto","snapshot","winch","none"] = "auto"`; optional `readonly`.
2. Attach docstring: first `d` frame is the snapshot incl. input modes; size rule; client resets modes on exit.
3. `TerminalSnapshot.alt_screen: bool`; `ansi` = exactly the attach redraw bytes.
4. `Terminal.attached_clients: int = 0`.

## Not covered
- Real outer terminal (iTerm2/Ghostty) into tmux: user checks with TRY.md.
- `extended-keys off|always` not tested (server-wide option on shared server). With `off`, Shift+Enter likely arrives as `\r` and submits.

## 요약
막힌 것은 없어요. 데몬이 PTY를 들고 있고, tmux pane 안의 attach 클라이언트가 붙었다 떨어져도 Claude Code 화면이 돌아와요. 크기 변경, 한글, Shift+Enter, 두 클라이언트 동시 접속 모두 됐어요. SIGWINCH만 쓰면 Claude가 켠 키 입력 모드가 새 pane에서 꺼져서 Shift+Enter와 Ctrl+]가 망가지므로, pyte 사본(입력 모드 재설정 포함)을 먼저 보내고 크기를 맞추는 조합이 필수예요.

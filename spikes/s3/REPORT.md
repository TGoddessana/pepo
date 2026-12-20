# S3 spike report: pyte terminal widget in Textual

(Saved by the integrator from the spike agent's hand-back; the agent could not write report files.)

**Verdict: pass.** Readable, input reaches the child as the right bytes, 49-60 fps.
Measured in `tmux -L pepo-test`, 160x45 window, widget 160x42. No real Claude used.

## Results

| Criterion | Result | Evidence and numbers |
|---|---|---|
| 1. Readable | Pass | 16/256/truecolor (incl. colon form), bold, dim, italic, underline, reverse, strike match tmux cells (`capture-pane -e`). Korean, emoji, VS16, ZWJ lines align with wcswidth and Rich width. Box drawing OK. Cursor = reversed cell. vim (alt screen restore), less, htop, `ls -G`, fake-agent OK. |
| 2. Input | Pass, 2 caveats | Exact bytes via real Textual parser (tmux send-keys) and Pilot: text, Korean UTF-8, Enter `\r`, BS `\x7f`, Tab, Shift+Tab, arrows (DECCKM aware), Home/End/PgUp/Del/F-keys, Ctrl+A/C/D/Z/L/Q/P, Esc, modified arrows. Bracketed paste only when child enabled 2004. Shift+Enter: default `ESC CR`; `ESC[13;2u` if child enabled kitty flags; `ESC[27;2;13~` with modifyOtherKeys. `ESC CR` matches Claude Code 2.1.341's /terminal-setup. |
| 3. 20+ refresh/s | Pass | Line flood (color + Korean): 60 fps (56-62), 2.2-2.4 MB/s, 44 us per line (~1.9 ms frame), loop lag avg 0.4-0.6 ms, max 3-7 ms. Full redraw with sync mode 2026: median 49 fps, 2.8 MB/s. Bottleneck: pyte parsing (~80% of a core); rewritten draw is 2x pyte's (3.1-3.4 vs 1.6-1.8 MB/s). |
| 4. Resize | Pass | Widget resize -> pyte resize + TIOCSWINSZ. `stty size` correct at 100x30, 70x20, 140x40 and through tmux window resize. |
| 5. pyte gaps | Listed; Ctrl+] full-screen attach needed | Ctrl+] a = full-screen attach works, Ctrl+] returns with screen intact. Keep it for mouse, images, OSC 52. |

## pyte fixes (vt.py)
VtScreen: draw rewritten (pyte drops everything after VS16/ZWJ), wide char at last column wraps first, dim added, first 16 of 256 colors kept as indexes, alt screen 1049/1047/47, DECCOLM ignored, `display` attribute unused.
ByteFilter before pyte (sequences Claude really sends): `CSI > 4;2 m` (pyte reads as underline) -> tracked as modifyOtherKeys; `CSI < u` kitty push/pop/query handled; colon SGR converted to semicolons; DCS/APC dropped; answers DA2, XTVERSION, DECRQM, OSC 10/11, `CSI ? u`; DA1 and CPR replies via `on_input`.
Remaining gaps: mouse not forwarded, OSC 52, OSC 8 URL lost, no scrollback, no images.

## Keys Textual swallows
- Ctrl+Q, Ctrl+P are App priority bindings: `class PepoApp(App, inherit_bindings=False)` + `ENABLE_COMMAND_PALETTE=False`.
- Ctrl+C, Tab, Shift+Tab: widget gets them first; `stop()` + `prevent_default()` in on_key.
- Legacy outer terminals (no kitty protocol): Textual turns ESC b/f into ctrl+left/right, ESC CR into enter, ESC DEL into ctrl+w. Suggest Ctrl+J for newline there. kitty-protocol terminals are exact.
- Inside tmux Textual can't get Shift+Enter (tmux only sends extended keys to apps that asked with `CSI >4;2m`). Not an issue for S3's outside-tmux target.
- pepo prefix: Ctrl+]; then a = full screen, n/p/1-9 = tabs, ] = send Ctrl+], q = quit.

## Decisions for lane D
1. Line API; cache a Strip per row; rebuild only dirty rows + old/new cursor rows; refresh that region.
2. feed() only parses; paint on a timer at most 60 Hz (min 2 ms; `set_timer(0)` raises on exit); defer up to 100 ms during mode 2026.
3. Widget interface: `feed(bytes)`, `on_input(bytes)`, `on_resize(cols, rows)`; maps 1:1 to attach frames d/r.
4. vt.py shared by daemon and widget (`pepo/pty/vt.py`).
5. Default colors from CSS; reverse/cursor by color swap; widths by Rich cell_len.
6. Move `app.cursor_position` to the child cursor when focused (IME composition in place).
7. Read PTY 16 KB at a time. 8. Keep Ctrl+] full-screen attach. 9. Send focus events when child enabled 1004.

## Contract requests
1. TerminalSnapshot `ansi` alone loses modes (alt screen, 2004, DECCKM, cursor visible, 1004, mouse, kitty flags, modifyOtherKeys, title). Add `modes: list[int]`, `alt_screen`, `cursor_visible`, `kitty_flags`, `modify_other_keys`, `title`, and append mode-enabling sequences to `ansi`.
2. Decide who answers terminal queries (DA, CPR, `CSI ? u`, XTVERSION, DECRQM) to avoid double replies.

## Not checked
Real Claude screen (replay test from a recorded byte log later), mouse, OSC 52, IME position in a real GUI terminal, buffered large paste.

## 요약
pyte 위에 Textual 터미널 위젯을 만들었고 잘 읽히고 입력이 정확히 가며 초당 49~60번 갱신돼요. pyte의 여러 버그는 vt.py에서 고쳤어요. 마우스, OSC 52, 이미지 때문에 Ctrl+] 전체 화면 attach는 남겨요.

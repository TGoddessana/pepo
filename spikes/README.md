# P0 spikes: reports only

Before pepo was built, four throwaway experiments answered the risky questions. Their reports are
kept because code comments cite them as the evidence for a decision (for example
`src/pepo/pty/session.py`, `src/pepo/agents/hooks.py`, `src/pepo/tui/widgets/terminal.py`).

| Report | Question | Answer in short |
|---|---|---|
| [s1/REPORT.md](s1/REPORT.md) | Can a daemon own a PTY and a client re-attach to a running Claude Code? | Yes, with a pyte snapshot that also restores the input modes |
| [s2/REPORT.md](s2/REPORT.md) | Can pepo lay itself out as tmux panes? | It worked, and was later removed: pepo is one app, inside or outside tmux |
| [s3/REPORT.md](s3/REPORT.md) | Is a pyte-based terminal widget in Textual fast and correct enough? | Yes; it became `pepo/pty/vt.py` and the terminal widget |
| [s4/REPORT.md](s4/REPORT.md) | Can Claude hooks be injected per run, and can the Agent SDK intercept approvals? | Yes to both; the observed hook events became the status table |

The experiment code, captured hook payloads and screenshots the reports mention (`*.py`,
`*.jsonl`, `shots/`, `TRY.md`) are not in the tree any more: they were never part of the product,
and the captures held paths of the machine they were recorded on. They are still in the git
history (last present at commit `ee05862`), and what survived of the code lives under `src/pepo`.

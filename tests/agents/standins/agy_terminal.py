#!/usr/bin/env python3
"""A terminal stand-in shaped like Antigravity's CLI (agy), for pepo's tests of its permission
dialog (docs/10-p5.html section 9). It draws the dialog agy draws for a tool confirmation, reports
through the hooks pepo installed in agy's hooks.json (the payload on stdin, `toolCall` naming the
tool), and takes one digit key as the answer.

Its script is the prompt, one directive per line:
  !ask <command>      asks "Run this command?" with a single-use allow, a standing allow and a
                      single-use refuse; 1 runs the command, 3 prints agy's decline notice
  !elevate <command>  asks "Allow administrator elevation?"
  !bash <command>     runs it without asking
  !say <text>         prints it
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import termios
import tty
import uuid

CONVERSATION = str(uuid.uuid4())
RULE = "\u2500" * 40


def hook(event: str, **payload) -> None:
    """Run the command pepo installed for this event in agy's hooks.json, as agy does: the
    command split into argv, the payload on stdin."""
    home = os.environ.get("PEPO_AGENT_HOME") or os.path.expanduser("~")
    try:
        with open(os.path.join(home, ".gemini", "config", "hooks.json")) as f:
            entry = json.load(f)["pepo-status"][event][-1]
    except (OSError, ValueError, KeyError, IndexError):
        return  # hooks not installed: agy runs none
    command = (entry["hooks"][0] if "hooks" in entry else entry)["command"]
    body = {"conversationId": CONVERSATION, "cwd": os.getcwd(), **payload}
    subprocess.run(
        shlex.split(command),
        input=json.dumps(body).encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


DEAF_MARK = os.path.join(os.environ.get("AGY_STANDIN_DEAF_ONCE") or ".", "deaf-once")


def out(text: str) -> None:
    sys.stdout.write(text.replace("\n", "\r\n"))
    sys.stdout.flush()


def key() -> str:
    while True:
        ch = os.read(0, 1).decode(errors="replace")
        if ch in "123456789\x1b":
            return ch


def ask(question: str, command: str, options: list[str]) -> str:
    out(f"Shell\n{RULE}\nRequesting permission for:\n  {command}\nReason: the task needs it\n\n")
    out(f"{question}\n")
    for i, label in enumerate(options, 1):
        out(f"{'> ' if i == 1 else '  '}{i}. {label}\n")
    out("\u2191/\u2193 to navigate \u00b7 enter confirm \u00b7 esc to cancel\n")
    hook("PreToolUse", toolCall={"name": "ask_permission", "args": {"command": command}})
    answer = key()
    if os.environ.get("AGY_STANDIN_DEAF_ONCE") and not os.path.exists(DEAF_MARK):
        # the first key is lost, as when the terminal is busy drawing: the dialog stays up
        open(DEAF_MARK, "w").close()
        answer = key()
    out("\x1b[2J\x1b[H")  # the dialog leaves the screen
    return answer


def run(command: str) -> None:
    hook("PreToolUse", toolCall={"name": "run_command", "args": {"command": command}})
    env = dict(os.environ)  # `pepo` beside the interpreter, as in a pepo terminal
    env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
    done = subprocess.run(command, shell=True, capture_output=True, text=True, check=False, env=env)
    out(f"ran: {command}\n{done.stdout}{done.stderr}")
    hook("PostToolUse", toolCall={"name": "run_command", "args": {"command": command}})


def main() -> None:
    args = sys.argv[1:]
    prompt = ""
    for flag in ("--prompt-interactive", "-i", "--prompt"):
        if flag in args:
            prompt = args[args.index(flag) + 1]
    prompt = prompt or (args[-1] if args and not args[-1].startswith("-") else "")
    old = termios.tcgetattr(0)
    tty.setcbreak(0)
    try:
        out("agy stand-in\n")
        hook("PreInvocation", prompt=prompt)
        for line in prompt.splitlines():
            name, _, arg = line.strip().partition(" ")
            if name == "!ask":
                options = ["Yes, run command", "Yes, and always allow this command", "No, cancel"]
                got = ask("Run this command?", arg, options)
                if got == "1":
                    run(arg)
                elif got == "2":
                    out("standing rule saved\n")
                    run(arg)
                else:
                    out("User declined the tool call\n")
            elif name == "!elevate":
                got = ask("Allow administrator elevation?", arg, ["Yes, proceed", "No, cancel"])
                out("elevated\n" if got == "1" else "User declined the tool call\n")
            elif name == "!bash":
                run(arg)
            elif name == "!say":
                out(arg + "\n")
        hook("Stop", fullyIdle=True, terminationReason="completed")
        out("? for shortcuts\n")
        while os.read(0, 1):
            pass
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, old)


if __name__ == "__main__":
    main()

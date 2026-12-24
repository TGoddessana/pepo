#!/bin/sh
# Smoke test of an INSTALLED pepo (a wheel in its own environment, not the source tree):
#
#   scripts/smoke.sh /path/to/pepo
#
# It runs in a temp directory with its own PEPO_HOME, so it never touches ~/.pepo. Steps: version,
# doctor, start the daemon, add a git project, create a worktree, run a command in a daemon
# terminal and read its screen, list the bundled skills, stop the daemon. With tmux on the PATH it
# also opens the app in a private tmux server and checks that the first screen is drawn.
# Exit code 0 when every step passes. Used by CI and by docs/RELEASING.md.

set -eu

PEPO=${1:-pepo}
command -v "$PEPO" >/dev/null 2>&1 || {
    echo "smoke: '$PEPO' is not a command" >&2
    exit 2
}
PEPO=$(command -v "$PEPO")

# a short path: the daemon's Unix socket path must stay under about 100 bytes
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/pepo-smoke.XXXXXX")
TMUX_NAME="pepo-test-smoke-$$"
export PEPO_HOME="$ROOT/home"
export PEPO_WORKSPACES="$ROOT/workspaces"
export PEPO_SKILLS_HOME="$ROOT/skills"
export PEPO_AGENT_HOME="$ROOT/agent-home"
export PEPO_SOCKET="$ROOT/p.sock"
export PEPO_TOKEN_STORE=file
export PEPO_NO_NOTIFY=1
export PEPO_NO_CLIPBOARD=1
export PEPO_NO_SHELL_PATH=1
export PEPO_NO_UPDATE_CHECK=1
export TERM="${TERM:-xterm-256color}"
[ "$TERM" = "dumb" ] && export TERM=xterm-256color
unset TMUX TMUX_PANE PEPO_CALLER PEPO_CALLER_TOKEN

step() { printf 'smoke: %s\n' "$*"; }
fail() {
    printf 'smoke: FAILED: %s\n' "$*" >&2
    [ -f "$PEPO_HOME/logs/daemon.log" ] && tail -n 30 "$PEPO_HOME/logs/daemon.log" >&2
    exit 1
}
cleanup() {
    "$PEPO" daemon stop --all >/dev/null 2>&1 || true
    if command -v tmux >/dev/null 2>&1; then
        tmux -L "$TMUX_NAME" kill-server >/dev/null 2>&1 || true
        # a killed server can leave its socket file behind
        rm -f "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/$TMUX_NAME"
    fi
    rm -rf "$ROOT"
}
trap cleanup EXIT INT TERM

json_field() {
    # json_field KEY: the first string value of KEY in the JSON on stdin (no jq needed)
    sed -n "s/.*\"$1\": *\"\\([^\"]*\\)\".*/\\1/p" | head -n 1
}

step "$("$PEPO" --version)"
"$PEPO" --version | grep -q '^pepo [0-9]' || fail "--version"

step "doctor"
"$PEPO" doctor >"$ROOT/doctor.txt" 2>&1 || fail "doctor exited non-zero: $(cat "$ROOT/doctor.txt")"
grep -q "Requirements" "$ROOT/doctor.txt" || fail "doctor printed no Requirements section"

step "daemon start"
"$PEPO" daemon start >/dev/null || fail "daemon start"
"$PEPO" daemon status >/dev/null || fail "daemon status"

step "project add, worktree create"
REPO="$ROOT/repo"
mkdir -p "$REPO"
(
    cd "$REPO"
    git init -q -b main
    git -c user.name=smoke -c user.email=smoke@example.invalid commit -q --allow-empty -m init
)
"$PEPO" project add "$REPO" >"$ROOT/project.json" || fail "project add"
"$PEPO" worktree create --project "$REPO" --name smoke-one --no-setup >"$ROOT/worktree.json" ||
    fail "worktree create"
WT_PATH=$(json_field path <"$ROOT/worktree.json")
if [ -z "$WT_PATH" ] || [ ! -d "$WT_PATH" ]; then fail "the worktree folder was not created"; fi
git -C "$WT_PATH" rev-parse --abbrev-ref HEAD | grep -q smoke-one || fail "worktree branch"

step "terminal create, send, snapshot"
"$PEPO" terminal create --cwd "$WT_PATH" -- /bin/sh >"$ROOT/term.json" || fail "terminal create"
TID=$(json_field id <"$ROOT/term.json")
[ -n "$TID" ] || fail "terminal create returned no id"
# the shell in the terminal does the arithmetic: the typed text itself never contains "smoke-42"
# shellcheck disable=SC2016
"$PEPO" terminal send --enter "$TID" 'echo smoke-$((40+2))' >/dev/null || fail "terminal send"
i=0
until "$PEPO" terminal snapshot "$TID" 2>/dev/null | grep -q "smoke-42"; do
    i=$((i + 1))
    [ "$i" -lt 50 ] || fail "the terminal never printed the command's output"
    sleep 0.2
done
"$PEPO" terminal close "$TID" >/dev/null || fail "terminal close"

step "bundled skills"
"$PEPO" skills list | grep -q "pepo-cli" || fail "skills list lacks pepo-cli"

if command -v tmux >/dev/null 2>&1; then
    step "the app draws its first screen (private tmux server)"
    tmux -L "$TMUX_NAME" -f /dev/null new-session -d -s app -x 140 -y 40 \
        "env TERM=xterm-256color '$PEPO'"
    i=0
    until tmux -L "$TMUX_NAME" capture-pane -p -t app 2>/dev/null | grep -q "pepo"; do
        i=$((i + 1))
        [ "$i" -lt 75 ] || fail "the app did not draw within 15 s"
        sleep 0.2
    done
    tmux -L "$TMUX_NAME" kill-server >/dev/null 2>&1 || true
else
    step "tmux not found: skipping the app screen check"
fi

step "daemon stop"
"$PEPO" daemon stop --all >/dev/null || fail "daemon stop"
if "$PEPO" daemon status >/dev/null 2>&1; then
    fail "the daemon still answers after stop"
fi

step "ok"

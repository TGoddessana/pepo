#!/bin/sh
# pepo installer for macOS (Apple Silicon and Intel) and Linux (x86_64 and arm64).
#
#   curl -LsSf https://raw.githubusercontent.com/TGoddessana/pepo/main/scripts/install.sh | sh
#
# What it does, in order:
#   1. checks the OS and CPU (anything else stops here with a message)
#   2. finds uv, or installs it for this user with uv's own installer (https://astral.sh/uv)
#   3. installs pepo into its own environment with `uv tool install` (uv brings a Python if needed):
#      the newest GitHub Release, or the main branch when there is no release yet
#   4. puts the `pepo` command on your PATH and prints what to do next
#
# It never uses sudo and writes only inside your home directory.
#
# Options (each also works as an environment variable, handy with `curl | sh`):
#   --version X.Y.Z     install that pepo version, not the newest     PEPO_VERSION
#   --from SPEC         install from a wheel file, a URL or git+URL    PEPO_INSTALL_FROM
#   --source NAME       github (release wheel) or pypi                 PEPO_INSTALL_SOURCE
#   --python VERSION    the Python uv should use (default 3.13)        PEPO_PYTHON
#   --no-modify-path    do not touch shell profiles                    PEPO_NO_MODIFY_PATH=1
#   --uninstall         remove pepo (your data in ~/.pepo stays)
#   --help
#
# With options through a pipe:  curl -LsSf <url> | sh -s -- --version 0.1.0

set -eu

REPO="TGoddessana/pepo"
PACKAGE="pepo"
# Where a plain install comes from: "github" takes the wheel of a GitHub Release, "pypi" takes
# the package from PyPI. Switch this to pypi once the PyPI project exists (docs/RELEASING.md).
DEFAULT_SOURCE="github"
DEFAULT_BRANCH="main"
DEFAULT_PYTHON="3.13"
UV_INSTALLER_URL="https://astral.sh/uv/install.sh"

say() { printf '%s\n' "$*"; }
info() { printf '  %s\n' "$*"; }
warn() { printf 'pepo install: warning: %s\n' "$*" >&2; }
die() {
    printf 'pepo install: %s\n' "$*" >&2
    exit 1
}
have() { command -v "$1" >/dev/null 2>&1; }

print_help() {
    cat <<'EOF'
pepo installer for macOS (Apple Silicon and Intel) and Linux (x86_64 and arm64).

Usage: install.sh [options]
  --version X.Y.Z     install that pepo version, not the newest     PEPO_VERSION
  --from SPEC         install from a wheel file, a URL or git+URL    PEPO_INSTALL_FROM
  --source NAME       github (release wheel) or pypi                 PEPO_INSTALL_SOURCE
  --python VERSION    the Python uv should use (default 3.13)        PEPO_PYTHON
  --no-modify-path    do not touch shell profiles                    PEPO_NO_MODIFY_PATH=1
  --uninstall         remove pepo (your data in ~/.pepo stays)
  --help

It never uses sudo. Through a pipe: curl -LsSf <url> | sh -s -- --version 0.1.0
EOF
}

# ---------------------------------------------------------------------------- platform

detect_platform() {
    os=$(uname -s 2>/dev/null || echo unknown)
    arch=$(uname -m 2>/dev/null || echo unknown)
    case "$os" in
        Darwin) OS_NAME="macOS" ;;
        Linux) OS_NAME="Linux" ;;
        MINGW* | MSYS* | CYGWIN* | Windows_NT)
            die "Windows is not supported. pepo runs on macOS and Linux (it needs Unix sockets and ptys)."
            ;;
        *)
            die "unsupported operating system '$os'. pepo runs on macOS and Linux."
            ;;
    esac
    case "$arch" in
        arm64 | aarch64) ARCH_NAME="arm64" ;;
        x86_64 | amd64) ARCH_NAME="x86_64" ;;
        *)
            die "unsupported CPU '$arch' on $OS_NAME. pepo supports arm64 (Apple Silicon, aarch64) and x86_64 (Intel, AMD)."
            ;;
    esac
    if [ "$os" = "Darwin" ] && [ "$ARCH_NAME" = "x86_64" ]; then
        # an x86_64 shell on Apple Silicon (Rosetta): uv still installs a native build
        if [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = "1" ]; then
            ARCH_NAME="x86_64 under Rosetta"
        fi
    fi
    if [ "$os" = "Linux" ]; then
        if grep -qi microsoft /proc/version 2>/dev/null; then
            warn "this looks like WSL. pepo is not tested there; it may work as plain Linux."
        fi
        if (ldd --version 2>&1 || true) | grep -qi musl; then
            warn "this looks like a musl system (Alpine). pepo is tested on glibc only."
        fi
    fi
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
        warn "running as root: pepo will be installed for the root user only."
    fi
}

# ---------------------------------------------------------------------------- download

fetch() {
    # fetch URL: the body on stdout
    if have curl; then
        curl -LsSf "$1"
    elif have wget; then
        wget -qO- "$1"
    else
        die "need curl or wget to download. Install one and run this again."
    fi
}

latest_version() {
    # The newest release tag, read from the redirect of /releases/latest (no API, no rate limit).
    url="https://github.com/$REPO/releases/latest"
    if have curl; then
        final=$(curl -LsSf -o /dev/null -w '%{url_effective}' "$url" 2>/dev/null) || final=""
    elif have wget; then
        final=$(wget -q -S --spider "$url" 2>&1 | sed -n 's/^ *[Ll]ocation: *//p' | tail -n 1) || final=""
    else
        die "need curl or wget to download. Install one and run this again."
    fi
    tag=${final##*/tag/}
    case "$tag" in
        v[0-9]*) printf '%s\n' "${tag#v}" ;;
        *) return 1 ;;
    esac
}

# ---------------------------------------------------------------------------- uv

find_uv() {
    if have uv; then
        UV=$(command -v uv)
        return 0
    fi
    for candidate in "${XDG_BIN_HOME:-}" "$HOME/.local/bin" "$HOME/.cargo/bin"; do
        if [ -n "$candidate" ] && [ -x "$candidate/uv" ]; then
            UV="$candidate/uv"
            return 0
        fi
    done
    return 1
}

install_uv() {
    say "Installing uv (the Python tool installer pepo uses) for this user ..."
    if [ "${PEPO_NO_MODIFY_PATH:-0}" = "1" ]; then
        fetch "$UV_INSTALLER_URL" | env INSTALLER_NO_MODIFY_PATH=1 sh
    else
        fetch "$UV_INSTALLER_URL" | sh
    fi
    find_uv || die "uv was installed but cannot be found. Open a new terminal and run this again."
}

# ---------------------------------------------------------------------------- install

resolve_spec() {
    # sets SPEC (what uv installs) and SPEC_LABEL (what we tell the person)
    if [ -n "${PEPO_INSTALL_FROM:-}" ]; then
        SPEC="$PEPO_INSTALL_FROM"
        SPEC_LABEL="$PEPO_INSTALL_FROM"
        return 0
    fi
    source_name="${PEPO_INSTALL_SOURCE:-$DEFAULT_SOURCE}"
    version="${PEPO_VERSION:-}"
    version="${version#v}"
    case "$source_name" in
        pypi)
            if [ -n "$version" ]; then
                SPEC="$PACKAGE==$version"
            else
                SPEC="$PACKAGE"
            fi
            SPEC_LABEL="$SPEC from PyPI"
            ;;
        github)
            if [ -z "$version" ]; then
                version=$(latest_version) || version=""
            fi
            if [ -n "$version" ]; then
                SPEC="https://github.com/$REPO/releases/download/v$version/$PACKAGE-$version-py3-none-any.whl"
                SPEC_LABEL="pepo $version from GitHub Releases"
            else
                # no release to download (none published yet, or GitHub did not answer): build
                # from the main branch, which needs git
                have git || die "found no pepo release on https://github.com/$REPO/releases, and git is missing to install from source. Install git, check your network, or pass --version X.Y.Z."
                SPEC="git+https://github.com/$REPO@$DEFAULT_BRANCH"
                SPEC_LABEL="pepo from the $DEFAULT_BRANCH branch of github.com/$REPO (no release found)"
            fi
            ;;
        *)
            die "unknown --source '$source_name' (use github or pypi)."
            ;;
    esac
}

install_pepo() {
    say "Installing $SPEC_LABEL ..."
    # --force: running the installer again replaces what is there (upgrade, repair)
    "$UV" tool install --force --python "${PEPO_PYTHON:-$DEFAULT_PYTHON}" "$SPEC" ||
        die "uv could not install pepo. The lines above say why. Nothing else was changed."
}

tool_bin_dir() {
    "$UV" tool dir --bin 2>/dev/null || printf '%s\n' "$HOME/.local/bin"
}

on_path() {
    case ":$PATH:" in
        *":$1:"*) return 0 ;;
        *) return 1 ;;
    esac
}

finish() {
    bin_dir=$(tool_bin_dir)
    pepo_bin="$bin_dir/pepo"
    [ -x "$pepo_bin" ] || die "the install finished but $pepo_bin is missing."
    installed=$("$pepo_bin" --version 2>/dev/null) || die "$pepo_bin does not start. Run it to see the error."
    need_new_shell=0
    if ! on_path "$bin_dir"; then
        if [ "${PEPO_NO_MODIFY_PATH:-0}" = "1" ]; then
            need_new_shell=2
        else
            # adds the folder to your shell profile (zsh, bash, fish ...), the way uv's installer does
            "$UV" tool update-shell >/dev/null 2>&1 || true
            need_new_shell=1
        fi
    fi
    say ""
    say "Installed: $installed"
    info "command   $pepo_bin"
    info "platform  $OS_NAME $ARCH_NAME"
    say ""
    if [ "$need_new_shell" = "1" ]; then
        say "$bin_dir was added to your shell profile. Open a new terminal, or run now:"
        info "export PATH=\"$bin_dir:\$PATH\""
        say ""
    elif [ "$need_new_shell" = "2" ]; then
        say "$bin_dir is not on your PATH. Add this line to your shell profile:"
        info "export PATH=\"$bin_dir:\$PATH\""
        say ""
    fi
    if "$pepo_bin" daemon status >/dev/null 2>&1; then
        # an upgrade replaces the files, not the daemon that is already running
        say "A pepo daemon from before this install is still running. To use the new version:"
        info "pepo daemon stop && pepo daemon start    (terminals keep running)"
        say ""
    fi
    say "Next:"
    info "pepo doctor    check git, agent CLIs and your terminal"
    info "pepo           open the app (it starts its background daemon by itself)"
    if ! have git; then
        say ""
        say "git was not found. pepo needs it: every project is a git repository."
        if [ "$OS_NAME" = "macOS" ]; then
            info "xcode-select --install"
        else
            info "sudo apt install git     (Fedora: sudo dnf install git)"
        fi
    fi
    if ! have claude && ! have codex; then
        say ""
        say "No agent CLI was found. Install at least one, for example Claude Code:"
        info "curl -fsSL https://claude.ai/install.sh | bash"
    fi
}

# ---------------------------------------------------------------------------- uninstall

uninstall() {
    find_uv || die "uv was not found, so there is no uv-installed pepo to remove."
    bin_dir=$(tool_bin_dir)
    if [ -x "$bin_dir/pepo" ]; then
        # stop the background daemon and its terminals before the files go away
        "$bin_dir/pepo" daemon stop --all >/dev/null 2>&1 || true
    fi
    if "$UV" tool uninstall "$PACKAGE"; then
        say ""
        say "pepo was removed. Your data was left alone:"
    else
        say ""
        say "pepo was not installed with uv (nothing removed). Your data, if any:"
    fi
    info "${PEPO_HOME:-$HOME/.pepo}            settings, database, bots, logs"
    info "${PEPO_WORKSPACES:-$HOME/pepo/workspaces}  worktrees pepo created"
    say "Delete those folders yourself if you no longer need them."
}

# ---------------------------------------------------------------------------- main

main() {
    action="install"
    while [ $# -gt 0 ]; do
        case "$1" in
            --version)
                [ $# -ge 2 ] || die "--version needs a value, for example --version 0.1.0"
                PEPO_VERSION="$2"
                shift 2
                ;;
            --version=*)
                PEPO_VERSION="${1#--version=}"
                shift
                ;;
            --from)
                [ $# -ge 2 ] || die "--from needs a value (a wheel file, a URL or git+URL)"
                PEPO_INSTALL_FROM="$2"
                shift 2
                ;;
            --from=*)
                PEPO_INSTALL_FROM="${1#--from=}"
                shift
                ;;
            --source)
                [ $# -ge 2 ] || die "--source needs a value (github or pypi)"
                PEPO_INSTALL_SOURCE="$2"
                shift 2
                ;;
            --source=*)
                PEPO_INSTALL_SOURCE="${1#--source=}"
                shift
                ;;
            --python)
                [ $# -ge 2 ] || die "--python needs a value, for example --python 3.13"
                PEPO_PYTHON="$2"
                shift 2
                ;;
            --python=*)
                PEPO_PYTHON="${1#--python=}"
                shift
                ;;
            --no-modify-path)
                PEPO_NO_MODIFY_PATH=1
                shift
                ;;
            --uninstall)
                action="uninstall"
                shift
                ;;
            -h | --help)
                print_help
                exit 0
                ;;
            *)
                die "unknown option '$1'. Try --help."
                ;;
        esac
    done

    [ -n "${HOME:-}" ] || die "HOME is not set."
    detect_platform
    if [ "$action" = "uninstall" ]; then
        uninstall
        exit 0
    fi
    say "pepo installer: $OS_NAME $ARCH_NAME"
    resolve_spec
    if find_uv; then
        info "uv        $UV"
    else
        install_uv
    fi
    install_pepo
    finish
}

# The whole script is read before anything runs: a download cut off halfway does nothing.
main "$@"

# Homebrew formula for pepo, for a tap (TGoddessana/homebrew-pepo):
#
#   brew install TGoddessana/pepo/pepo
#
# The `url` and `sha256` lines are set for each release by scripts/update_formula.py; the release
# workflow attaches the finished file to the GitHub Release (docs/RELEASING.md). Until the first
# release exists, `brew install --HEAD TGoddessana/pepo/pepo` builds from the main branch.
#
# pepo's dependencies are installed as the wheels pinned in uv.lock (which the source archive
# carries), not built from source: claude-agent-sdk ships its CLI inside a platform wheel, and
# pydantic-core and cryptography would need a Rust toolchain.
class Pepo < Formula
  desc "Run coding agents side by side in git worktrees, from one terminal app"
  homepage "https://github.com/TGoddessana/pepo"
  url "https://github.com/TGoddessana/pepo/releases/download/v0.1.0/pepo-0.1.0.tar.gz"
  sha256 "0000000000000000000000000000000000000000000000000000000000000000"
  license "MIT"
  head "https://github.com/TGoddessana/pepo.git", branch: "main"

  depends_on "uv" => :build
  depends_on "python@3.13"

  uses_from_macos "git"

  def install
    ENV["UV_PROJECT_ENVIRONMENT"] = libexec.to_s
    ENV["UV_PYTHON"] = Formula["python@3.13"].opt_bin/"python3.13"
    ENV["UV_PYTHON_DOWNLOADS"] = "never"
    ENV["UV_LINK_MODE"] = "copy"
    ENV["UV_NO_CACHE"] = "1"
    # exactly the versions in uv.lock, without the development tools, pepo itself as a real copy
    system "uv", "sync", "--frozen", "--no-dev", "--no-editable"
    bin.install_symlink libexec/"bin/pepo"
  end

  def caveats
    <<~EOS
      pepo starts coding agents that you install yourself. At least one of:
        Claude Code   curl -fsSL https://claude.ai/install.sh | bash
        Codex         npm install -g @openai/codex
      Optional: `brew install gh tmux`.
      Check your setup with `pepo doctor`, then run `pepo`.
      Your data lives in ~/.pepo and is kept when you uninstall.
    EOS
  end

  test do
    assert_match "pepo #{version}", shell_output("#{bin}/pepo --version")
    ENV["PEPO_HOME"] = testpath/"pepo-home"
    assert_match "is not running", shell_output("#{bin}/pepo daemon status", 3)
  end
end

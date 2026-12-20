"""`python -m pepo.daemon`: the detached daemon process started by `pepo daemon start`."""

from __future__ import annotations

import sys

from . import run_foreground

if __name__ == "__main__":
    sys.exit(run_foreground(log_stderr="--log-stderr" in sys.argv[1:]))

"""Detached tidy-up process, which removes stale state under `.zest/` through `zest.state.tidy`.

This build has no tidy-up: the process prints a message to stderr and exits with status 2.
"""

import sys


def main() -> int:
    """Report that the tidy-up isn't available, and return the exit status 2."""
    print("zest._tidy: the tidy-up isn't available in this build of zest", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

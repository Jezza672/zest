"""Detached tidy-up process: removes stale state under `.zest/` by calling `zest.state.tidy`. The build has no
tidy-up, so it prints a message to stderr and exits with status 2."""

import sys


def main() -> int:
    print("zest._tidy: the tidy-up isn't available in this build of zest", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

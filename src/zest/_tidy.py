"""Detached tidy-up: calls state.tidy and nothing else (M15)."""

import sys


def main() -> int:
    print("zest._tidy: not implemented yet", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

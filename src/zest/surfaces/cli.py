"""The `zest` command. `main()` is the console script's entry point."""

import sys

USAGE = "usage: zest [options] [task ...] [name=value ...]"


def main() -> int:
    print(USAGE)
    return 0


if __name__ == "__main__":
    sys.exit(main())

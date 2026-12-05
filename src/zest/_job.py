"""Farm job process: runs the items of a spec file on a farm node. The build has no farm jobs, so it prints a
message to stderr and exits with status 2."""

import sys


def main() -> int:
    print("zest._job: farm jobs aren't available in this build of zest", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

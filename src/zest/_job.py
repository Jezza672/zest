"""Farm job process, which runs the items of a spec file on a farm node.

This build has no farm jobs: the process prints a message to stderr and exits with status 2.
"""

import sys


def main() -> int:
    """Report that farm jobs aren't available, and return the exit status 2."""
    print("zest._job: farm jobs aren't available in this build of zest", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

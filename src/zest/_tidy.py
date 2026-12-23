"""Detached tidy-up process, which folds usage records and removes stale state under `.zest/` (wiki Architecture §6).

An invocation starts it with `python -m zest._tidy <project root>` when `zest.state.tidy.due` says a tidy-up is
due, and doesn't wait for it. Nobody starts it by hand.
"""

import sys
import time

from zest.state import tidy


def main(argv: list[str] | None = None) -> int:
    """Tidy the `.zest/` of a project, unless another tidy-up is already running.

    Args:
        argv: The command-line arguments after the program name: the project root. Defaults to `sys.argv[1:]`.

    Returns:
        0 when the tidy-up ran or another one holds the claim; 2 when the arguments are wrong.
    """
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("zest._tidy is started by zest, not by hand", file=sys.stderr)
        return 2
    tidy.run_exclusive(argv[0], time.time())
    return 0


if __name__ == "__main__":
    sys.exit(main())

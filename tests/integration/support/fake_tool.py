"""`fake-tool`: a stand-in for the external programs that tasks run.

The harness puts it on PATH. Every invocation records a `fake-tool` event
(with its arguments and working directory) in the test's event log.

    fake-tool argv ARG...        print the arguments it received, as a JSON list
    fake-tool write PATH [TEXT]  write TEXT to PATH (relative to the cwd)
    fake-tool append PATH TEXT   append a line to PATH
    fake-tool print TEXT...      print to stdout
    fake-tool stderr TEXT...     print to stderr
    fake-tool exit CODE          exit with CODE
    fake-tool sleep SECONDS      sleep
    fake-tool pwd                print the working directory
    fake-tool getenv NAME        print an environment variable (empty if unset)
    fake-tool version            print "fake-tool <$FAKE_TOOL_VERSION or 1.0>"
    fake-tool tty                print whether stdin and stdout are terminals
    fake-tool ask QUESTION       print QUESTION, read a line from stdin, print "answer: <line>"
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from zest_testing import record  # noqa: E402


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    command, args = argv[0], argv[1:]
    record("fake-tool", command=command, args=args)

    match command:
        case "argv":
            print(json.dumps(args))
        case "write":
            path = Path(args[0])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(args[1] if len(args) > 1 else "")
        case "append":
            path = Path(args[0])
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(args[1] + "\n")
        case "print":
            print(" ".join(args))
        case "stderr":
            print(" ".join(args), file=sys.stderr)
        case "exit":
            return int(args[0])
        case "sleep":
            import time

            time.sleep(float(args[0]))
        case "pwd":
            print(os.getcwd())
        case "getenv":
            print(os.environ.get(args[0], ""))
        case "version":
            print(f"fake-tool {os.environ.get('FAKE_TOOL_VERSION', '1.0')}")
        case "tty":
            print(f"stdin={'tty' if sys.stdin.isatty() else 'notty'} "
                  f"stdout={'tty' if sys.stdout.isatty() else 'notty'}")
        case "ask":
            print(" ".join(args), flush=True)
            line = sys.stdin.readline().rstrip("\n")
            print(f"answer: {line}")
        case _:
            print(f"fake-tool: unknown command {command!r}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

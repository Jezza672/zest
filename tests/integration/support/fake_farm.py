"""`fake-farm`: a stand-in for a compute farm's blocking submit command.

    fake-farm [OPTION...] -- COMMAND...

Records a `fake-farm.submit` event with the options and the command, runs the
command locally, records `fake-farm.done` with its exit code, and exits with
that code. If it is interrupted or terminated it records `fake-farm.cancelled`,
stops the command, and exits with 130.
"""

import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from zest_testing import record  # noqa: E402


def main(argv: list[str]) -> int:
    if "--" not in argv:
        print("fake-farm: expected `-- COMMAND...`", file=sys.stderr)
        return 2
    split = argv.index("--")
    options, command = argv[:split], argv[split + 1:]
    record("fake-farm.submit", options=options, command=command)

    child = subprocess.Popen(command if len(command) > 1 else command[0], shell=len(command) == 1)

    def cancel(signum, frame):
        record("fake-farm.cancelled", options=options, command=command)
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
        sys.exit(130)

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    code = child.wait()
    record("fake-farm.done", options=options, command=command, code=code)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

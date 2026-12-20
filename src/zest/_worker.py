"""Local worker: runs work items from its pipe, one at a time, for the length of one invocation."""

import os
import pickle
import sys

from zest.exec import procs, protocol, runtime


def main(argv: list[str] | None = None) -> int:
    """Run work items from the pipe on standard input until it closes.

    Each item arrives as a frame and its result goes back as a frame on the original standard output.

    Args:
        argv: The command-line arguments after the program name: the project root. Defaults to `sys.argv[1:]`.

    Returns:
        0 when the pipe closes; 2 when the arguments or the protocol header are wrong; 1 when the result can't
        be written.
    """
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("zest._worker is started by zest, not by hand", file=sys.stderr)
        return 2
    root = argv[0]

    # Take private copies of the pipes, then give fds 0 and 1 to /dev/null, so nothing a task starts holds them.
    inp = os.dup(0)
    outp = os.dup(1)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    os.close(null)

    reader = os.fdopen(inp, "rb")
    try:
        protocol.check_header(reader.readline(), root)
    except protocol.HeaderError as e:
        print(f"zest._worker: {e}", file=sys.stderr)
        return 2
    procs.subreap()
    rt = runtime.Runtime(root)
    while True:
        frame = protocol.read_frame(reader)
        if frame is None:
            rt.close()
            return 0
        envelope = rt.run(pickle.loads(frame))
        data = protocol.encode_frame(pickle.dumps(envelope))
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(outp, view) :]
        except OSError:
            return 1


if __name__ == "__main__":
    sys.exit(main())

"""Records of running invocations in `.zest/live/`."""

import os
import socket
import time

from zest.state import atomic
from zest.state.layout import Layout


def register(layout: Layout, invocation: str) -> str:
    """Note that this invocation is running. Returns the record's path."""
    os.makedirs(layout.live, exist_ok=True)
    path = os.path.join(layout.live, invocation)
    text = f"pid {os.getpid()}\nhost {socket.gethostname()}\nstarted {time.time()}\n"
    atomic.write_atomic(path, text.encode())
    return path


def unregister(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass

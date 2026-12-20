"""Records of running invocations in `.zest/live/`."""

import os
import socket
import time

from zest.state import atomic
from zest.state.layout import Layout


def register(layout: Layout, invocation: str) -> str:
    """Note that this invocation is running.

    Args:
        layout: The project's `.zest/`.
        invocation: The invocation's id.

    Returns:
        The record's path, which `unregister` removes.
    """
    os.makedirs(layout.live, exist_ok=True)
    path = os.path.join(layout.live, invocation)
    text = f"pid {os.getpid()}\nhost {socket.gethostname()}\nstarted {time.time()}\n"
    atomic.write_atomic(path, text.encode())
    return path


def unregister(path: str) -> None:
    """Remove the record of a finished invocation. A record that is already gone is ignored.

    Args:
        path: The path `register` returned.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass

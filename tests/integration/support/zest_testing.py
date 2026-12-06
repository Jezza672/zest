"""Helpers that Zestfiles written by the integration tests can import.

The test harness puts this directory on PYTHONPATH for every `zest` it runs, so
a Zestfile can do `from zest_testing import record`. These are ordinary
module functions, so Zest never treats them as tasks.
"""

import json
import os
import time
import uuid
from pathlib import Path


def record(_event: str, /, **data) -> None:
    """Append an event to the test's event log.

    Call it in a task body to prove the body really ran: a task restored from
    the cache doesn't run its body, so it records nothing.

    The event's own name is stored under "event". A `name` keyword is data
    and is stored under "name"; without one, "name" repeats the event name.
    """
    path = os.environ.get("ZEST_TEST_EVENTS")
    if not path:
        raise RuntimeError("ZEST_TEST_EVENTS isn't set; the task's environment was not inherited")
    entry = {
        "event": _event,
        "name": _event,
        "time": time.time(),
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        **data,
    }
    line = (json.dumps(entry, default=str) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def barrier(name: str, parties: int, timeout: float = 30) -> None:
    """Block until `parties` callers have reached the barrier called `name`.

    If the callers aren't running at the same time this times out and raises,
    so it proves that tasks ran concurrently.
    """
    root = Path(os.environ["ZEST_TEST_BARRIERS"]) / name
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{os.getpid()}-{uuid.uuid4().hex}").touch()
    deadline = time.monotonic() + timeout
    while True:
        arrived = len(list(root.iterdir()))
        if arrived >= parties:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"barrier {name!r}: only {arrived} of {parties} arrived")
        time.sleep(0.02)


def wait_for_file(path: str | os.PathLike, timeout: float = 30) -> None:
    """Block until `path` exists, e.g. a file the test creates to release a task."""
    deadline = time.monotonic() + timeout
    while not Path(path).exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path} never appeared")
        time.sleep(0.02)

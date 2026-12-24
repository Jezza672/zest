"""Heartbeats of running invocations and runs in `.zest/live/`, and the judgement of whether a holder is alive.

An invocation and each running run keep a file whose content changes every heartbeat interval. A process that
waits for a claim reads the file and trusts only change, measured on its own clock, so machines whose clocks
disagree don't matter (wiki Architecture §6, *Claims*, and J31).
"""

import os
import socket
import threading
import time
from collections.abc import Callable
from functools import cache
from typing import NamedTuple, Protocol

from zest.platform import PlatformError, adapter
from zest.state import atomic
from zest.state.layout import Layout

TIMEOUT_VARIABLE = "ZEST_TEST_CLAIM_TIMEOUT"
"""The environment variable that shortens the heartbeat timeout, so tests needn't wait a minute.

It is for Zest's own tests. It isn't a setting and no user documentation mentions it."""

DEFAULT_TIMEOUT = 60.0
"""How long, in seconds, a heartbeat can stay unchanged before its holder counts as stopped."""

BEATS_PER_TIMEOUT = 6
"""How many heartbeats fit in the timeout, so one that is late doesn't make a live holder look stopped."""


def heartbeat_timeout() -> float:
    """Find how long a heartbeat can stay unchanged before its holder counts as stopped.

    Returns:
        The timeout in seconds: 60, or the value of `ZEST_TEST_CLAIM_TIMEOUT` when a test sets it.
    """
    return float(os.environ.get(TIMEOUT_VARIABLE, DEFAULT_TIMEOUT))


def heartbeat_interval() -> float:
    """Find how often a process rewrites its heartbeat.

    Returns:
        The interval in seconds, a sixth of the timeout: 10 by default.
    """
    return heartbeat_timeout() / BEATS_PER_TIMEOUT


@cache
def _machine_text() -> str:
    """Describe where this process runs, for the lines of a heartbeat that tell a reader whether to ask the system.

    Returns:
        The `boot` and `namespace` lines of a heartbeat; a value the platform can't give is left empty.
    """
    try:
        boot, namespace = adapter.boot_id(), adapter.pid_namespace()
    except PlatformError:
        boot, namespace = "", ""
    return f"boot {boot}\nnamespace {namespace}\n"


def _text(counter: int) -> bytes:
    """Make the content of a heartbeat file, which differs for every counter value.

    Args:
        counter: How many times the heartbeat has been written.

    Returns:
        The bytes: the process, its start time, the machine's name, where the process runs and the counter. The
        start time tells a reader on this machine that a process with the same id is another one. It is -1 where the
        platform can't tell.
    """
    pid = os.getpid()
    try:
        start = adapter.process_start_time(pid)
    except OSError, PlatformError:
        start = -1
    return f"pid {pid}\nstart {start}\nhost {socket.gethostname()}\n{_machine_text()}counter {counter}\n".encode()


def register(layout: Layout, name: str) -> str:
    """Write a heartbeat file, which shows that the invocation or run it names is alive.

    Args:
        layout: The project's `.zest/`.
        name: The file's name: an invocation's id, or an invocation's id and a run's id joined by a dot.

    Returns:
        The file's path, which `unregister` removes.
    """
    os.makedirs(layout.live, exist_ok=True)
    path = os.path.join(layout.live, name)
    atomic.write_atomic(path, _text(0))
    return path


def unregister(path: str) -> None:
    """Remove the heartbeat file of an invocation or run that has ended. One that is already gone is ignored.

    Args:
        path: The path `register` returned.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def read_beat(layout: Layout, name: str) -> bytes | None:
    """Read a heartbeat file by opening it, so a network filesystem revalidates it with the server (J31).

    Args:
        layout: The project's `.zest/`.
        name: The heartbeat's name, as `register` was given it.

    Returns:
        The file's bytes; None when there is no such file.
    """
    try:
        with open(os.path.join(layout.live, name), "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def beat_identity(layout: Layout, name: str) -> Identity | None:
    """Read who writes a heartbeat file, as a holder that `Observer.alive` can judge.

    Args:
        layout: The project's `.zest/`.
        name: The heartbeat's name, as `register` was given it.

    Returns:
        The process that writes the file; None when there is no such file or its bytes aren't a heartbeat.
    """
    content = read_beat(layout, name)
    if content is None:
        return None
    fields = dict(line.partition(" ")[::2] for line in content.decode(errors="replace").splitlines())
    try:
        pid = int(fields["pid"])
        start = int(fields.get("start", -1))
    except KeyError, ValueError:
        return None
    return Identity(fields.get("boot", ""), fields.get("namespace", ""), pid, start, name)


def invocation_start(name: str) -> float | None:
    """Read when an invocation started from the name of its heartbeat.

    Args:
        name: A heartbeat's name: an invocation's id, or an invocation's id and a run's id joined by a dot.

    Returns:
        The start in seconds since the epoch; None when the name isn't made from an invocation's id, which
        the tidy-up's own heartbeat isn't.
    """
    stamp, _, rest = name.partition(".")[0].partition("-")
    try:
        return int(stamp, 16) / 1e9 if rest else None
    except ValueError:
        return None


class Heartbeat:
    """Rewrites a heartbeat file every interval on a thread of its own, until it is stopped."""

    def __init__(self, path: str, check: Callable[[], None] | None = None) -> None:
        """Prepare a heartbeat for a file made by `register`.

        Args:
            path: The heartbeat file.
            check: Called on the heartbeat's thread before each rewrite. A run passes the check of its claims
                here, so that after its machine was suspended for longer than the timeout the claims are
                checked at the first beat, before the rewrite makes the run look alive again.
        """
        self.path = path
        self._check = check
        self._counter = 0
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="zest-heartbeat", daemon=True)

    def start(self) -> None:
        """Start rewriting the file."""
        self._thread.start()

    def stop(self) -> None:
        """Stop rewriting the file and wait for the thread to end. The file stays."""
        self._stopped.set()
        if self._thread.is_alive():
            self._thread.join()

    def _loop(self) -> None:
        """Check, then rewrite the file, every interval until stopped."""
        while not self._stopped.wait(heartbeat_interval()):
            self._beat()

    def _beat(self) -> None:
        """Run the check, then rewrite the file."""
        if self._check is not None:
            try:
                self._check()
            except OSError:
                # Whatever the check reads is unavailable for now. It is tried again at the next beat, and the
                # heartbeat goes on, because a heartbeat that stops makes the holder look dead.
                pass
        self._counter += 1
        try:
            atomic.write_atomic(self.path, _text(self._counter))
        except OSError:
            # A heartbeat that can't be written makes waiters treat the holder as stopped after the timeout,
            # which is the safe side. The run itself goes on.
            pass


class Identity(NamedTuple):
    """Which process holds something, and which heartbeat file shows that it is alive."""

    boot: str
    """The boot id of the machine; empty where the platform has none."""
    namespace: str
    """The PID namespace; empty where the platform has none."""
    pid: int
    """The process id."""
    start: int
    """The process's start time in clock ticks since boot; -1 where the platform can't tell."""
    beat: str
    """The name of the heartbeat file that shows the holder is alive."""


def identity(beat: str) -> Identity:
    """Describe this process as a holder.

    Args:
        beat: The name of the heartbeat file that shows this process is alive.

    Returns:
        This process's boot id, PID namespace, id and start time, with the heartbeat's name. A part the platform
        can't tell is left empty or -1.
    """
    pid = os.getpid()
    try:
        return Identity(adapter.boot_id(), adapter.pid_namespace(), pid, adapter.process_start_time(pid), beat)
    except PlatformError:
        return Identity("", "", pid, -1, beat)


class Machine(Protocol):
    """What the liveness check asks the operating system."""

    def boot_id(self) -> str:
        """Identify this boot of the machine; empty when the platform has none."""
        ...

    def pid_namespace(self) -> str:
        """Identify the PID namespace of this process; empty when the platform has none."""
        ...

    def is_alive(self, pid: int) -> bool:
        """Say whether a process exists, a stopped one included.

        Args:
            pid: The process id.
        """
        ...

    def start_time(self, pid: int) -> int:
        """Read when a process started, in clock ticks since boot; -1 when it can't be read.

        Args:
            pid: The process id.
        """
        ...


class SystemMachine:
    """The operating system of this machine, through the platform adapter."""

    def boot_id(self) -> str:
        """Identify this boot of the machine; empty when the platform has none."""
        try:
            return adapter.boot_id()
        except PlatformError:
            return ""

    def pid_namespace(self) -> str:
        """Identify the PID namespace of this process; empty when the platform has none."""
        try:
            return adapter.pid_namespace()
        except PlatformError:
            return ""

    def is_alive(self, pid: int) -> bool:
        """Say whether a process exists, a stopped one included.

        Args:
            pid: The process id.
        """
        return adapter.process_exists(pid)

    def start_time(self, pid: int) -> int:
        """Read when a process started, in clock ticks since boot; -1 when it can't be read.

        Args:
            pid: The process id.
        """
        try:
            return adapter.process_start_time(pid)
        except OSError, PlatformError:
            return -1


class Observer:
    """Judges whether holders are alive, for the length of one process.

    A holder on this machine is asked about directly. A holder anywhere else is alive while its heartbeat keeps
    changing; the observer remembers when it first saw each content, on its own clock. One observer is shared by
    the threads of a process.
    """

    def __init__(
        self,
        layout: Layout,
        clock: Callable[[], float] = time.monotonic,
        machine: Machine | None = None,
        timeout: float | None = None,
    ) -> None:
        """Prepare to judge holders.

        Args:
            layout: The project's `.zest/`, where the heartbeats are.
            clock: Gives the time in seconds. It is only compared with itself, so it needn't agree with any other
                machine's. The monotonic clock by default.
            machine: The operating system. This machine's by default.
            timeout: How long, in seconds, a heartbeat may stay unchanged. `heartbeat_timeout()` by default.
        """
        self.layout = layout
        self._clock = clock
        self._machine: Machine = machine if machine is not None else SystemMachine()
        self._timeout = heartbeat_timeout() if timeout is None else timeout
        self._seen: dict[str, tuple[bytes | None, float]] = {}
        self._lock = threading.Lock()

    def stalled(self, key: str, content: bytes | None) -> bool:
        """Say whether something that is watched for change has stayed the same for the timeout.

        Args:
            key: Names what is watched, such as a heartbeat's name.
            content: What it holds now; None when it doesn't exist.

        Returns:
            True when `content` is what the last calls under `key` saw, for at least the timeout. The first call
            for a key, and a call whose content differs from the last, start the count.
        """
        now = self._clock()
        with self._lock:
            before = self._seen.get(key)
            if before is None or before[0] != content:
                self._seen[key] = (content, now)
                return False
            return now - before[1] >= self._timeout

    def same_machine(self, who: Identity) -> bool:
        """Say whether a holder runs in this boot and PID namespace.

        Args:
            who: The holder.

        Returns:
            True when both the boot id and the PID namespace are known and equal to this process's. A hostname
            isn't used, because containers and cloned machines share them.
        """
        return bool(who.boot) and who.boot == self._machine.boot_id() and who.namespace == self._machine.pid_namespace()

    def alive(self, who: Identity) -> bool:
        """Say whether a holder is alive.

        Args:
            who: The holder.

        Returns:
            For a holder on this machine, whether its process exists with the start time it had when it took the
            claim; a process stopped with Ctrl-Z is alive. For a holder elsewhere, whether its heartbeat has
            changed within the timeout.
        """
        if self.same_machine(who):
            if not self._machine.is_alive(who.pid):
                return False
            return who.start < 0 or self._machine.start_time(who.pid) == who.start
        return not self.stalled(f"beat:{who.beat}", read_beat(self.layout, who.beat))

    def heartbeat_alive(self, name: str) -> bool:
        """Say whether the process that writes a heartbeat file is alive.

        Args:
            name: The heartbeat's name.

        Returns:
            False when there is no such file, or its writer is known to have stopped, by the rules of `alive`. True
            otherwise, so a heartbeat from another machine counts as alive until it has stayed the same for the
            timeout.
        """
        who = beat_identity(self.layout, name)
        return who is not None and self.alive(who)

    @property
    def timeout(self) -> float:
        """How long, in seconds, a heartbeat may stay unchanged before its holder counts as stopped."""
        return self._timeout

    def watch_others(self) -> bool:
        """Start timing every heartbeat whose writer runs elsewhere, so that a later call can tell which stalled.

        A heartbeat that isn't from this machine can only be judged by waiting `timeout` seconds and seeing whether it
        changed. Calling this first, then doing other work, lets that wait overlap with the work.

        Returns:
            True when there is at least one such heartbeat.
        """
        found = False
        try:
            names = os.listdir(self.layout.live)
        except FileNotFoundError:
            return found
        for name in names:
            who = beat_identity(self.layout, name) if ".tmp-" not in name else None
            if who is not None and not self.same_machine(who):
                self.alive(who)
                found = True
        return found

    def stopped(self, who: Identity, older_than: float) -> bool:
        """Say whether a holder is known to have stopped, which is stronger than not being seen alive.

        Args:
            who: The holder.
            older_than: A time in seconds since the epoch. A holder elsewhere counts as stopped only when its
                heartbeat file was last written before it, because it may be a process that was suspended for longer
                than the timeout and will go on.

        Returns:
            For a holder on this machine, whether its process is gone. For a holder elsewhere, whether its
            heartbeat file exists and is older than `older_than`.
        """
        if self.same_machine(who):
            return not self.alive(who)
        try:
            return os.stat(os.path.join(self.layout.live, who.beat)).st_mtime < older_than
        except FileNotFoundError:
            return False

    def beat_stopped(self, name: str, older_than: float) -> bool:
        """Say whether the process that writes a heartbeat file is known to have stopped, by the rules of `stopped`.

        Args:
            name: The heartbeat's name.
            older_than: A time in seconds since the epoch, for a heartbeat from another machine.

        Returns:
            True when the file isn't a heartbeat, or its writer is known to have stopped. False when there is no
            such file.
        """
        if not os.path.lexists(os.path.join(self.layout.live, name)):
            return False
        who = beat_identity(self.layout, name)
        return who is None or self.stopped(who, older_than)

    def oldest_live_start(self) -> float | None:
        """Find when the oldest live invocation started.

        Returns:
            The start in seconds since the epoch; None when no invocation is alive.
        """
        starts = []
        try:
            names = os.listdir(self.layout.live)
        except FileNotFoundError:
            return None
        for name in names:
            started = invocation_start(name)
            if started is not None and ".tmp-" not in name and self.heartbeat_alive(name):
                starts.append(started)
        return min(starts, default=None)

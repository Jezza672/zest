"""Paths under `.zest/`, and creating it (wiki Architecture §6)."""

import os
import time

from zest.platform import adapter
from zest.state import atomic, fsprobe
from zest.state.errors import StateError

CACHEDIR_TAG = (
    b"Signature: 8a477f597d28d172789f06886806bc55\n"
    b"# This file is a cache directory tag created by Zest.\n"
    b"# For information about cache directory tags, see https://bford.info/cachedir/\n"
)


class Layout:
    """The locations inside one project's `.zest/`.

    Attributes:
        root: The project root.
        zest: The `.zest/` directory.
    """

    __slots__ = ("root", "zest")

    def __init__(self, root: str) -> None:
        """Name the locations of a project.

        Args:
            root: The project root.
        """
        self.root = root
        self.zest = os.path.join(root, ".zest")

    def sub(self, *parts: str) -> str:
        """Build a path below `.zest/`.

        Args:
            *parts: The path components below `.zest/`.

        Returns:
            The path.
        """
        return os.path.join(self.zest, *parts)

    @property
    def code(self) -> str:
        """The directory of Zestfile snapshots and code digests."""
        return self.sub("code")

    @property
    def runs(self) -> str:
        """The directory of the invocations' run directories."""
        return self.sub("runs")

    @property
    def live(self) -> str:
        """The directory of records of running invocations."""
        return self.sub("live")

    @property
    def claims(self) -> str:
        """The directory of claims, their markers and their take-over markers."""
        return self.sub("claims")

    @property
    def tmp(self) -> str:
        """The directory of temporary files, on the same filesystem as the cache."""
        return self.sub("tmp")

    @property
    def trash(self) -> str:
        """The directory that files are moved to before they are deleted."""
        return self.sub("trash")

    def run_dir(self, invocation: str) -> str:
        """Find the directory one invocation keeps its files in.

        Args:
            invocation: The invocation's id.

        Returns:
            The path of the directory.
        """
        return os.path.join(self.runs, invocation)

    def snapshot(self, digest: str) -> str:
        """Find where the Zestfile source with a digest is kept.

        Args:
            digest: The source's digest.

        Returns:
            The path of the stored source.
        """
        return os.path.join(self.code, "src", f"{digest}.py")


def exists(root: str) -> bool:
    """Say whether a project has a `.zest/` directory.

    Args:
        root: The project root.

    Returns:
        True when `<root>/.zest` is a directory.
    """
    return os.path.isdir(os.path.join(root, ".zest"))


def create_root(root: str) -> Layout:
    """Create `.zest/` with its `.gitignore` and `CACHEDIR.TAG`, and ask the platform to keep it out of backups.

    This is the one place that creates `.zest/`, so the backup exclusion happens when the directory is first
    made, whichever caller makes it. Does nothing to a `.zest/` that already has its marker files.

    Args:
        root: The project root.

    Returns:
        The project's layout.

    Raises:
        StateError: `.zest/` can't be created.
    """
    layout = Layout(root)
    try:
        os.makedirs(layout.zest, exist_ok=True)
        created = atomic.create_exclusive(layout.sub(".gitignore"), b"*\n")
        atomic.create_exclusive(layout.sub("CACHEDIR.TAG"), CACHEDIR_TAG)
    except OSError as e:
        raise _cannot("create", layout.zest, e) from e
    if created:
        adapter.exclude_from_backup(layout.zest)
    return layout


def _cannot(operation: str, directory: str, error: OSError) -> StateError:
    """Make the error for a failure to create or write under `.zest/`.

    Args:
        operation: What failed, as a verb phrase such as "create".
        directory: The directory involved.
        error: The operating system's error.

    Returns:
        The error, which tells the user to check that the project directory is writable and has space.
    """
    return StateError(
        f"can't {operation} {directory}: {error.strerror or error}\n"
        "check that the project directory is writable and that its filesystem has space, then run zest again"
    )


def ensure(root: str) -> Layout:
    """Create `.zest/` with its `.gitignore` and `CACHEDIR.TAG` and probe its filesystem, once.

    A project that already has `.zest/` and a record of the probe is left alone.

    Args:
        root: The project root.

    Returns:
        The project's layout.

    Raises:
        StateError: `.zest/` can't be created or its filesystem fails the probe.
    """
    layout = Layout(root)
    marker = layout.sub("state", "probed")
    if os.path.exists(marker):
        return layout
    create_root(root)
    try:
        os.makedirs(layout.tmp, exist_ok=True)
        os.makedirs(layout.sub("state"), exist_ok=True)
    except OSError as e:
        raise _cannot("create directories in", layout.zest, e) from e
    fsprobe.probe(layout.tmp)
    try:
        atomic.write_atomic(marker, f"created {time.time()}\n".encode())
    except OSError as e:
        raise _cannot("write the probe record in", layout.sub("state"), e) from e
    return layout


def created_at(layout: Layout) -> float:
    """Find when `.zest/` was created, which says when the first tidy-up is due.

    Args:
        layout: The project's `.zest/`.

    Returns:
        The time the filesystem probe was recorded, in seconds since the epoch. A `.zest/` whose record doesn't
        say gets the record's modification time. Zero when there is no record.
    """
    marker = layout.sub("state", "probed")
    try:
        with open(marker, "rb") as f:
            word, _, stamp = f.read().decode(errors="replace").partition(" ")
        if word == "created":
            return float(stamp)
        return os.stat(marker).st_mtime
    except FileNotFoundError, ValueError:
        return 0.0


def new_invocation_id() -> str:
    """Make an id for an invocation, from the time and the process id."""
    return f"{time.time_ns():x}-{os.getpid():x}"


def store_snapshot(layout: Layout, digest: str, source: bytes) -> None:
    """Keep the exact source of a Zestfile, so workers run what the invoker ran (J5).

    Args:
        layout: The project's `.zest/`.
        digest: The source's digest.
        source: The source's bytes.
    """
    path = layout.snapshot(digest)
    if os.path.exists(path):
        try:
            now = time.time()
            os.utime(path, (now, now))  # a use, so the tidy-up leaves it alone
        except FileNotFoundError:
            pass
        else:
            return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic.create_exclusive(path, source)


def read_snapshot(layout: Layout, digest: str) -> bytes:
    """Read a stored Zestfile source.

    Args:
        layout: The project's `.zest/`.
        digest: The source's digest.

    Returns:
        The source's bytes.

    Raises:
        FileNotFoundError: No source with that digest is stored.
    """
    with open(layout.snapshot(digest), "rb") as f:
        return f.read()

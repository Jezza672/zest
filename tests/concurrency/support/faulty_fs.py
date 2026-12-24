"""A stand-in for the `os` module that makes a local filesystem misbehave the way a network filesystem can.

`zest.state.atomic.fs` is the object the state code makes its publishing calls through. A test replaces it with a
`FaultyFs` and switches on the faults it wants. Each fault is off until the test turns it on, and every call that
isn't affected goes to the real `os` module.

The faults are:

- stale attributes: `stat` and `lstat` keep answering with what they returned when the fault was switched on. Code
  that calls `os.stat` directly sees them only when the test also replaces `os.stat` and `os.lstat` (the `faulty_stat`
  fixture does);
- a retransmitted request: a hard link that has been made reports that the name exists;
- a rename that isn't visible yet: a rename of a file is held back until the test says it has become visible;
- a stale file handle: calls that name a path the test has marked fail with `ESTALE`, as they do for a file that
  was replaced under an open handle;
- a filesystem that doesn't keep its promises: a hard link, a rename or an exclusive create that replaces an
  existing name instead of failing.
"""

import errno
import os
import stat
from collections.abc import Callable
from typing import Any

_REAL_STAT = os.stat
_REAL_LSTAT = os.lstat


class FaultyFs:
    """The `os` module with faults a test can switch on."""

    def __init__(self) -> None:
        """Make a filesystem with every fault switched off."""
        self._frozen: dict[str, os.stat_result] = {}
        self._retransmits = 0
        self._delaying = False
        self._held: list[tuple[str, str]] = []
        self._stale: dict[str, int] = {}
        self._replace_on_link = False
        self._replace_on_rename = False
        self._ignore_exclusive = False

    def __getattr__(self, name: str) -> Callable[..., Any]:
        """Hand every operation that has no fault to the real `os` module.

        Args:
            name: The operation.

        Returns:
            The `os` function of that name.
        """
        return getattr(os, name)

    # switching faults on ---------------------------------------------------------------------------------

    def freeze_attributes(self, *paths: str) -> None:
        """Make `stat` and `lstat` answer with what they say now for each path, whatever happens to it later.

        Both answer with `stat`'s result, so a path that is a symbolic link isn't supported: `lstat` isn't stored
        separately.

        Args:
            paths: The paths whose attributes a client has cached.
        """
        for path in paths:
            self._frozen[os.fspath(path)] = _REAL_STAT(path)

    def refresh_attributes(self) -> None:
        """Let `stat` and `lstat` tell the truth again, as when the attribute cache expires."""
        self._frozen.clear()

    def retransmit_links(self, count: int = 1) -> None:
        """Make the next hard links report `EEXIST` after they have succeeded.

        Args:
            count: How many links are affected.
        """
        self._retransmits = count

    def delay_renames(self) -> None:
        """Hold back renames of files, which return as if they had happened, until `make_visible`."""
        self._delaying = True

    def estale(self, path: str, times: int = 1) -> None:
        """Make calls that name a path fail with `ESTALE`, as when the file was replaced under an open handle.

        Args:
            path: The path.
            times: How many calls fail before the path works again.
        """
        self._stale[os.fspath(path)] = times

    def replace_on_link(self) -> None:
        """Make a hard link onto an existing name replace it instead of failing."""
        self._replace_on_link = True

    def replace_on_rename(self) -> None:
        """Make a rename onto a non-empty directory replace it instead of failing."""
        self._replace_on_rename = True

    def ignore_exclusive(self) -> None:
        """Make an exclusive create of an existing name open it instead of failing."""
        self._ignore_exclusive = True

    def make_visible(self) -> None:
        """Make the held-back renames take effect, in the order they were made.

        A rename whose source has gone meanwhile is dropped, as a server answers a request that nobody is waiting
        for any more. Any other failure of a held-back rename propagates.
        """
        held, self._held = self._held, []
        self._delaying = False
        for src, dst in held:
            try:
                os.replace(src, dst)
            except FileNotFoundError:
                pass

    # the operations ----------------------------------------------------------------------------------------

    @staticmethod
    def _key(path: Any) -> Any:
        """Name a path in the fault tables.

        Args:
            path: A path, or a file descriptor, which no fault applies to.

        Returns:
            The path as a string; a file descriptor unchanged.
        """
        return path if isinstance(path, int) else os.fspath(path)

    def _check_stale(self, *paths: str) -> None:
        """Raise `ESTALE` for a path that has been marked.

        Args:
            paths: The paths a call names.

        Raises:
            OSError: A path is marked; `errno` is `ESTALE`.
        """
        for path in paths:
            left = self._stale.get(self._key(path), 0)
            if left > 0:
                self._stale[self._key(path)] = left - 1
                raise OSError(errno.ESTALE, os.strerror(errno.ESTALE), path)

    def stat(self, path: str, **kwargs: Any) -> os.stat_result:
        """Read a path's attributes, from the cache while they are frozen.

        Args:
            path: The path.
            **kwargs: The arguments of `os.stat`.

        Returns:
            The attributes.
        """
        self._check_stale(path)
        frozen = self._frozen.get(self._key(path))
        return frozen if frozen is not None else _REAL_STAT(path, **kwargs)

    def lstat(self, path: str, **kwargs: Any) -> os.stat_result:
        """Read a path's attributes without following a link, from the cache while they are frozen.

        Args:
            path: The path.
            **kwargs: The arguments of `os.lstat`.

        Returns:
            The attributes.
        """
        self._check_stale(path)
        frozen = self._frozen.get(self._key(path))
        return frozen if frozen is not None else _REAL_LSTAT(path, **kwargs)

    def open(self, path: str, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        """Open a path, failing when it is stale.

        Args:
            path: The path.
            flags: The `os.open` flags.
            mode: The permission bits for a new file.
            **kwargs: The other arguments of `os.open`.

        Returns:
            The file descriptor.
        """
        self._check_stale(path)
        if self._ignore_exclusive:
            flags &= ~os.O_EXCL
        return os.open(path, flags, mode, **kwargs)

    def link(self, src: str, dst: str, **kwargs: Any) -> None:
        """Make a hard link, with the faults of a retransmit and of a filesystem that replaces.

        Args:
            src: The existing file.
            dst: The new name.
            **kwargs: The other arguments of `os.link`.

        Raises:
            FileExistsError: The name exists, or the link has been made and the reply was lost.
        """
        self._check_stale(src, dst)
        if self._replace_on_link and os.path.lexists(dst):
            os.unlink(dst)
        os.link(src, dst, **kwargs)
        if self._retransmits > 0:
            self._retransmits -= 1
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)

    def rename(self, src: str, dst: str, **kwargs: Any) -> None:
        """Rename a path, with the faults of a delayed rename and of a filesystem that replaces.

        Args:
            src: The path to move.
            dst: Its new name.
            **kwargs: The other arguments of `os.rename`.
        """
        self._check_stale(src, dst)
        if self._delaying and not stat.S_ISDIR(_REAL_LSTAT(src).st_mode):
            self._held.append((src, dst))
            return
        if self._replace_on_rename and os.path.isdir(dst):
            for name in os.listdir(dst):
                os.unlink(os.path.join(dst, name))
            os.rmdir(dst)
        os.rename(src, dst, **kwargs)

    def replace(self, src: str, dst: str, **kwargs: Any) -> None:
        """Rename a path over an existing one, held back while renames are delayed.

        Args:
            src: The path to move.
            dst: Its new name.
            **kwargs: The other arguments of `os.replace`.
        """
        self._check_stale(src, dst)
        if self._delaying:
            self._held.append((src, dst))
            return
        os.replace(src, dst, **kwargs)

    def unlink(self, path: str, **kwargs: Any) -> None:
        """Remove a file, failing when it is stale.

        Args:
            path: The file.
            **kwargs: The other arguments of `os.unlink`.
        """
        self._check_stale(path)
        os.unlink(path, **kwargs)

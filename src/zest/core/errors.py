"""Typed errors that carry plain data. `surfaces/cli` maps each to one exit code (J49)."""

from collections import namedtuple


class ZestError(Exception):
    """Base class. `exit_code` is what `zest` exits with when the error reaches the top."""

    exit_code = 1


class UsageError(ZestError):
    """The command line, a Zestfile or the environment is wrong; nothing ran."""

    exit_code = 2


class CheckError(ZestError):
    """A check before anything runs failed (output conflicts, resources, required executors)."""

    exit_code = 2


class RunFailed(ZestError):
    """One or more tasks failed."""

    exit_code = 1


Error = namedtuple("Error", "message")
Error.__doc__ = (
    "What a callback returns when it can't give a value: a message for the user."
)

"""The exceptions that set zest's exit code, which `surfaces/cli` exits with (J49), and `CallbackError`, which a callback
returns when it can't give a value."""

from typing import NamedTuple, Protocol, runtime_checkable


@runtime_checkable
class HasExitCode(Protocol):
    """What the errors that end an invocation have in common: `ZestError`, `state.errors.StateError` and
    `platform.PlatformError`. The three live in layers that don't import each other, so none can subclass
    another."""

    exit_code: int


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


class CallbackError(NamedTuple):
    """What a callback returns when it can't give a value."""

    message: str
    """The message shown to the user."""

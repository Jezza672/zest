"""Calls code from a Zestfile on the invoker's behalf.

That covers choice functions, `@parameter` functions, and what the core asks the frontend for while it expands a
graph: converting a command-line value, calling `each(lambda ...)` and reading the values out of a task's result
(wiki Architecture §1, Layers).

Each call runs with the Zestfile's own directory as the working directory (wiki Architecture §2). Errors
the Zestfile's code raises become `UsageError`s that carry the message.
"""

import contextlib
import os
from collections.abc import Callable, Generator, Iterable
from typing import TYPE_CHECKING, Any

from zest.core import ir
from zest.core.encoding import Encoded, NotEncodable, encode
from zest.core.errors import CallbackError, UsageError
from zest.core.ir import TaskId
from zest.frontend.declarations import TaskDecl
from zest.frontend.loader import LoadedZestfile

if TYPE_CHECKING:
    # zest.frontend.values imports this module, so this import is for annotations only.
    from zest.frontend.values import Slot

SHOWN = 3  # how many choices a listing shows when there are more than SHOWN + 1


@contextlib.contextmanager
def in_directory(directory: str) -> Generator[None]:
    """Run the block with `directory` as the working directory, then go back."""
    saved = os.getcwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(saved)


def call_choices(fn: Callable[[], Iterable[object]], directory: str, name: str) -> list[str]:
    """The choices a `@parameter(choices=fn)` function lists, as text, in the order it gives them.

    Raises `UsageError` when the function fails or doesn't return an iterable.
    """
    try:
        with in_directory(directory):
            listed = [str(choice) for choice in fn()]
    except Exception as e:
        raise UsageError(f"the choices function of `{name}` failed: {e}") from e
    return listed


def call_parameter(
    fn: Callable[[object], Any],
    argument: object,
    directory: str,
    name: str,
) -> Any:  # noqa: ANN401 -- the value a Zestfile's parameter function returns
    """The value a `@parameter` function gives for `argument`.

    Raises `UsageError` with the function's message when it raises.
    """
    try:
        with in_directory(directory):
            return fn(argument)
    except Exception as e:
        raise UsageError(f"`{name}`: {e}") from e


def show_choices(choices: list[str]) -> str:
    """Choices as `a|b|c`. A long list shows its first few and a count: `a|b|c|… (42)`."""
    if len(choices) <= SHOWN + 1:
        return "|".join(choices)
    return "|".join(choices[:SHOWN]) + f"|… ({len(choices)})"


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:
        return "NO_VALUE"


# The value of an encoding that stands in for a default the task takes from its own signature.
NO_VALUE: Any = _Missing()


class ValueTable:
    """The Python values behind the encodings the core sees.

    The core receives each value as an `Encoded`; the task receives the value itself. The table remembers
    the value of every encoding it made, for the length of one invocation. A default is computed when it
    is first asked for, because a `@parameter` function runs only for a run that is going to happen.
    """

    def __init__(self) -> None:
        """Starts with no values remembered."""
        self._python: dict[tuple[str, bytes], object] = {}
        self._defaults: dict[tuple[str, bytes], tuple[Slot, str]] = {}
        self._cache: dict = {}

    def encode(self, value: object) -> Encoded:
        """The encoding of `value`, remembering the value.

        Raises:
            NotEncodable: the value has no canonical encoding.
        """
        enc = encode(value)
        self._python.setdefault((enc.tag, enc.data), value)
        return enc

    def remember(self, enc: Encoded, value: object) -> None:
        """Record `value` as the one behind `enc`."""
        self._python.setdefault((enc.tag, enc.data), value)

    def default_of(self, enc: Encoded, slot: Slot, directory: str) -> None:
        """Record that `enc` is the encoding of the default of `slot`, to be turned into a value on demand."""
        self._defaults.setdefault((enc.tag, enc.data), (slot, directory))

    def default_slot(self, enc: Encoded) -> tuple[Slot, str] | None:
        """The slot and Zestfile directory `enc` is the default or fixed value of, or None."""
        return self._defaults.get((enc.tag, enc.data))

    def python(self, enc: Encoded) -> object:
        """The value that `enc` was made from, or `NO_VALUE` for a default with no encoding.

        Raises:
            UsageError: a `@parameter` function fails for the default.
        """
        if enc.tag.startswith("unencodable:"):
            return NO_VALUE
        key = (enc.tag, enc.data)
        if key not in self._python:
            # Deferred because zest.frontend.values imports this module.
            from zest.frontend import values

            slot, directory = self._defaults[key]
            self._python[key] = values.finish(slot, slot.default, directory, self._cache)[0]
        return self._python[key]


class Callbacks:
    """The Python side of the task specs: parameter types, `each` functions and the values behind encodings.

    Lowering fills it in; the core calls `convert` and `each`; the scheduler calls `result_values`.
    """

    def __init__(self, cwd: str | None = None) -> None:
        """Prepares empty callbacks.

        Args:
            cwd: The directory relative paths on the command line start from. The current directory when omitted.
        """
        self.values = ValueTable()
        # relative paths on the command line start here
        self.cwd = cwd if cwd is not None else os.getcwd()
        self.tasks: dict[TaskId, tuple[LoadedZestfile, TaskDecl]] = {}
        self.functions: dict[str, tuple[object, str]] = {}  # callback id -> (function, its Zestfile's directory)
        self.slots: dict[TaskId, dict[str, Slot]] = {}  # task key -> its parameters
        self._cache: dict = {}

    def convert(self, task: TaskId, name: str, raw: str) -> Encoded | CallbackError:
        """The value of the parameter `name` of `task` from its command-line text, or a `CallbackError`."""
        # Deferred because zest.frontend.values imports this module.
        from zest.frontend import values

        loaded, decl = self.tasks[task]
        try:
            value, enc = values.convert_text(
                self.slots[task][name],
                raw,
                self.cwd,
                decl.name,
                loaded.directory,
                self._cache,
            )
        except UsageError as e:
            return CallbackError(str(e))
        self.values.remember(enc, value)
        return enc

    def passthrough(self, task: TaskId, texts: tuple[str, ...]) -> list:
        """The values of the arguments after `--` for the `*args` parameter of `task`.

        Raises:
            UsageError: a text can't be read as the type of the parameter.
        """
        # Deferred because zest.frontend.values imports this module.
        from zest.frontend import values

        _, decl = self.tasks[task]
        slot = next(s for s in self.slots[task].values() if s.role == ir.Role.ARGS)
        return [values.convert_argument(slot, t, self.cwd, decl.name, self._cache) for t in texts]

    def each(self, callback: str, assignment: tuple[tuple[str, Encoded], ...]) -> list[Encoded] | CallbackError:
        """The values an `each` function gives for the parameter values `assignment`, or a `CallbackError`."""
        fn, directory = self.functions[callback]
        try:
            kwargs = {}
            for name, enc in assignment:
                value = self.values.python(enc)
                if value is not NO_VALUE:
                    kwargs[name] = value
            with in_directory(directory):
                result = list(fn(**kwargs))  # ty: ignore[not-callable]
            return [self.values.encode(v) for v in result]
        except Exception as e:  # noqa: BLE001 -- the user's function may fail with anything
            return CallbackError(f"the function given to `each` failed: {type(e).__name__}: {e}")

    def result_values(
        self, pickled: bytes | None, task: str = "", producer: str = "", kind: str = "task"
    ) -> list[Encoded] | CallbackError:
        """The values in the pickled result of a task or source, which `each` sweeps over, in order.

        A list, a tuple or a range is accepted. `task` is the task that fans out, `producer` the task or
        source whose result it is, and `kind` says which of the two it is, for the message of a `CallbackError`.
        """
        # Kept off the fast path (J45): pickle.
        import pickle

        who = f"{task}: each({producer})" if task else "each"
        try:
            result = pickle.loads(pickled) if pickled is not None else None
        except Exception as e:  # noqa: BLE001 -- unpickling can fail in many ways
            return CallbackError(f"{who} can't read the result of {kind} {producer}: {type(e).__name__}: {e}")
        if not isinstance(result, (list, tuple, range)):
            message = f"{who} needs a list, but {kind} {producer} returned {type(result).__name__}"
            if isinstance(result, (set, frozenset)):
                message += ". Sort it first, so that the order is the same every time"
            return CallbackError(message)
        try:
            return [self.values.encode(v) for v in result]
        except NotEncodable as e:
            return CallbackError(f"{who} can't use a value in the result of {kind} {producer}: {e}")

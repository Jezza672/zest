"""The plain-data description of tasks that the frontend hands to the core (wiki Architecture §2, §9).

Nothing here refers to a Python object from a Zestfile. A task spec holds a name, flags and a locator,
and the fields for parameters, links and outputs.
"""

import hashlib
from enum import IntEnum, IntFlag
from typing import NamedTuple

from zest.core.encoding import Encoded

IR_VERSION = 1


class Kind(IntEnum):
    """What a spec declares."""

    TASK = 0
    SOURCE = 1


class Flag(IntFlag):
    """Properties of a task, combined as a bit set."""

    CACHED = 1
    ALWAYS = 2
    INTERACTIVE = 4
    TEST = 8
    HIDDEN = 16
    REQUIRED = 32


class Role(IntEnum):
    """What a parameter of a task receives."""

    VALUE = 0
    NEEDS = 1
    OUT = 2
    SCRATCH = 3
    ARGS = 4
    INTERACTIVE = 5


class EachKind(IntEnum):
    """Where the values of an `each` come from."""

    LIST = 0  # values given in the declaration
    CALLBACK = 1  # a function of parameters, called in the invoker
    TASK = 2  # the result of a task or source


class WriteKind(IntEnum):
    """What a run writes at a path."""

    OUT = 0  # an output directory
    CREATES = 1  # a `@creates` path
    MODIFIES = 2  # the directory a `@modifies` pattern starts from


TaskId = str
RunId = str


def task_id(full_path: str) -> TaskId:
    """Return the id of a task: the hex digest of its full path.

    Args:
        full_path: The task's absolute Zestfile path, a colon and its name.

    Returns:
        The SHA-256 digest of `full_path` in hex.
    """
    return hashlib.sha256(full_path.encode()).hexdigest()


class Locator(NamedTuple):
    """How a worker finds a task again."""

    zestfile: str  # the path of the Zestfile the worker loads
    module: str  # that Zestfile's module
    name: str  # the object's name (see `frontend.loader.find`)
    directory: str = ""  # the directory the code runs in; the Zestfile's own when empty


class Each(NamedTuple):
    """The values a swept parameter takes."""

    param: str
    kind: EachKind = EachKind.LIST
    values: tuple = ()  # `Encoded` values, for EachKind.LIST
    target: str | None = None  # a task key, for EachKind.TASK
    callback: str | None = None  # names a function, for EachKind.CALLBACK
    args: tuple[str, ...] = ()  # the parameters the callback takes


class Choose(NamedTuple):
    """A dependency picked by the value of the parameter `param`."""

    param: str
    branches: tuple = ()  # (choice, task key) pairs
    default: Encoded | None = None


class ParamSlot(NamedTuple):
    """A parameter of a task."""

    name: str
    role: Role = Role.VALUE
    type_ref: str = ""  # names the parameter's converter
    default: Encoded | None = None  # the encoded default; None when the parameter is required
    keyed: bool = True  # False for `Unkeyed`
    settable: bool = True  # whether a command-line value can reach the parameter
    sweep: Each | None = None  # the `Each` that a parameter declared as `seed: int = each(...)` sweeps by default
    shared: bool = False  # True when a `@parameter` of the Zestfile defines it
    fixed: bool = False  # True when `bind` gave it its value


class Link(NamedTuple):
    """A dependency."""

    param: str | None = None  # the parameter that receives the result; None for the decorator form
    target: str | None = None  # a task key; None when `choose` picks it
    fixed: tuple = ()  # (name, Encoded) pairs
    each: tuple[Each, ...] = ()  # one per swept parameter
    choose: Choose | None = None


class Outputs(NamedTuple):
    """What a task declares it writes."""

    template: str | None = None  # the text of its `Out` template; None for the default directory
    creates: tuple[str, ...] = ()  # path templates, relative to the Zestfile
    modifies: tuple[str, ...] = ()  # patterns, relative to the Zestfile
    local: tuple[str, ...] = ()
    fingerprint: str | None = None


class Write(NamedTuple):
    """A place a run writes."""

    path: str  # absolute
    kind: WriteKind = WriteKind.OUT
    hashed: bool = False  # the path comes from a hash of the run's keyed values (the default directory, or `{hash}`)


class TaskSpec(NamedTuple):
    """A task as plain data."""

    id: TaskId
    full_path: str  # the absolute Zestfile path, a colon and the task's name (wiki Architecture §2)
    locator: Locator
    kind: Kind
    flags: Flag
    name: str
    doc: str = ""
    params: tuple[ParamSlot, ...] = ()
    links: tuple[Link, ...] = ()
    outputs: Outputs = Outputs()
    uses: tuple = ()
    runs_on: tuple = ()
    version: str | None = None
    marks: tuple = ()
    code_digest: str | None = None
    key: str = ""  # the spec's key in the table of an invocation; empty when that is the `id`
    named: bool = True  # False for a task or source that can't be run or listed by name: one bound to a name starting with `_`, or to no name

    @property
    def table_key(self) -> TaskId:
        """The key of the spec in the table of an invocation."""
        return self.key or self.id

    @property
    def hidden(self) -> bool:
        """Whether the task is left out of listings."""
        return bool(self.flags & Flag.HIDDEN)

    @property
    def summary(self) -> str:
        """The first line of the docstring."""
        for line in self.doc.splitlines():
            if line.strip():
                return line.strip()
        return ""

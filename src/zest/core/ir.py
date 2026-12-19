"""The plain-data description of tasks that the frontend hands to the core (wiki Architecture §2, §9).

Nothing here refers to a Python object from a Zestfile. A task spec holds a name, flags and a locator,
and the fields for parameters, links and outputs.
"""

import hashlib
from collections import namedtuple

IR_VERSION = 1

# Kind
TASK = 0
SOURCE = 1

# Flags, as a bit set
CACHED = 1
ALWAYS = 2
INTERACTIVE_FLAG = 4
TEST = 8
HIDDEN = 16
REQUIRED = 32

# ParamSlot roles
VALUE = 0
NEEDS = 1
OUT = 2
SCRATCH = 3
ARGS = 4
INTERACTIVE = 5

# Where the values of an `each` come from
EACH_LIST = 0  # values given in the declaration
EACH_CALLBACK = 1  # a function of parameters, called in the invoker
EACH_TASK = 2  # the result of a task or source

# Write kinds
WRITE_OUT = 0  # an output directory
WRITE_CREATES = 1  # a `@creates` path
WRITE_MODIFIES = 2  # the directory a `@modifies` pattern starts from

TaskId = str
RunId = str


def task_id(full_path: str) -> TaskId:
    """The id of a task: the hex digest of its full path."""
    return hashlib.sha256(full_path.encode()).hexdigest()


# Plain tuples rather than `typing.NamedTuple` or dataclasses: on Python 3.14 those import `annotationlib`
# and `ast`, which the fast path mustn't (R18).

Locator = namedtuple("Locator", "zestfile module name directory", defaults=("",))
Locator.__doc__ = (
    "How a worker finds a task again: the path of the Zestfile it loads, that Zestfile's module, the object's "
    "name (see `frontend.loader.find`) and the directory the code runs in, which is the Zestfile's own when it "
    "is empty."
)

ParamSlot = namedtuple(
    "ParamSlot",
    "name role type_ref default keyed settable sweep shared fixed",
    defaults=(VALUE, "", None, True, True, None, False, False),
)
ParamSlot.__doc__ = (
    "A parameter of a task. `type_ref` names its converter, `default` is the encoded default (None when the "
    "parameter is required), `keyed` is False for `Unkeyed`, `settable` says whether a command-line value can "
    "reach it, `shared` is True when a `@parameter` of the Zestfile defines it, and `fixed` is True when `bind` "
    "gave it its value. `sweep` is the `Each` that a parameter declared as `seed: int = each(...)` sweeps by "
    "default."
)

Each = namedtuple(
    "Each",
    "param kind values target callback args",
    defaults=(EACH_LIST, (), None, None, ()),
)
Each.__doc__ = """The values a swept parameter takes. `values` are `Encoded` for EACH_LIST; `target` is a task key for
EACH_TASK; `callback` names a function for EACH_CALLBACK, which takes the parameters named in `args`."""

Choose = namedtuple("Choose", "param branches default", defaults=((), None))
Choose.__doc__ = """A dependency picked by the value of the parameter `param`: `branches` are (choice, task key) pairs and
`default` an `Encoded` or None."""

Link = namedtuple("Link", "param target fixed each choose", defaults=(None, None, (), (), None))
Link.__doc__ = """A dependency. `param` is the parameter that receives its result, None for the decorator form.
`target` is a task key, None when `choose` picks it. `fixed` are (name, Encoded) pairs and `each` is a tuple of
`Each`, one per swept parameter."""
Outputs = namedtuple("Outputs", "template creates modifies local fingerprint", defaults=(None, (), (), (), None))
Outputs.__doc__ = """What a task declares it writes. `template` is the text of its `Out` template, None for the default
directory; `creates` and `modifies` are path templates and patterns, relative to the Zestfile."""

Write = namedtuple("Write", "path kind hashed", defaults=(WRITE_OUT, False))
Write.__doc__ = """A place a run writes: an absolute path, one of the WRITE_ kinds, and whether the path comes from a
hash of the run's keyed values (the default directory, or a template that uses `{hash}`)."""


class TaskSpec(
    namedtuple(
        "TaskSpec",
        "id full_path locator kind flags name doc params links outputs uses runs_on version marks code_digest key named",
        defaults=("", (), (), Outputs(), (), (), None, (), None, "", True),
    )
):
    """A task as plain data. `full_path` is the absolute Zestfile path, a colon and the task's name (§2).

    `key` is the spec's key in the table of an invocation; it is empty when that is the `id`. An alias made
    with `bind` shares the original's `id` and `full_path`, and has a key of its own. `named` is False for a
    task or source that can't be run or listed by name: one bound to a name starting with `_`, or to no name."""

    __slots__ = ()

    @property
    def table_key(self) -> TaskId:
        """The key of the spec in the table of an invocation."""
        return self.key or self.id

    @property
    def hidden(self) -> bool:
        return bool(self.flags & HIDDEN)

    @property
    def summary(self) -> str:
        """The first line of the docstring."""
        for line in self.doc.splitlines():
            if line.strip():
                return line.strip()
        return ""

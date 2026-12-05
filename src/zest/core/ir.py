"""The plain-data description of tasks that the frontend hands to the core (architecture.md §2, §9).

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

TaskId = str
RunId = str


def task_id(full_path: str) -> TaskId:
    """The id of a task: the hex digest of its full path."""
    return hashlib.sha256(full_path.encode()).hexdigest()


def spec_key(spec: TaskSpec) -> TaskId:
    """The key a task spec has in the table of an invocation: its `id`, except for an alias made with `bind`,
    which shares the original's `id` and so is keyed by the id of the path that names the alias."""
    if spec.full_path.rpartition(":")[2] == spec.name:
        return spec.id
    return task_id(f"{spec.locator.zestfile}:{spec.name}")


# Plain tuples rather than `typing.NamedTuple` or dataclasses: on Python 3.14 those import `annotationlib`
# and `ast`, which the fast path mustn't (R18).

Locator = namedtuple("Locator", "zestfile module name")
Locator.__doc__ = "How a worker finds a task again (R6): the Zestfile's path, its module and the task's name."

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

Each = namedtuple("Each", "param kind values target callback args", defaults=(EACH_LIST, (), None, None, ()))
Each.__doc__ = """The values a swept parameter takes. `values` are `Encoded` for EACH_LIST; `target` is a task key for
EACH_TASK; `callback` names a function for EACH_CALLBACK, which takes the parameters named in `args`."""

Choose = namedtuple("Choose", "param branches default", defaults=((), None))
Choose.__doc__ = """A dependency picked by the value of the parameter `param`: `branches` are (choice, task key) pairs and
`default` an `Encoded` or None."""

Link = namedtuple("Link", "param target fixed each choose", defaults=(None, None, (), (), None))
Link.__doc__ = """A dependency. `param` is the parameter that receives its result, None for the decorator form.
`target` is a task key, None when `choose` picks it. `fixed` are (name, Encoded) pairs and `each` is a tuple of
`Each`, one per swept parameter."""
Outputs = namedtuple(
    "Outputs", "template creates modifies local fingerprint", defaults=(None, (), (), (), None)
)


class TaskSpec(
    namedtuple(
        "TaskSpec",
        "id full_path locator kind flags name doc params links outputs uses runs_on version marks code_digest",
        defaults=("", (), (), Outputs(), (), (), None, (), None),
    )
):
    """A task as plain data. `full_path` is the absolute Zestfile path, a colon and the task's name (§2)."""

    __slots__ = ()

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

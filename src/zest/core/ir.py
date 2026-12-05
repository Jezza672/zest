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
INTERACTIVE = 4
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

TaskId = str


def task_id(full_path: str) -> TaskId:
    """The id of a task: the hex digest of its full path."""
    return hashlib.sha256(full_path.encode()).hexdigest()


# Plain tuples rather than `typing.NamedTuple` or dataclasses: on Python 3.14 those import `annotationlib`
# and `ast`, which the fast path mustn't (R18).

Locator = namedtuple("Locator", "zestfile module name")
Locator.__doc__ = "How a worker finds a task again (R6): the Zestfile's path, its module and the task's name."

ParamSlot = namedtuple(
    "ParamSlot",
    "name role type_ref default keyed settable shared fixed",
    defaults=(VALUE, "", None, True, True, False, False),
)
ParamSlot.__doc__ = (
    "A parameter of a task. `type_ref` names its converter, `default` is the encoded default (None when the "
    "parameter is required), `keyed` is False for `Unkeyed`, `settable` says whether a command-line value can "
    "reach it, `shared` is True when a `@parameter` of the Zestfile defines it, and `fixed` is True when `bind` "
    "gave it its value."
)
Link = namedtuple("Link", "param target fixed each choose", defaults=((), None, None))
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

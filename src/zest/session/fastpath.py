"""The commands that stop after loading: the task list and `--help` (architecture.md §8)."""

from zest.core.ir import TaskSpec


def task_list(specs: dict[str, TaskSpec], show_all: bool) -> list[tuple[str, str]]:
    """(name, one-line description) for each task, in the order the Zestfile defines them."""
    return [(name, spec.summary) for name, spec in specs.items() if show_all or not spec.hidden]


def help_for(specs: list[TaskSpec]) -> list[tuple[str, str]]:
    return [(spec.name, spec.doc) for spec in specs]

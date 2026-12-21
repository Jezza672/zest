"""The internal executor interface (wiki Architecture §7)."""

from collections.abc import Mapping
from enum import StrEnum
from typing import NamedTuple, Protocol

from zest.core.resources import Capacity
from zest.exec.protocol import ResultEnvelope, WorkItem


class Handle:
    """A started item. Executors subclass it to carry what they need."""

    __slots__ = ("id", "item", "terminal")

    def __init__(self, id: int, item: WorkItem) -> None:
        """Create the handle of a started item.

        Args:
            id: The number that identifies the handle among the executor's handles.
            item: The work item that was started.
        """
        self.id = id
        self.item = item
        self.terminal = False
        """Whether the item's process has the invoker's terminal, which the executor sets when it gives it one."""


class Process(StrEnum):
    """What ran an item, in the words of the messages about an item that ended without a result."""

    WORKER = "worker"
    """A worker process of the local executor."""
    JOB = "job"
    """A farm job."""


class End(NamedTuple):
    """An item ended.

    `envelope` is its result. When it is None, `status` is the exit status of the process that ran it and `detail` the
    tail of that process's error output.
    """

    handle: Handle
    envelope: ResultEnvelope | None
    status: int | None = None
    detail: str = ""
    what: Process = Process.WORKER
    """What ran the item, which the message about an end without a result names."""


class Executor(Protocol):
    """The interface an executor implements to run work items.

    Attributes:
        name: The executor's name, as shown to the user.
        capacity: What the executor can give at once. The scheduler only starts a run on it when the run's
            amounts fit in what is left.
    """

    name: str
    capacity: Capacity

    def start(self, item: WorkItem, amounts: Mapping[str, int]) -> Handle:
        """Start running an item.

        Args:
            item: The work item to run.
            amounts: The amount of each resource the item uses. Executors that run every item the same way ignore it.

        Returns:
            The handle that `poll` reports the item's end under.
        """

    def poll(self, timeout: float) -> list[End]:
        """Wait up to `timeout` seconds and find the items that ended.

        Args:
            timeout: The longest time to wait, in seconds.

        Returns:
            One `End` for each item that ended since the last call.
        """

    def cancel(self, handle: Handle) -> None:
        """Stop a started item that hasn't ended.

        Args:
            handle: The handle `start` returned for the item.
        """

    def close(self) -> None:
        """Stop the executor and release what it holds."""

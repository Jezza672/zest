"""An executor that is made when it first starts an item, so that one that isn't used costs nothing."""

from collections.abc import Callable, Mapping
from functools import cached_property

from zest.core.resources import Capacity
from zest.exec.executors.base import End, Executor, Handle
from zest.exec.protocol import WorkItem


class LazyExecutor:
    """Stands for an executor that doesn't exist until an item is started on it.

    A user's executor object is called (`submit`, `close`) only for an invocation that sends it work, and an
    executor that is never started is never closed.
    """

    def __init__(self, name: str, capacity: Capacity, make: Callable[[], Executor]) -> None:
        """Describe the executor without making it.

        Args:
            name: The executor's name, as shown to the user.
            capacity: What the executor can give.
            make: Makes the executor. It is called once, by the first `start`.
        """
        self.name = name
        self.capacity = capacity
        self._make = make

    @cached_property
    def _executor(self) -> Executor:
        """Make the executor on first use.

        Returns:
            The executor.
        """
        return self._make()

    @property
    def made(self) -> bool:
        """Whether the executor has been made."""
        return "_executor" in vars(self)

    def start(self, item: WorkItem, amounts: Mapping[str, int]) -> Handle:
        """Start an item, making the executor first when this is its first.

        Args:
            item: The work item to run.
            amounts: The amount of each resource the item uses.

        Returns:
            The handle that `poll` reports the item's end under.
        """
        return self._executor.start(item, amounts)

    def poll(self, timeout: float) -> list[End]:
        """Find the items that ended.

        Args:
            timeout: The longest time to wait, in seconds.

        Returns:
            One `End` for each item that ended since the last call; empty when nothing has started.
        """
        return self._executor.poll(timeout) if self.made else []

    def cancel(self, handle: Handle) -> None:
        """Stop a started item that hasn't ended.

        Args:
            handle: The handle `start` returned for the item.
        """
        self._executor.cancel(handle)

    def close(self) -> None:
        """Close the executor when it was made."""
        if self.made:
            self._executor.close()

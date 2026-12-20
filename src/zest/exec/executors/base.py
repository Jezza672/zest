"""The internal executor interface (wiki Architecture §7)."""

from typing import NamedTuple, Protocol

from zest.exec.protocol import ResultEnvelope, WorkItem


class Handle:
    """A started item. Executors subclass it to carry what they need."""

    __slots__ = ("id", "item")

    def __init__(self, id: int, item: WorkItem) -> None:
        self.id = id
        self.item = item


class End(NamedTuple):
    """An item ended: with its result, or with `envelope` None, the process's exit status and the tail of
    its error output."""

    handle: Handle
    envelope: ResultEnvelope | None
    status: int | None = None
    detail: str = ""


class Executor(Protocol):
    name: str

    def start(self, item: WorkItem, amounts: dict) -> Handle: ...

    def poll(self, timeout: float) -> list[End]: ...

    def cancel(self, handle: Handle) -> None: ...

    def close(self) -> None: ...

"""Who owns a declaration object (J8, architecture.md §2).

The owner is the Zestfile whose module body is the nearest module-level frame on the stack when the object
is created. An object made at a plugin module's top level has no owner, even when a Zestfile's import
triggered it.
"""

import sys

PREFIX = "zest.zestfiles."

_creation_index: dict[str | None, int] = {}


def current_owner(depth: int = 1) -> str | None:
    """The module name of the owning Zestfile, or None. `depth` is how many frames to skip first."""
    frame = sys._getframe(depth + 1)
    while frame is not None:
        if frame.f_code.co_name == "<module>":
            name = frame.f_globals.get("__name__", "")
            return name if name.startswith(PREFIX) else None
        frame = frame.f_back
    return None


def next_index(owner: str | None) -> int:
    """A creation index per owner, so a worker can find an anonymous declaration again (R6)."""
    index = _creation_index.get(owner, 0)
    _creation_index[owner] = index + 1
    return index


def reset(owner: str | None = None) -> None:
    """Forget creation indexes, for a Zestfile that is about to be executed again."""
    if owner is None:
        _creation_index.clear()
    else:
        _creation_index.pop(owner, None)

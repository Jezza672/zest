"""Who owns a declaration object (J8, wiki Architecture §2).

The owner is the Zestfile whose module body is the nearest module-level frame on the stack when the object
is created. An object made at a plugin module's top level has no owner, even when a Zestfile's import
triggered it.
"""

import sys

PREFIX = "zest.zestfiles."


def current_owner(depth: int = 1) -> str | None:
    """Find the Zestfile whose top-level code is running.

    Args:
        depth: How many frames above the caller to skip before looking for a module-level frame; 0 starts at the
            caller.

    Returns:
        The module name of the nearest module-level frame when it is a Zestfile's; None otherwise.
    """
    frame = sys._getframe(depth + 1)
    while frame is not None:
        if frame.f_code.co_name == "<module>":
            name = frame.f_globals.get("__name__", "")
            return name if name.startswith(PREFIX) else None
        frame = frame.f_back
    return None


def current_module(depth: int = 1) -> str | None:
    """Find the module whose top-level code is running.

    Args:
        depth: How many frames above the caller to skip before looking for a module-level frame; 0 starts at the
            caller.

    Returns:
        The name of the module of the nearest module-level frame; None when there is none.
    """
    frame = sys._getframe(depth + 1)
    while frame is not None:
        if frame.f_code.co_name == "<module>":
            return frame.f_globals.get("__name__")
        frame = frame.f_back
    return None

"""Errors raised by `state`. The core and state layers don't import each other, so these stand alone."""


class StateError(Exception):
    """`.zest/` can't be used, for example because its filesystem lacks an atomic operation."""

    exit_code = 2

"""Wording for lengths of time in what Zest prints."""


def duration_text(seconds: float) -> str:
    """Word a length of time as `0s`, `45s`, `3m12s` or `2h04m`.

    Args:
        seconds: The length in seconds. A negative length is shown as `0s`.

    Returns:
        The wording, in the largest unit that fits, with seconds left out from an hour on.

    Examples:
        >>> duration_text(45)
        '45s'
        >>> duration_text(192)
        '3m12s'
        >>> duration_text(7440)
        '2h04m'
    """
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"

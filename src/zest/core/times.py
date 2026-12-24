"""Wording for lengths of time in what Zest prints."""


def duration_text(seconds: float, tenths: bool = False) -> str:
    """Word a length of time as `0s`, `45s`, `3m12s` or `2h04m`.

    Args:
        seconds: The length in seconds. A negative length is shown as `0s`.
        tenths: Whether a time under ten seconds shows a decimal, as `0.2s`, instead of whole seconds.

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
    if tenths and round(seconds, 1) < 10:
        return f"{max(seconds, 0.0):.1f}s"
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"

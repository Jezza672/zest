"""Following a live log (J39). The log is a file, so a local run and a farm run are followed the same way."""

import os

from zest.state import logs


class Follower:
    """Reads the records appended to a log since the last call."""

    def __init__(self, path: str) -> None:
        """Starts following the log at `path` from its beginning.

        Args:
            path: The log file. It needn't exist yet.
        """
        self.path = path
        self._offset = 0
        self._pending = b""

    def poll(self) -> list[logs.LogRecord]:
        """Returns the records appended to the log since the previous call.

        Returns:
            The new complete records, or an empty list when the file is missing or has no new complete record.
        """
        try:
            if os.stat(self.path).st_size <= self._offset:
                return []
            with open(self.path, "rb") as f:
                f.seek(self._offset)
                data = f.read()
        except FileNotFoundError:
            return []
        self._offset += len(data)
        self._pending += data
        records, used = logs.parse(self._pending)
        self._pending = self._pending[used:]
        return records

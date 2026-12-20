"""Reads the settings of a project (wiki Architecture §3, *Settings*).

A setting is looked for in a command-line flag, then in the `ZEST_*` environment variable named after it, then in the
`[tool.zest]` table of `zest.local.toml` at the project root, then in the same table of `pyproject.toml`. The first
place that sets it wins. Settings are read when a command asks for one, and each file is read once.

Only the settings that the scheduler uses are read here: `cpus` and `local-resources`.
"""

import os
import tomllib
from collections.abc import Mapping

from zest.core.errors import UsageError


class Settings:
    """The settings of one project, read on demand."""

    def __init__(self, root: str, flags: Mapping[str, str], environ: Mapping[str, str]) -> None:
        """Prepare to read settings.

        Args:
            root: The project root, where `zest.local.toml` and `pyproject.toml` are.
            flags: The text given to each setting's command-line flag, by setting name (`cpus` for `-j`).
            environ: The environment variables.
        """
        self.root = root
        self.flags = flags
        self.environ = environ
        self._tables: dict[str, Mapping[str, object]] = {}

    def cpus(self) -> int:
        """Find how many CPUs local tasks may use in total.

        Returns:
            The `cpus` setting; the number of CPUs of the machine when none sets it.

        Raises:
            UsageError: The setting isn't a whole number of at least 1.
        """
        found = self._find("cpus")
        if found is None:
            return os.process_cpu_count() or 1
        if isinstance(found, bool) or not isinstance(found, int) or found < 1:
            raise UsageError(f"`cpus` has to be a whole number of at least 1, not {found!r}")
        return found

    def local_resources(self) -> dict[str, int]:
        """Find the limits of the local machine other than CPUs.

        Returns:
            The `local-resources` setting: the amount of each resource; empty when none sets it.

        Raises:
            UsageError: The setting isn't a table of whole numbers of at least 0.
        """
        found = self._find("local-resources")
        if found is None:
            return {}
        if not isinstance(found, dict) or any(
            isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in found.values()
        ):
            raise UsageError(
                f"`local-resources` has to be a table of whole numbers of at least 0, such as `{{ mem_gb = 16 }}`, "
                f"not {found!r}"
            )
        return found

    def _find(self, name: str) -> object | None:
        """Find where a setting is set and read its value.

        Args:
            name: The setting's name, with hyphens.

        Returns:
            The value from the first place that sets it; None when none does.

        Raises:
            UsageError: A flag or an environment variable isn't a TOML value, or a file can't be read.
        """
        text = self.flags.get(name)
        if text is None:
            variable = "ZEST_" + name.upper().replace("-", "_")
            text = self.environ.get(variable)
        else:
            variable = f"the flag for `{name}`"
        if text is not None:
            try:
                return tomllib.loads(f"value = {text}")["value"]
            except tomllib.TOMLDecodeError as e:
                raise UsageError(f"{variable} isn't a valid value: {text!r} ({e})") from e
        for file in ("zest.local.toml", "pyproject.toml"):
            table = self._table(file)
            if name in table:
                return table[name]
        return None

    def _table(self, file: str) -> Mapping[str, object]:
        """Read the `[tool.zest]` table of a file at the project root.

        Args:
            file: The file's name.

        Returns:
            The table; empty when the file or the table doesn't exist.

        Raises:
            UsageError: The file isn't valid TOML.
        """
        if file not in self._tables:
            path = os.path.join(self.root, file)
            try:
                with open(path, "rb") as f:
                    raw = tomllib.load(f)
            except FileNotFoundError:
                raw = {}
            except tomllib.TOMLDecodeError as e:
                raise UsageError(f"can't read {path}: {e}") from e
            self._tables[file] = raw.get("tool", {}).get("zest", {})
        return self._tables[file]

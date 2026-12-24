"""Reads the settings of a project (wiki Architecture §3, *Settings*).

A setting is looked for in five places, and the first that sets it wins: a command-line flag, the `ZEST_*`
environment variable named after it, the `[tool.zest]` table of `zest.local.toml` at the project root,
`settings(...)` in the Zestfile at the project root, and the same table of `pyproject.toml` at the project root.
Only the project root is read, so a setting in a Zestfile or a `zest.local.toml` anywhere else is ignored.

Settings are read when a command asks for one, and each file is read once. The first setting asked for executes
the root Zestfile for its declarations, so that a misspelled name in `settings(...)` is reported whichever place
sets the value (wiki Architecture §2, *Finding them*).
"""

import os
import re
import tomllib
from collections.abc import Mapping

from zest.core.errors import UsageError
from zest.core.locations import DEFAULT_OUTPUT_DIR
from zest.frontend import loader, types

SETTING_NAMES = ("cache-size", "cpus", "executor", "local-resources", "output-dir", "scratch-dir")
"""The settings, spelled as in `pyproject.toml`."""

FLAG_NAMES = {"cpus": "-j", "executor": "--on"}
"""The command-line flag that sets each setting, as the user types it."""

CPUS_FORM = "a whole number of at least 1"
EXECUTOR_FORM = 'an executor name, a list of names such as `["local", "farm"]`, or `all`'
LOCAL_RESOURCES_FORM = "a table of whole numbers of at least 0, such as `{ mem_gb = 16 }`"
SIZE_FORM = 'a size such as `"500MB"` or `"20GB"`, or a number of bytes'
PATH_FORM = "a path"

DEFAULT_CACHE_SIZE = 5_000_000_000
"""The size the cache is kept under when no setting gives one, in bytes."""

_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
_SIZE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*")


def parse_size(text: str) -> int | None:
    """Read a size written as `500MB`, `20GB` or a plain number of bytes.

    The units are `B`, `KB`, `MB`, `GB` and `TB`, in powers of 1000, in any case. A plain number means bytes.

    Args:
        text: The size as written.

    Returns:
        The size in bytes; None when `text` isn't a size.
    """
    found = _SIZE.fullmatch(text)
    if found is None:
        return None
    unit = _UNITS.get(found[2].upper() or "B")
    if unit is None:
        return None
    return round(float(found[1]) * unit)


class Settings:
    """The settings of one project, read on demand."""

    def __init__(self, root: str, flags: Mapping[str, str], environ: Mapping[str, str]) -> None:
        """Prepare to read settings.

        Args:
            root: The project root, where `zest.local.toml`, the Zestfile and `pyproject.toml` that hold
                settings are.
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
        found = self._find("cpus", CPUS_FORM)
        if found is None:
            return os.process_cpu_count() or 1
        if isinstance(found, bool) or not isinstance(found, int) or found < 1:
            name = FLAG_NAMES["cpus"] if "cpus" in self.flags else "cpus"
            raise UsageError(f"`{name}` has to be {CPUS_FORM}, not {found!r}")
        return found

    def executor(self) -> tuple[str, ...] | None:
        """Find the executors that every task runs on, in order of preference.

        Returns:
            The `executor` setting as a list of names: a single name, a list, or the text `local,farm`
            from a flag or an environment variable. The list `("all",)` stands for every executor. None when no
            setting names any, which leaves each task to its own executors.

        Raises:
            UsageError: The setting isn't a name or a list of names.
        """
        found = self._find("executor", EXECUTOR_FORM, textual=True)
        if found is None:
            return None
        if isinstance(found, str):
            names = [n.strip() for n in found.split(",")]
        elif isinstance(found, list) and all(isinstance(n, str) for n in found):
            names = [n.strip() for n in found]
        else:
            names = []
        if not names or not all(names):
            name = FLAG_NAMES["executor"] if "executor" in self.flags else "executor"
            raise UsageError(f"`{name}` has to be {EXECUTOR_FORM}, not {found!r}")
        return tuple(names)

    def local_resources(self) -> dict[str, int]:
        """Find the limits of the local machine other than CPUs.

        Returns:
            The `local-resources` setting: the amount of each resource; empty when none sets it.

        Raises:
            UsageError: The setting isn't a table of whole numbers of at least 0.
        """
        found = self._find("local-resources", LOCAL_RESOURCES_FORM)
        if found is None:
            return {}
        if not isinstance(found, dict) or any(
            isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in found.values()
        ):
            raise UsageError(f"`local-resources` has to be {LOCAL_RESOURCES_FORM}, not {found!r}")
        return found

    def cache_size(self) -> int:
        """Find the size the cache is kept under.

        Returns:
            The `cache-size` setting in bytes; 5 GB when none sets it.

        Raises:
            UsageError: The setting isn't a size.
        """
        found = self._find("cache-size", SIZE_FORM, textual=True)
        if found is None:
            return DEFAULT_CACHE_SIZE
        size = None
        if isinstance(found, str):
            size = parse_size(found)
        elif isinstance(found, int) and not isinstance(found, bool) and found >= 0:
            size = found
        if size is None:
            raise UsageError(f"`cache-size` has to be {SIZE_FORM}, not {found!r}")
        return size

    def output_dir(self) -> str:
        """Find where default output directories go.

        Returns:
            The `output-dir` setting as written: a relative path is taken next to each Zestfile, and an absolute
            one gets each Zestfile's path within the project added beneath it. `zest-out` when none sets it.

        Raises:
            UsageError: The setting isn't text.
        """
        found = self._find("output-dir", PATH_FORM, textual=True)
        if found is None:
            return DEFAULT_OUTPUT_DIR
        if not isinstance(found, str) or not found:
            raise UsageError(f"`output-dir` has to be {PATH_FORM}, not {found!r}")
        return found

    def scratch_dir(self) -> str | None:
        """Find where `Scratch` directories go.

        Returns:
            The `scratch-dir` setting as an absolute path; None when none sets it, which means the temp directory.
            A relative path starts from the project root, wherever `zest` was started and wherever the setting is
            written, so the directories are always in the same place.

        Raises:
            UsageError: The setting isn't text.
        """
        found = self._find("scratch-dir", PATH_FORM, textual=True)
        if found is None:
            return None
        if not isinstance(found, str) or not found:
            raise UsageError(f"`scratch-dir` has to be {PATH_FORM}, not {found!r}")
        return os.path.abspath(os.path.join(self.root, found))

    def _find(self, name: str, form: str, textual: bool = False) -> object | None:
        """Find where a setting is set and read its value.

        Args:
            name: The setting's name, with hyphens.
            form: What a value has to be, worded for an error message.
            textual: Whether text from a flag or an environment variable is the value itself. Otherwise it is
                read as a TOML value, so that a table can be written as an inline table.

        Returns:
            The value from the first place that sets it; None when none does.

        Raises:
            UsageError: A flag or an environment variable isn't a TOML value, a file can't be read, or the project's
                Zestfile names a setting that doesn't exist.
        """
        declared = self._zestfile()
        text = self.flags.get(name)
        if text is None:
            variable = "ZEST_" + name.upper().replace("-", "_")
            text = self.environ.get(variable)
        else:
            variable = f"`{FLAG_NAMES.get(name, '--' + name)}`"
        if text is not None:
            if textual:
                return text.strip()
            try:
                return tomllib.loads(f"value = {text}")["value"]
            except tomllib.TOMLDecodeError as e:
                raise UsageError(f"{variable} isn't a valid value: {text!r} ({e}); give {form}") from e
        local = self._table("zest.local.toml")
        if name in local:
            return local[name]
        if name in declared:
            return declared[name]
        return self._table("pyproject.toml").get(name)

    def _zestfile(self) -> Mapping[str, object]:
        """Read what the Zestfile at the project root gave to `settings(...)`.

        Returns:
            The settings, by name with hyphens; empty when the root has no Zestfile or it sets none.

        Raises:
            UsageError: The Zestfile can't be loaded, or names a setting that doesn't exist.
        """
        key = "Zestfile.py"
        if key not in self._tables:
            found: dict[str, object] = {}
            for given, value in loader.declared_settings(self.root).items():
                name = given.replace("_", "-")
                if name not in SETTING_NAMES:
                    close = types.closest(given, [n.replace("-", "_") for n in SETTING_NAMES])
                    hint = f" Did you mean `{close[0]}`?" if close else ""
                    known = ", ".join(f"`{n.replace('-', '_')}`" for n in SETTING_NAMES)
                    raise UsageError(
                        f"`settings(...)` in the project's Zestfile has no setting `{given}`.{hint}\nthe settings are: {known}"
                    )
                found[name] = value
            self._tables[key] = found
        return self._tables[key]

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

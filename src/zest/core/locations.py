"""Output locations computed from parameter values alone (wiki Architecture §4, J13).

Everything here is pure: plain names, encodings and strings in, strings out. Nothing reads files or runs
sources, so `--help` and `--where` can answer before anything has run.
"""

import hashlib
import os
import re
from collections.abc import Iterable, Mapping

from zest.core.encoding import Encoded
from zest.core.errors import UsageError

HASH_LENGTH = 12
DEFAULT_OUTPUT_DIR = "zest-out"

_FIELD = re.compile(r"\{([^{}]*)\}")


def location_hash(assignment: Iterable[tuple[str, Encoded]], keyed: Iterable[str] | None = None) -> str:
    """Compute the hash that names a run's default output directory.

    Values are taken in name order. A `Path` counts by its path.

    Args:
        assignment: Every parameter's name and encoded value.
        keyed: The names that count; None counts every name. `Unkeyed` parameters are left out by leaving them
            out of `keyed`.

    Returns:
        12 hex characters.
    """
    wanted = None if keyed is None else set(keyed)
    h = hashlib.sha256()
    for name, encoded in sorted(assignment, key=lambda item: item[0]):
        if wanted is not None and name not in wanted:
            continue
        key = name.encode()
        h.update(len(key).to_bytes(4, "big") + key + len(encoded.data).to_bytes(8, "big") + encoded.data)
    return h.hexdigest()[:HASH_LENGTH]


def template_fields(template: str) -> list[str]:
    """List the names in braces in a template, in order of appearance.

    Args:
        template: An output template such as `build/{top}/{hash}`.

    Returns:
        The field names, one for each occurrence.
    """
    return [m.group(1) for m in _FIELD.finditer(template)]


def values_behind(template: str | None, assignment: Iterable[str], keyed: Iterable[str]) -> list[str]:
    """Find the values a location depends on.

    Those are the values the template names, and the keyed values that its `{hash}` covers. A location with no
    template (the default directory) is covered by the hash alone, so every keyed value counts.

    Args:
        template: The output template, or None for the default directory.
        assignment: The names of the run's parameters, in order.
        keyed: The names of the keyed parameters.

    Returns:
        The names of those values, in the order of `assignment`.
    """
    keyed = set(keyed)
    if template is None:
        wanted = keyed
    else:
        wanted = {f for f in template_fields(template) if f != "hash"}
        if "hash" in template_fields(template):
            wanted |= keyed
    return [n for n in assignment if n in wanted]


def render_template(
    template: str,
    assignment: Mapping[str, Encoded],
    keyed: Iterable[str],
) -> str:
    """Fill in an output template with the run's parameter values.

    Each `{name}` becomes the display text of that parameter's value. `{hash}` stands for the keyed values the
    template doesn't name.

    Args:
        template: The output template.
        assignment: Every parameter's name and encoded value.
        keyed: The names of the keyed parameters.

    Returns:
        The template with its fields filled in.

    Raises:
        UsageError: The template names something that isn't a parameter of the run.
    """
    keyed = set(keyed)
    named = {f for f in template_fields(template) if f != "hash"}
    for field in named:
        if field not in assignment:
            known = ", ".join(f"`{n}`" for n in sorted(assignment)) or "none"
            raise UsageError(
                f"the output template `{template}` names `{{{field}}}`, which isn't a parameter of the task. "
                f"The task's parameters are: {known}"
            )
    rest = location_hash(((n, e) for n, e in assignment.items() if n not in named), keyed - named)

    def fill(match: re.Match[str]) -> str:
        """Render one `{field}` of the template.

        Args:
            match: The match for the field.

        Returns:
            The hash for `{hash}`, otherwise the display text of the parameter the field names.
        """
        field = match.group(1)
        return rest if field == "hash" else assignment[field].text

    return _FIELD.sub(fill, template)


def output_root(zestfile_dir: str, project_root: str, output_dir: str = DEFAULT_OUTPUT_DIR) -> str:
    """Find the directory that holds the default output directories of a Zestfile's tasks.

    A relative `output-dir` is taken next to the Zestfile. An absolute one gets the Zestfile's path within the
    project added beneath it, so that Zestfiles that share it don't clash.

    Args:
        zestfile_dir: The directory of the Zestfile.
        project_root: The project root.
        output_dir: The `output-dir` setting.

    Returns:
        The directory, absolute and normalised.
    """
    if os.path.isabs(output_dir):
        return os.path.normpath(os.path.join(output_dir, os.path.relpath(zestfile_dir, project_root)))
    return os.path.normpath(os.path.join(zestfile_dir, output_dir))


def default_location(zestfile_dir: str, task: str, run_hash: str, output_dir: str = DEFAULT_OUTPUT_DIR) -> str:
    """Name the default output directory of a run: `<output_dir>/<task>/<hash>`.

    Args:
        zestfile_dir: The directory of the task's Zestfile, which a relative `output_dir` starts from.
        task: The task's name.
        run_hash: The hash from `location_hash`.
        output_dir: The `output-dir` setting.

    Returns:
        The directory, absolute and normalised.
    """
    return os.path.normpath(os.path.join(zestfile_dir, output_dir, task, run_hash))


def templated_location(zestfile_dir: str, rendered: str) -> str:
    """Turn a rendered output template into the directory it names.

    Args:
        zestfile_dir: The directory of the task's Zestfile, which the template is relative to.
        rendered: The output of `render_template`.

    Returns:
        The directory, absolute and normalised.
    """
    return os.path.normpath(os.path.join(zestfile_dir, rendered))


def run_location(
    zestfile_dir: str,
    task: str,
    template: str | None,
    assignment: Mapping[str, Encoded],
    keyed: Iterable[str],
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> str:
    """Compute the absolute output directory of a run.

    Without a template it is `<output_dir>/<task>/<hash>` next to the Zestfile, the hash covering the keyed
    values. With one, it is the template rendered and taken relative to the Zestfile's directory. It depends on
    parameter values only.

    Args:
        zestfile_dir: The directory of the task's Zestfile.
        task: The task's name.
        template: The task's output template, or None for the default directory.
        assignment: Every parameter's name and encoded value.
        keyed: The names of the keyed parameters.
        output_dir: The `output-dir` setting.

    Returns:
        The directory, absolute and normalised.
    """
    keyed = list(keyed)
    if template is None:
        return default_location(zestfile_dir, task, location_hash(assignment.items(), keyed), output_dir)
    return templated_location(zestfile_dir, render_template(template, assignment, keyed))


def modifies_start(zestfile_dir: str, pattern: str) -> str:
    """Find the directory a `@modifies` pattern starts from. The run's key has one component for each such directory.

    That is the longest leading run of the pattern's `/`-separated parts that have no `*` or `?`. A pattern
    without a wildcard names one file and starts from that file. Only wildcard-free parts are taken, so the
    result doesn't depend on what is on disk.

    Args:
        zestfile_dir: The directory of the task's Zestfile, which a relative pattern starts from.
        pattern: A pattern given to `@modifies`, using `/`.

    Returns:
        The absolute, normalised path of the directory; of the file itself when the pattern has no wildcard. A
        pattern whose first part has a wildcard starts from the Zestfile's directory.

    Examples:
        `rtl/**/*.sv` in `/p` starts from `/p/rtl`; `VERSION` in `/p` starts from `/p/VERSION`; `*.txt` in `/p`
        starts from `/p`.
    """
    parts = pattern.split("/")
    fixed = []
    for part in parts:
        if any(c in part for c in "*?"):
            break
        fixed.append(part)
    return os.path.normpath(os.path.join(zestfile_dir, *fixed)) if fixed else os.path.normpath(zestfile_dir)

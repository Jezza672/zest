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
    """12 hex characters over the keyed part of `assignment`.

    Values are taken in name order. `keyed` lists the names that count; `None` counts every name. `Unkeyed`
    parameters are left out by leaving them out of `keyed`. A `Path` counts by its path.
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
    """The names in braces in `template`, in order of appearance."""
    return [m.group(1) for m in _FIELD.finditer(template)]


def values_behind(template: str | None, assignment: Iterable[str], keyed: Iterable[str]) -> list[str]:
    """The names, in the order of `assignment`, of the values a location depends on.

    Those are the values the template names, and the keyed values that its `{hash}` covers. A location with no
    template (the default directory) is covered by the hash alone, so every keyed value counts.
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
    """`template` with each `{name}` replaced by the display text of that parameter's value.

    `{hash}` stands for the keyed values the template doesn't name. Raises `UsageError` for a name that
    isn't a parameter of the run.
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
        field = match.group(1)
        return rest if field == "hash" else assignment[field].text

    return _FIELD.sub(fill, template)


def default_location(zestfile_dir: str, task: str, run_hash: str, output_dir: str = DEFAULT_OUTPUT_DIR) -> str:
    """`<output_dir>/<task>/<hash>`, with a relative `output_dir` taken next to the Zestfile.

    The result is absolute and normalised.
    """
    return os.path.normpath(os.path.join(zestfile_dir, output_dir, task, run_hash))


def templated_location(zestfile_dir: str, rendered: str) -> str:
    """The absolute, normalised directory a rendered template names, relative to the Zestfile's directory."""
    return os.path.normpath(os.path.join(zestfile_dir, rendered))


def run_location(
    zestfile_dir: str,
    task: str,
    template: str | None,
    assignment: Mapping[str, Encoded],
    keyed: Iterable[str],
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> str:
    """The absolute output directory of a run.

    Without a template it is `<output_dir>/<task>/<hash>` next to the Zestfile, the hash covering the keyed
    values. With one, it is the template rendered and taken relative to the Zestfile's directory. Depends on
    parameter values only.
    """
    keyed = list(keyed)
    if template is None:
        return default_location(zestfile_dir, task, location_hash(assignment.items(), keyed), output_dir)
    return templated_location(zestfile_dir, render_template(template, assignment, keyed))

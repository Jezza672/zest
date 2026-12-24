"""Resolving the values of a task's parameters before anything runs (wiki Architecture §3).

For each requested task this finds, for every parameter, the first of: the value `bind` fixed, a prefixed
command-line value for the task, an unprefixed command-line value, then the default in the code. Text is
converted with the type hints and `@parameter` definitions of the Zestfile that owns the task, and each
value is encoded for the core. Errors (unknown names, bad values, missing values, unused prefixes, a value
for a parameter that can't take one) are raised as `UsageError` with "did you mean" suggestions drawn from
the same choice lists that `--help` and completion use.
"""

import hashlib
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import StrEnum
from pathlib import PurePath
from typing import Any, NamedTuple

from zest.core import ir
from zest.core.encoding import Encoded, NotEncodable, encode, encode_param, unencodable
from zest.core.errors import UsageError
from zest.frontend import callbacks, types
from zest.frontend.declarations import (
    ChooseDecl,
    EachDecl,
    Needs,
    ParameterDecl,
    TaskDecl,
)
from zest.frontend.loader import LoadedZestfile
from zest.frontend.types import MISSING, Converter, ConvertError


class Origin(StrEnum):
    """Where a parameter's value came from."""

    COMMAND_LINE = "command line"
    PRESET = "preset"
    LOCAL = "zest.local.toml"
    DEFAULT = "default"
    BOUND = "bind"
    LINKED = "link"
    REQUIRED = "required"


class Definition:
    """A `@parameter`, read once: the converter and default of its argument, and its type names."""

    __slots__ = (
        "argument",
        "converter",
        "decl",
        "default",
        "directory",
        "owner",
        "returns",
    )

    def __init__(self, decl: ParameterDecl, owner: str, directory: str) -> None:
        """Read a `@parameter` function's argument, default and types.

        Args:
            decl: The declaration of the `@parameter`.
            owner: The key of the Zestfile that declares it.
            directory: The Zestfile's directory, where its functions run.

        Raises:
            UsageError: The function doesn't take exactly one argument.
        """
        found = types.read_parameters(decl.fn)
        if len(found) != 1 or found[0].kind == types.ParameterKind.VARARGS:
            raise UsageError(
                f"the `@parameter` function `{decl.name}` must take exactly one argument, "
                f"which Zest reads from the command line"
            )
        param = found[0]
        self.decl = decl
        self.owner = owner
        self.directory = directory
        self.argument = param.name
        self.default = param.default
        hint = types.evaluate(param.hint, decl.fn.__globals__)
        while hasattr(hint, "inner"):
            hint = hint.inner
        if hint is MISSING:
            self.converter: Converter = types.inferred(param.default)
        else:
            self.converter = types.converter_for(hint, decl.fn.__globals__)
        returned = types.evaluate(types.annotations_of(decl.fn).get("return", MISSING), decl.fn.__globals__)
        self.returns = "" if returned is MISSING else types.hint_name(returned)

    @property
    def ref(self) -> str:
        """The identifier that stands for the parameter in cache keys."""
        return f"param:{self.owner}::{self.decl.name}"

    def describe(self) -> str:
        """Describe the argument's type and the returned type, for comparing two definitions."""
        return f"{self.converter.ref} -> {self.returns or 'unannotated'}"

    def choices(self) -> list[str] | None:
        """Find the valid spellings of the argument.

        Returns:
            The choices the `choices=` function gives, or the type's own; None when the type has no fixed set.

        Raises:
            UsageError: The `choices=` function fails or doesn't return an iterable.
        """
        if self.decl.choices is not None:
            return callbacks.call_choices(self.decl.choices, self.directory, self.decl.name)
        return self.converter.choices()


def definition_of(loaded: LoadedZestfile, decl: ParameterDecl) -> Definition:
    """The definition of a `@parameter` of this Zestfile, built the first time it is asked for.

    Args:
        loaded: The Zestfile that defines the parameter.
        decl: The parameter's declaration.

    Returns:
        The parameter's definition.
    """
    if decl.definition is None:
        decl.definition = Definition(decl, loaded.module_name, loaded.directory)
    return decl.definition


def definition(loaded: LoadedZestfile, name: str) -> Definition | None:
    """Find a `@parameter` of a Zestfile, reading it the first time.

    Args:
        loaded: The Zestfile.
        name: The `@parameter` function's name.

    Returns:
        The definition; None when the Zestfile has no such `@parameter`.

    Raises:
        UsageError: The function doesn't take exactly one argument.
    """
    decl = loaded.parameters.get(name)
    return None if decl is None else definition_of(loaded, decl)


def absolute(value: Any, directory: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
    """Take every relative `Path` in a value against a directory.

    Args:
        value: The value; paths inside lists, tuples, sets and dicts are changed too.
        directory: The directory relative paths start at.

    Returns:
        The value with its relative paths made absolute and normalised.
    """
    if isinstance(value, PurePath):
        return value if value.is_absolute() else type(value)(os.path.normpath(os.path.join(directory, value)))
    if isinstance(value, list):
        return [absolute(v, directory) for v in value]
    if isinstance(value, tuple):
        return tuple(absolute(v, directory) for v in value)
    if isinstance(value, (set, frozenset)):
        return type(value)(absolute(v, directory) for v in value)
    if isinstance(value, dict):
        return {absolute(k, directory): absolute(v, directory) for k, v in value.items()}
    return value


def encode_value(value: Any, directory: str) -> Encoded:  # noqa: ANN401 -- a value from a Zestfile
    """Encode a default or bound value, with relative paths taken against a directory.

    A value with no canonical encoding gets a stand-in that names its type and carries a digest of its pickle.

    Args:
        value: The value.
        directory: The directory relative paths start at.

    Returns:
        The encoding.
    """
    try:
        return encode(absolute(value, directory))
    except NotEncodable:
        return _stand_in(value)


def _stand_in(value: object) -> Encoded:
    """Make the stand-in for a value that has no canonical encoding.

    The stand-in's bytes are a digest of the value's pickle, so a value that pickles the same as it did in an
    earlier invocation keeps the same key. A pickle that varies between runs, such as that of a set of strings,
    gives a new key each time.

    Args:
        value: The value.

    Returns:
        A stand-in with a digest; with no bytes when the value can't be pickled.
    """
    name = type(value).__name__
    # Deferred so that the commands that stop after loading don't import pickle (wiki Architecture-justifications, J45).
    import pickle

    try:
        return unencodable(name, hashlib.sha256(pickle.dumps(value)).digest())
    except Exception:  # noqa: BLE001 -- any pickling failure leaves the value without a key
        return unencodable(name)


class Slot(NamedTuple):
    """One parameter of a task, ready to resolve: its role, converter, definition and default."""

    name: str
    """The parameter's name."""
    role: ir.Role
    """What the parameter is for: a value, a dependency, an output directory and so on."""
    converter: Converter
    """Reads command-line text as the parameter's type."""
    shared: Definition | None
    """The `@parameter` that defines it."""
    default: Any
    """The default value, MISSING when there is none."""
    keyed: bool
    """Whether the value counts towards the cache key; False for an `Unkeyed` parameter."""
    template: str | None
    """The text of an `Out` template."""
    fixed: Origin | None
    """Origin.BOUND when `bind` gave the value, Origin.LINKED when the `needs` link that reaches the task did."""
    settable: bool
    """Whether a command-line value can set the parameter."""
    supplied: Origin = Origin.DEFAULT
    """Where `default` comes from when it isn't the default in the code: a preset or `zest.local.toml`."""


class Preset(NamedTuple):
    """The preset chosen with `--preset`, as each Zestfile that declares it gives it."""

    name: str
    """The preset's name; empty when none is chosen."""
    declared: Mapping[str, Mapping[str, Any]]
    """The values the preset gives in each Zestfile that declares it, by the Zestfile's path, outermost first."""

    def values_for(self, path: str) -> dict[str, Any]:
        """Find the values the preset gives the tasks of a Zestfile.

        Every task of the invocation takes the values by name, as it takes a command-line value. A Zestfile that
        declares the preset itself takes its own values over the ones other Zestfiles declare.

        Args:
            path: The path of the Zestfile whose tasks take the values.

        Returns:
            The raw values by parameter name. Where Zestfiles other than `path` give a name, the outermost wins.
        """
        found: dict[str, Any] = {}
        for other, given in reversed(list(self.declared.items())):
            if other != path:
                found.update(given)
        found.update(self.declared.get(path, {}))
        return found


NO_PRESET = Preset("", {})
"""What `--preset` not being given means."""


def chosen_preset(name: str, files: Iterable[LoadedZestfile]) -> Preset:
    """Collect what the chosen preset gives in each Zestfile that declares it.

    Args:
        name: The name given to `--preset`; empty when none is.
        files: The loaded Zestfiles, outermost first.

    Returns:
        The preset; `NO_PRESET` when `name` is empty.
    """
    if not name:
        return NO_PRESET
    return Preset(name, {f.path: f.presets[name] for f in files if name in f.presets})


def _spelling(value: Any) -> str | None:  # noqa: ANN401 -- a value from a Zestfile or a TOML file
    """Write a plain value as command-line text, so that a parameter's type can check it.

    Args:
        value: A value from a preset or `zest.local.toml`.

    Returns:
        The text; None for a value with no command-line spelling, which isn't checked.
    """
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, PurePath):
        return os.fspath(value)
    if isinstance(value, (list, tuple)):
        parts = [_spelling(v) for v in value]
        return None if any(p is None for p in parts) else ",".join(p for p in parts if p is not None)
    return None


def _read_personal(slot: Slot, text: str, shown: Any, directory: str, where: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
    """Read the text of a preset or `zest.local.toml` value as the parameter's type.

    Args:
        slot: The parameter.
        text: The value, written as command-line text.
        shown: The value as the file gave it, for the message.
        directory: The Zestfile's directory, which relative paths start at.
        where: Where the value comes from, worded for the message.

    Returns:
        The typed value.

    Raises:
        UsageError: The text isn't a valid spelling of the parameter's type.
    """
    try:
        return slot.converter.convert(text, directory)
    except ConvertError as e:
        raise UsageError(f"can't use `{shown}` for `{slot.name}` from {where}: {e.message}") from e


def _personal(loaded: LoadedZestfile, found: list[Slot], preset: Preset) -> list[Slot]:
    """Replace the defaults of the parameters that a preset or the `zest.local.toml` next to the Zestfile sets.

    The preset wins over `zest.local.toml`, and both win over the default in the code. A parameter that `bind` or a
    link fixes keeps its value, and a dependency, an output or the pass-through arguments take none. Text is read as
    the parameter's type, and any other value has to be one the type accepts when written as command-line text.

    Args:
        loaded: The Zestfile that owns the task.
        found: The task's parameters.
        preset: The chosen preset.

    Returns:
        The parameters, with the defaults replaced.

    Raises:
        UsageError: A value can't be read as the parameter's type or can't be encoded.
    """
    chosen = preset.values_for(loaded.path)
    result = []
    for slot in found:
        if slot.name in chosen:
            given, origin = chosen[slot.name], Origin.PRESET
        elif slot.name in loaded.local:
            given, origin = loaded.local[slot.name], Origin.LOCAL
        else:
            result.append(slot)
            continue
        if not slot.settable or slot.role not in (ir.Role.VALUE, ir.Role.INTERACTIVE):
            result.append(slot)
            continue
        where = f"preset `{preset.name}`" if origin == Origin.PRESET else "zest.local.toml"
        if isinstance(given, str):
            given = _read_personal(slot, given, given, loaded.directory, where)
        elif slot.shared is None:
            spelled = _spelling(given)
            if spelled is not None and not isinstance(slot.converter, types.UnsupportedType):
                _read_personal(slot, spelled, given, loaded.directory, where)
        try:
            encode(absolute(given, loaded.directory))
        except NotEncodable as e:
            raise UsageError(f"the value of `{slot.name}` in {where}: {e}") from e
        result.append(slot._replace(default=given, supplied=origin))
    return result


def _implicit(decl: TaskDecl, taken: set[str]) -> list[Slot]:
    """List the parameters a task takes that its function doesn't declare.

    These are the one a `choose` picks a dependency by, and those a function given to `each` asks for.

    Args:
        decl: The task.
        taken: The names of the parameters the function declares. Each name that is added to the result is added to
            this set too.

    Returns:
        One slot for each parameter that is added.
    """
    found: list[Slot] = []

    def add(slot: Slot) -> None:
        """Add a slot unless its name is taken.

        Args:
            slot: The slot.
        """
        if slot.name not in taken:
            taken.add(slot.name)
            found.append(slot)

    def sweep(each: EachDecl) -> None:
        """Add the parameters a function given to `each` asks for.

        Args:
            each: The `each`. Anything other than a function is ignored.
        """
        if not hasattr(each.arg, "__code__"):
            return
        declared = {p.name: p for p in types.read_parameters(each.arg)}
        for info in types.classify(each.arg):
            if info.role != ir.Role.ARGS:
                bare = declared[info.name].hint is MISSING and info.default is MISSING
                add(
                    Slot(
                        info.name,
                        ir.Role.VALUE,
                        types.AutoType() if bare else info.converter,
                        None,
                        info.default,
                        info.keyed,
                        None,
                        None,
                        True,
                    )
                )

    own = types.read_parameters(decl.fn)
    for p in own:
        if isinstance(p.default, EachDecl):
            sweep(p.default)
    for needs in [
        *decl.links,
        *(p.default for p in own if isinstance(p.default, Needs)),
    ]:
        target = needs.target
        if isinstance(target, ChooseDecl):
            default = MISSING if target.default is None else target.default
            add(
                Slot(
                    target.param,
                    ir.Role.VALUE,
                    types.LiteralType(tuple(target.branches)),
                    None,
                    default,
                    True,
                    None,
                    None,
                    True,
                )
            )
        for value in needs.fixed.values():
            if isinstance(value, EachDecl):
                sweep(value)
    return found


def slots(
    loaded: LoadedZestfile, decl: TaskDecl, link_fixed: Mapping[str, Any] | None = None, preset: Preset = NO_PRESET
) -> list[Slot]:
    """Work out the parameters of a task, with `@parameter` definitions applied and `bind` values fixed.

    A `choose` adds the parameter it picks by, and a function given to `each` adds the parameters it asks for.
    A task or source that no Zestfile owns uses its own type hints, whichever Zestfile's `@parameter`
    definitions are loaded. The defaults from the chosen preset and `zest.local.toml` replace the ones in
    the code (see `_personal`).

    Args:
        loaded: The Zestfile that owns the task.
        decl: The task.
        link_fixed: The values that the `needs` link which reaches the task fixes.
        preset: The chosen preset.

    Returns:
        One slot for each parameter, the function's own first.

    Raises:
        UsageError: `bind` or the link names a parameter the task doesn't have, or fixes a value that can't be
            encoded.
    """
    infos = types.classify(decl.fn)
    fixed_values = {**decl.fixed, **(link_fixed or {})}
    names = [i.name for i in infos]
    for key in fixed_values:
        if key not in names:
            close = types.closest(key, names)
            hint = f" Did you mean `{close[0]}`?" if close else ""
            raise UsageError(f"`{decl.name}` has no parameter `{key}` to fix.{hint}")
    for key, value in fixed_values.items():
        try:
            encode(absolute(value, loaded.directory))
        except NotEncodable as e:
            raise UsageError(f"the value fixed for `{key}` of `{decl.name}`: {e}") from e
    found = []
    for info in infos:
        uses_definitions = decl.owner is not None and info.role in (ir.Role.VALUE, ir.Role.INTERACTIVE)
        shared = definition(loaded, info.name) if uses_definitions else None
        fixed = Origin.LINKED if info.name in (link_fixed or {}) else Origin.BOUND if info.name in decl.fixed else None
        default = fixed_values[info.name] if fixed else info.default
        if shared is not None and not fixed:
            default = shared.default
        converter = info.converter if shared is None else shared.converter
        settable = info.role in (ir.Role.VALUE, ir.Role.INTERACTIVE) and not fixed
        found.append(
            Slot(
                info.name,
                info.role,
                converter,
                shared,
                default,
                info.keyed,
                info.template,
                fixed,
                settable,
            )
        )
    found.extend(_implicit(decl, {s.name for s in found}))
    if decl.owner is None:
        return found
    return _personal(loaded, found, preset)


def type_ref(slot: Slot) -> str:
    """Name the type of a slot in the IR.

    Args:
        slot: The parameter.

    Returns:
        The `@parameter`'s reference when it has one, otherwise the converter's.
    """
    return slot.shared.ref if slot.shared is not None else slot.converter.ref


def default_encoding(slot: Slot, directory: str) -> Encoded | None:
    """Encode the default of a slot.

    Args:
        slot: The parameter.
        directory: The directory of the Zestfile that defines it, which relative paths start at.

    Returns:
        The encoding; None when the parameter has no default (it is required) or takes none, as a dependency does.
    """
    if slot.role == ir.Role.OUT:
        return None if slot.template is None else encode(slot.template)
    if slot.default is MISSING or slot.role in (ir.Role.NEEDS, ir.Role.SCRATCH, ir.Role.ARGS):
        return None
    if slot.shared is not None:
        try:
            return encode_param(slot.shared.owner, slot.name, encode(absolute(slot.default, directory)))
        except NotEncodable:
            return unencodable(type(slot.default).__name__)
    return encode_value(slot.default, directory)


class Request(NamedTuple):
    """A task to resolve values for."""

    spec: ir.TaskSpec
    """The task's spec."""
    loaded: LoadedZestfile
    """The Zestfile that owns the task."""
    decl: TaskDecl
    """The task's declaration."""
    fixed: Mapping[str, Any] | None = None
    """The values the `needs` link that reaches the task fixes."""


class Value(NamedTuple):
    """The value a task receives for one parameter."""

    name: str
    """The parameter's name."""
    role: ir.Role
    """What the parameter is for."""
    typed: Any
    """What the task gets.

    `MISSING` for a default with no encoding, which the task takes from its own signature, and for a required value
    that wasn't given.
    """
    encoded: Encoded | None
    """What the core sees."""
    raw: str | None
    """The command-line text it was converted from; None when it didn't come from the command line."""
    origin: Origin
    """Where the value came from."""
    keyed: bool
    """Whether the value counts towards the cache key."""


class Resolved(NamedTuple):
    """The values of one requested task."""

    request: Request
    """The task that was resolved."""
    values: tuple[Value, ...]
    """The value of each parameter, in the order of `slots`."""
    args: tuple[Any, ...]
    """The converted arguments after `--`."""
    arg_texts: tuple[str, ...]
    """The arguments after `--` as they were given."""
    slots: tuple[Slot, ...]
    """The task's parameters."""

    def missing(self) -> list[str]:
        """List the names of required parameters that have no value."""
        return [v.name for v in self.values if v.origin == Origin.REQUIRED]

    def assignment(self) -> dict[str, Encoded]:
        """List every settable value the run receives, by name. Output and dependency slots aren't values."""
        return {
            v.name: v.encoded
            for v in self.values
            if v.encoded is not None and v.role in (ir.Role.VALUE, ir.Role.INTERACTIVE)
        }

    def keyed(self) -> list[str]:
        """List the names in the assignment that count towards the output location: all but `Unkeyed` ones."""
        return [
            v.name
            for v in self.values
            if v.encoded is not None and v.keyed and v.role in (ir.Role.VALUE, ir.Role.INTERACTIVE)
        ]


class _Raw(NamedTuple):
    """One `key=value` pair of the command line."""

    prefix: str | None
    """The task the value is for, when the key has a `task.` prefix."""
    name: str
    """The parameter's name, without the prefix."""
    text: str
    """The value as it was written."""
    given: str
    """The key as it was written."""


def _split(values: Sequence[tuple[str, str]]) -> list[_Raw]:
    """Split the `key=value` pairs of the command line into keys and prefixes.

    Args:
        values: The `(key, text)` pairs.

    Returns:
        One entry for each pair. A key such as `task.name` is split into the task and the parameter name.
    """
    raws = []
    for key, text in values:
        prefix, dot, name = key.rpartition(".")
        raws.append(_Raw(prefix if dot else None, name if dot else key, text, key))
    return raws


def _why_not_settable(slot: Slot, task: str) -> str:
    """Say why a command-line value can't set a parameter.

    Args:
        slot: The parameter.
        task: The task's name.

    Returns:
        The message.
    """
    if slot.fixed == Origin.LINKED:
        return f"`{slot.name}` of `{task}` is fixed by the `needs` link that reaches it, so it can't be set from the command line"
    if slot.fixed:
        return f"`{slot.name}` of `{task}` is fixed by `bind`, so it can't be set from the command line"
    if slot.role == ir.Role.NEEDS:
        return f"`{slot.name}` of `{task}` is a dependency, so it can't be set from the command line"
    if slot.role == ir.Role.OUT:
        return f"`{slot.name}` of `{task}` is an output directory, so it can't be set from the command line"
    if slot.role == ir.Role.SCRATCH:
        return f"`{slot.name}` of `{task}` is a scratch directory, so it can't be set from the command line"
    return f"`{slot.name}` of `{task}` collects the arguments after `--`, so it can't be set with `key=value`"


def _check_names(requests: Sequence[Request], table: Mapping[int, list[Slot]], raws: list[_Raw]) -> None:
    """Check that every `key=value` of the command line can reach a parameter.

    Args:
        requests: The requested tasks.
        table: The slots of each request, by request index.
        raws: The command-line values.

    Raises:
        UsageError: No task takes a value, a prefix names no task, or a parameter can't be set from the command line.
    """
    for raw in raws:
        if raw.prefix is None:
            chosen = list(range(len(requests)))
        else:
            chosen = [i for i, r in enumerate(requests) if raw.prefix in r.spec.prefixes]
            if not chosen:
                names = sorted({p for r in requests for p in r.spec.prefixes})
                close = types.closest(raw.prefix, names)
                hint = f" Did you mean `{close[0]}`?" if close else ""
                raise UsageError(
                    f"nothing in this invocation is called `{raw.prefix}`, so `{raw.given}` has no task to go to.{hint}"
                )
        candidates = [(i, s) for i in chosen for s in table[i] if s.name == raw.name]
        if any(s.settable for _, s in candidates):
            continue
        if candidates:
            i, s = candidates[0]
            raise UsageError(_why_not_settable(s, requests[i].spec.name))
        settable = sorted({s.name for i in chosen for s in table[i] if s.settable})
        close = types.closest(raw.name, settable)
        if close:
            raise UsageError(f"nothing in this invocation takes `{raw.given}`. Did you mean `{close[0]}`?")
        known = ", ".join(f"`{n}`" for n in settable) or "none"
        raise UsageError(f"nothing in this invocation takes `{raw.given}`\nthe parameters you can set are: {known}")


def _suggest(text: str, choices: list[str]) -> str:
    """Suggest the spellings closest to some text.

    Args:
        text: The text that isn't valid.
        choices: The valid spellings.

    Returns:
        ` Did you mean ...?` with the closest ones; empty when none is close.
    """
    close = types.closest(text, choices)
    if close:
        return " Did you mean " + " or ".join(f"`{c}`" for c in close) + "?"
    return ""


def _convert_text(slot: Slot, text: str, base: str, task: str, cache: dict) -> Any:  # noqa: ANN401 -- a value from a Zestfile
    """Convert command-line text for a slot.

    It checks the text against the choices, reads it with the type, and calls the `@parameter` function if there
    is one.

    Args:
        slot: The parameter.
        text: The text.
        base: The directory relative paths start at.
        task: The task's name, for messages.
        cache: The choice lists and `@parameter` results of the invocation.

    Returns:
        The typed value, before any `@parameter` function.

    Raises:
        UsageError: The text isn't a choice, or can't be read as the type.
    """
    shared = slot.shared
    where = f"`{slot.name}` of `{task}`"
    if shared is not None and shared.decl.choices is not None:
        key = ("choices", id(shared))
        if key not in cache:
            cache[key] = shared.choices()
        listed = cache[key]
        if text not in listed:
            raise UsageError(
                f"`{text}` isn't a choice for {where}.{_suggest(text, listed)}\nchoices: {callbacks.show_choices(listed)}"
            )
    try:
        typed = slot.converter.convert(text, base)
    except ConvertError as e:
        raise UsageError(
            f"can't use `{text}` for {where}: {e.message}.{_suggest(text, e.choices) if e.choices else ''}"
        ) from e
    return typed


def _finish(slot: Slot, typed: Any, directory: str, cache: dict) -> tuple[Any, Encoded]:  # noqa: ANN401 -- a value from a Zestfile
    """Turn a typed value into the value the task gets and its encoding.

    Args:
        slot: The parameter.
        typed: The value read from the command line or taken from a default.
        directory: The directory of the Zestfile that defines the task, which relative paths start at.
        cache: The choice lists and `@parameter` results of the invocation.

    Returns:
        The value and its encoding.

    Raises:
        UsageError: The argument can't be encoded or a `@parameter` function fails.
    """
    typed = absolute(typed, directory)
    shared = slot.shared
    if shared is None:
        return typed, encode_value(typed, directory)
    try:
        argument = encode(typed)
    except NotEncodable as e:
        raise UsageError(f"the argument of the `@parameter` `{slot.name}`: {e}") from e
    key = ("param", id(shared), argument.data)
    if key not in cache:
        cache[key] = callbacks.call_parameter(shared.decl.fn, typed, shared.directory, slot.name)
    return cache[key], encode_param(shared.owner, slot.name, argument)


def finish(slot: Slot, typed: Any, directory: str, cache: dict) -> tuple[Any, Encoded]:  # noqa: ANN401 -- a value from a Zestfile
    """Find the value a task gets for a typed value, and its encoding.

    Args:
        slot: The parameter.
        typed: The value read from the command line or taken from a default.
        directory: The directory of the Zestfile that defines the task, which relative paths start at.
        cache: The choice lists and `@parameter` results of the invocation.

    Returns:
        The value and its encoding.

    Raises:
        UsageError: The value can't be encoded or a `@parameter` function fails.
    """
    return _finish(slot, typed, directory, cache)


def convert_text(slot: Slot, text: str, cwd: str, task: str, directory: str, cache: dict) -> tuple[Any, Encoded]:
    """Find the value a task gets for the command-line text of one parameter, and its encoding.

    Args:
        slot: The parameter.
        text: The command-line text.
        cwd: The directory `zest` was run from, which relative paths in the text start at.
        task: The task's name, for messages.
        directory: The directory of the Zestfile that defines the task.
        cache: The choice lists and `@parameter` results of the invocation.

    Returns:
        The value and its encoding.

    Raises:
        UsageError: The text can't be used.
    """
    return _finish(slot, _convert_text(slot, text, cwd, task, cache), directory, cache)


def convert_argument(slot: Slot, text: str, cwd: str, task: str, cache: dict) -> Any:  # noqa: ANN401 -- a value from a Zestfile
    """Convert one argument after `--` for a `*args` parameter.

    Args:
        slot: The `*args` parameter.
        text: The argument.
        cwd: The directory `zest` was run from, which relative paths start at.
        task: The task's name, for messages.
        cache: The choice lists and `@parameter` results of the invocation.

    Returns:
        The value.

    Raises:
        UsageError: The argument can't be used.
    """
    return _convert_text(slot, text, cwd, task, cache)


def resolve(
    requests: Sequence[Request],
    values: Sequence[tuple[str, str]],
    passthrough: Sequence[str],
    cwd: str,
    *,
    preset: Preset = NO_PRESET,
    allow_missing: bool = False,
    warn: Callable[[str], None] | None = None,
) -> list[Resolved]:
    """Resolve the values of every requested task.

    `values` are the `key=value` pairs of the command line, `passthrough` is what follows `--`, and `cwd`
    is the directory `zest` was run from, which relative `Path` values are taken against. With
    `allow_missing`, a required parameter without a value is reported as such instead of raising. `warn`
    receives warnings, such as two Zestfiles defining a `@parameter` of one name differently.

    Args:
        requests: The requested tasks.
        values: The `(key, text)` pairs from the command line.
        passthrough: The arguments after `--`.
        cwd: The directory `zest` was run from.
        preset: The chosen preset.
        allow_missing: Report a required parameter without a value instead of raising.
        warn: Receives warnings; None to discard them.

    Returns:
        The resolved values of each request, in the order of `requests`.

    Raises:
        UsageError: An unknown name, an unused prefix, a value for a parameter that can't take one, a value that
            can't be converted, a failing `@parameter` function, a missing required value, or arguments after `--`
            that no task takes.
    """
    table = {i: slots(r.loaded, r.decl, r.fixed, preset) for i, r in enumerate(requests)}
    raws = _split(values)
    _check_names(requests, table, raws)
    if warn is not None:
        _warn_conflicts(requests, warn)
    if passthrough and not any(s.role == ir.Role.ARGS for i in table for s in table[i]):
        raise UsageError(
            "nothing in this invocation takes arguments after `--`\nadd a `*args` parameter to a task that should take them"
        )
    cache: dict = {}
    resolved = []
    for index, request in enumerate(requests):
        directory = request.loaded.directory
        task = request.spec.name
        found: list[Value] = []
        arg_values: list[Any] = []
        arg_texts: list[str] = []
        for slot in table[index]:
            if slot.role in (ir.Role.NEEDS, ir.Role.SCRATCH):
                found.append(Value(slot.name, slot.role, MISSING, None, None, Origin.DEFAULT, slot.keyed))
                continue
            if slot.role == ir.Role.OUT:
                found.append(Value(slot.name, slot.role, MISSING, None, None, Origin.DEFAULT, False))
                continue
            if slot.role == ir.Role.ARGS:
                for text in passthrough:
                    arg_values.append(_convert_text(slot, text, cwd, task, cache))
                    arg_texts.append(text)
                found.append(Value(slot.name, slot.role, MISSING, None, None, Origin.DEFAULT, False))
                continue
            raw = _pick(raws, request.spec.prefixes, slot.name) if slot.settable else None
            if raw is not None:
                typed = _convert_text(slot, raw.text, cwd, task, cache)
                value, encoded = _finish(slot, typed, directory, cache)
                found.append(
                    Value(
                        slot.name,
                        slot.role,
                        value,
                        encoded,
                        raw.text,
                        Origin.COMMAND_LINE,
                        slot.keyed,
                    )
                )
            elif slot.default is MISSING:
                if not allow_missing:
                    raise UsageError(_missing(slot, task))
                found.append(Value(slot.name, slot.role, MISSING, None, None, Origin.REQUIRED, slot.keyed))
            else:
                origin = slot.fixed or slot.supplied
                value, encoded = _finish(slot, slot.default, directory, cache)
                if slot.shared is None and not slot.fixed and encoded.tag.startswith("unencodable:"):
                    value = MISSING  # the task takes this default from its own signature
                found.append(Value(slot.name, slot.role, value, encoded, None, origin, slot.keyed))
        resolved.append(
            Resolved(
                request,
                tuple(found),
                tuple(arg_values),
                tuple(arg_texts),
                tuple(table[index]),
            )
        )
    return resolved


def _pick(raws: list[_Raw], prefixes: Sequence[str], name: str) -> _Raw | None:
    """Pick the command-line value for a parameter.

    A value prefixed with the task's name beats one prefixed with its Zestfile's name, and that beats an
    unprefixed one. A later value beats an earlier one with the same prefix.

    Args:
        raws: The command-line values.
        prefixes: The prefixes that reach the task (`TaskSpec.prefixes`), the task's own first.
        name: The parameter's name.

    Returns:
        The value; None when the command line gives none.
    """
    for prefix in (*prefixes, None):
        chosen = None
        for raw in raws:
            if raw.name == name and raw.prefix == prefix:
                chosen = raw
        if chosen is not None:
            return chosen
    return None


def _missing(slot: Slot, task: str) -> str:
    """Word the error for a required parameter without a value.

    Args:
        slot: The parameter.
        task: The task's name.

    Returns:
        The message, which shows how to pass the value and the choices.
    """
    shown = slot.shared.converter.shown() if slot.shared is not None else slot.converter.shown()
    listed = slot.shared.choices() if slot.shared is not None else slot.converter.choices()
    extra = f"\nchoices: {callbacks.show_choices(listed)}" if listed else ""
    return f"`{task}` needs a value for `{slot.name}`. Pass it as `{slot.name}={shown}`{extra}"


def _warn_conflicts(requests: Sequence[Request], warn: Callable[[str], None]) -> None:
    """Warn about a `@parameter` that two Zestfiles of the invocation define with different types.

    Args:
        requests: The requested tasks.
        warn: Receives each warning.
    """
    warn_conflicts([request.loaded for request in requests], warn)


def warn_conflicts(loaded_files: Iterable[LoadedZestfile], warn: Callable[[str], None]) -> None:
    """Warn about a `@parameter` that two of the Zestfiles define with different types.

    Args:
        loaded_files: The Zestfiles.
        warn: Receives each warning.
    """
    seen: dict[str, dict[str, tuple[str, str]]] = {}
    for loaded in loaded_files:
        for name, decl in loaded.parameters.items():
            defined = definition_of(loaded, decl)
            seen.setdefault(name, {}).setdefault(loaded.path, (defined.describe(), loaded.path))
    for name, where in seen.items():
        if len({described for described, _ in where.values()}) > 1:
            lines = "\n".join(f"  {path}: {described}" for described, path in where.values())
            warn(f"`{name}` is defined with different types in the Zestfiles of this invocation\n{lines}")


class Row(NamedTuple):
    """One parameter as `--help` and the task list show it."""

    name: str
    """The parameter's name."""
    shown: str
    """The type or choices."""
    doc: str
    """The description."""
    status: str
    """Where the value comes from, such as `required` or `default 8`."""


def _first_line(doc: str | None) -> str:
    """Find the first non-blank line of a docstring.

    Args:
        doc: The docstring, or None.

    Returns:
        The line, stripped; empty when there is none.
    """
    for line in (doc or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _shown(slot: Slot, listed: list[str] | None = None, known: bool = False) -> str:
    """Spell the type of a slot for `--help`.

    Args:
        slot: The parameter.
        listed: The slot's choices, when the caller has them already (`known`).
        known: Whether `listed` is given.

    Returns:
        The choices as `a|b|c` when there are any, otherwise the type as `<int>`.
    """
    source = slot.shared if slot.shared is not None else None
    if not known:
        listed = source.choices() if source is not None else slot.converter.choices()
    if listed:
        return callbacks.show_choices(listed)
    return (source.converter if source is not None else slot.converter).shown()


def _status(value: Value) -> str:
    """Word where a parameter's value came from.

    Args:
        value: The value.

    Returns:
        `required`, `default <text>`, `fixed by bind: <text>`, `fixed by the task that needs it: <text>`, or `from
        <origin>: <text>`.
    """
    text = value.encoded.text if value.encoded is not None else ""
    if value.origin == Origin.REQUIRED:
        return "required"
    if value.origin == Origin.DEFAULT:
        return f"default {text}"
    if value.origin == Origin.BOUND:
        return f"fixed by bind: {text}"
    if value.origin == Origin.LINKED:
        return f"fixed by the task that needs it: {text}"
    return f"from {value.origin}: {text}"


def help_rows(resolved: Resolved) -> list[Row]:
    """Describe each parameter of a task that a command-line value can reach.

    Args:
        resolved: The task with its values.

    Returns:
        One row for each such parameter, in definition order.
    """
    rows = []
    for slot, value in zip(resolved.slots, resolved.values, strict=True):
        if slot.role not in (ir.Role.VALUE, ir.Role.INTERACTIVE):
            continue
        doc = _first_line(slot.shared.decl.fn.__doc__ or slot.shared.decl.__doc__) if slot.shared else ""
        rows.append(Row(slot.name, _shown(slot), doc, _status(value)))
    return rows


def shared_rows(loaded: LoadedZestfile) -> list[Row]:
    """Describe each `@parameter` a Zestfile defines.

    Args:
        loaded: The Zestfile.

    Returns:
        One row for each `@parameter`, with its default.
    """
    rows = []
    for name, decl in loaded.parameters.items():
        defined = definition_of(loaded, decl)
        choices = defined.choices()
        shown = callbacks.show_choices(choices) if choices else defined.converter.shown()
        if defined.default is MISSING:
            status = "required"
        else:
            status = f"default {encode_value(defined.default, loaded.directory).text}"
        rows.append(Row(name, shown, _first_line(defined.decl.fn.__doc__), status))
    return rows


def args_names(resolved: Resolved) -> list[str]:
    """Find the `*args` parameters of a task.

    Args:
        resolved: The task with its values.

    Returns:
        Their names.
    """
    return [s.name for s in resolved.slots if s.role == ir.Role.ARGS]


def reconvert(
    loaded: LoadedZestfile,
    decl: TaskDecl,
    name: str,
    text: str | None,
    base: str,
    link_fixed: Mapping[str, Any] | None = None,
) -> Any:  # noqa: ANN401 -- a value from a Zestfile
    """Convert one value again, in a worker, for a value that couldn't be pickled.

    `text` is the command-line text, or None to use the parameter's default. `link_fixed` holds the
    values the `needs` link fixed, so the slots are the ones the invoker used.

    Args:
        loaded: The Zestfile that owns the task.
        decl: The task.
        name: The parameter's name.
        text: The command-line text; None to use the parameter's default.
        base: The directory relative paths in the text start at.
        link_fixed: The values the `needs` link fixed.

    Returns:
        The value the task gets.

    Raises:
        UsageError: The text can't be used, or a `@parameter` function fails.
    """
    slot = next(s for s in slots(loaded, decl, link_fixed) if s.name == name)
    typed = slot.default if text is None else _convert_text(slot, text, base, decl.name, {})
    value, _ = _finish(slot, typed, loaded.directory, {})
    return value


class Completable(NamedTuple):
    """A parameter a command-line value can reach, as completion sees it."""

    name: str
    """The parameter's name."""
    choices: list[str] | None
    """The valid spellings; None when the type has no fixed set."""
    is_path: bool
    """Whether the value is a path, so that completion can offer file names."""
    shown: str
    """The type or choices as `--help` shows them."""


def completable(
    loaded: LoadedZestfile,
    decl: TaskDecl,
    link_fixed: Mapping[str, Any] | None = None,
) -> list[Completable]:
    """Find the parameters of a task that `key=value` can set, with their choices.

    Parameters fixed by `bind` or by the `needs` link that reaches the task are left out.

    Args:
        loaded: The Zestfile that owns the task.
        decl: The task.
        link_fixed: The values that the `needs` link which reaches the task fixes.

    Returns:
        One entry for each parameter that can be set.
    """
    found = []
    for slot in slots(loaded, decl, link_fixed):
        if not slot.settable:
            continue
        source = slot.shared
        listed = source.choices() if source is not None else slot.converter.choices()
        is_path = _is_path(slot.converter)
        found.append(Completable(slot.name, listed, is_path, _shown(slot, listed, True)))
    return found


def _is_path(converter: Converter) -> bool:
    """Say whether a converter reads a path, directly or inside a list or union.

    Args:
        converter: The converter.

    Returns:
        True for a path, a list of paths and a union with a path member.
    """
    if isinstance(converter, types.PathType):
        return True
    if isinstance(converter, types.ListType):
        return _is_path(converter.item)
    if isinstance(converter, types.UnionType):
        return any(_is_path(m) for m in converter.members)
    return False


def reads_back(resolved: Resolved, value: Value, cwd: str) -> bool:
    """Say whether the display text of a value read from the command line gives the same value again.

    A `@parameter` isn't called: its argument is compared.

    Args:
        resolved: The task with its values.
        value: The value to check.
        cwd: The directory relative paths in the text start at.

    Returns:
        True when reading the text gives the same encoding. False when the value has no encoding.
    """
    slot = next(s for s in resolved.slots if s.name == value.name)
    if value.encoded is None:
        return False
    return reads_back_text(
        slot,
        value.encoded,
        resolved.request.loaded.directory,
        resolved.request.spec.name,
        cwd,
    )


def reads_back_text(slot: Slot, encoded: Encoded, directory: str, task: str, cwd: str) -> bool:
    """Say whether the display text of an encoding, read from the command line for a slot, gives the same value.

    Args:
        slot: The parameter.
        encoded: The encoding whose text is read.
        directory: The directory of the Zestfile that defines the task.
        task: The task's name, for messages.
        cwd: The directory relative paths in the text start at.

    Returns:
        True when the encoding of the value read back equals `encoded`; False when the text can't be read.
    """
    try:
        typed = _convert_text(slot, encoded.text, cwd, task, {})
        argument = encode(absolute(typed, directory))
        again = argument if slot.shared is None else encode_param(slot.shared.owner, slot.name, argument)
    except UsageError, NotEncodable:
        return False
    return again.data == encoded.data

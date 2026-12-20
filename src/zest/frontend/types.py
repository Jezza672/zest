"""Reading a function's parameters and turning command-line text into typed values (wiki Architecture §3).

Nothing here imports `inspect`, `dataclasses` or `annotationlib` unless a name in an annotation isn't
defined yet, because those imports are too slow for the fast path (wiki Architecture §8, Fast paths).
Parameters come from the code object, `__defaults__` and `__kwdefaults__`, and types from `__annotations__`.
"""

import annotationlib
import difflib
import enum
import os
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from zest.core import ir
from zest.frontend import declarations

_VARARGS = 0x04
_VARKEYWORDS = 0x08


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()

SUGGESTIONS = 3


class ConvertError(ValueError):
    """A command-line text can't be read as the parameter's type. `choices` lists the valid spellings, when
    the type has a fixed set of them, so the caller can suggest the closest."""

    def __init__(self, message: str, choices: list[str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.choices = choices


def closest(text: str, choices: list[str]) -> list[str]:
    """The choices closest in spelling to `text`, best first."""
    return difflib.get_close_matches(text, choices, n=SUGGESTIONS)


class Converter:
    """Reads command-line text as one type.

    `ref` names the type in the IR, and `shown()` is how `--help` writes it. `choices()` lists the valid
    spellings of a type with a fixed set of values, and is None for any other.
    """

    __slots__ = ("ref",)

    def __init__(self, ref: str) -> None:
        self.ref = ref

    def convert(self, text: str, base: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
        """The typed value of `text`. Relative paths are taken against `base`. Raises `ConvertError`."""
        raise NotImplementedError

    def choices(self) -> list[str] | None:
        return None

    def shown(self) -> str:
        return f"<{self.ref}>"

    def is_str(self) -> bool:
        return False


class StrType(Converter):
    __slots__ = ()

    def __init__(self) -> None:
        super().__init__("str")

    def convert(self, text: str, base: str) -> str:
        return text

    def is_str(self) -> bool:
        return True


class IntType(Converter):
    __slots__ = ()

    def __init__(self) -> None:
        super().__init__("int")

    def convert(self, text: str, base: str) -> int:
        stripped = text.strip()
        digits = stripped[1:] if stripped[:1] in "+-" else stripped
        if not (digits.isascii() and digits.isdigit()):
            raise ConvertError(f"`{text}` isn't a whole number")
        return int(stripped)


class FloatType(Converter):
    __slots__ = ()

    def __init__(self) -> None:
        super().__init__("float")

    def convert(self, text: str, base: str) -> float:
        try:
            if "_" in text:
                raise ValueError
            return float(text)
        except ValueError:
            raise ConvertError(f"`{text}` isn't a number") from None


_TRUE = ("true", "yes", "on", "1")
_FALSE = ("false", "no", "off", "0")


class AutoType(Converter):
    """Reads a number as a number and anything else as text. It is the type of a parameter that only a
    function given to `each` declares, without an annotation or a default."""

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__("auto")

    def convert(self, text: str, base: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
        for member in (IntType(), FloatType()):
            try:
                return member.convert(text, base)
            except ConvertError:
                continue
        return text

    def shown(self) -> str:
        return "<value>"


class BoolType(Converter):
    __slots__ = ()

    def __init__(self) -> None:
        super().__init__("bool")

    def convert(self, text: str, base: str) -> bool:
        spelling = text.strip().lower()
        if spelling in _TRUE:
            return True
        if spelling in _FALSE:
            return False
        raise ConvertError(f"`{text}` isn't a yes or no. Use true/false, yes/no, on/off or 1/0")


class PathType(Converter):
    __slots__ = ()

    def __init__(self) -> None:
        super().__init__("path")

    def convert(self, text: str, base: str) -> Path:
        if not text:
            raise ConvertError("an empty text isn't a path")
        return Path(os.path.normpath(os.path.join(base, text)))


class LiteralType(Converter):
    """One of the listed values. The command line gives a value's `str` spelling."""

    __slots__ = ("values",)

    def __init__(self, values: tuple) -> None:
        super().__init__("Literal[" + ", ".join(repr(v) for v in values) + "]")
        self.values = values

    def choices(self) -> list[str]:
        return [str(v) for v in self.values]

    def convert(self, text: str, base: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
        for value in self.values:
            if str(value) == text:
                return value
        raise ConvertError(f"`{text}` isn't one of {_listed(self.choices())}", self.choices())

    def shown(self) -> str:
        return "|".join(self.choices())


class EnumType(Converter):
    """An `Enum` member, by name. Member values aren't accepted."""

    __slots__ = ("cls",)

    def __init__(self, cls: type[enum.Enum]) -> None:
        super().__init__(f"enum:{cls.__module__}.{cls.__qualname__}")
        self.cls = cls

    def choices(self) -> list[str]:
        return list(self.cls.__members__)

    def convert(self, text: str, base: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
        member = self.cls.__members__.get(text)
        if member is None:
            raise ConvertError(
                f"`{text}` isn't a member of {self.cls.__name__}: {_listed(self.choices())}",
                self.choices(),
            )
        return member

    def shown(self) -> str:
        return "|".join(self.choices())


class ListType(Converter):
    """Comma-separated values of one type. An empty text is the empty list."""

    __slots__ = ("item",)

    def __init__(self, item: Converter) -> None:
        super().__init__(f"list[{item.ref}]")
        self.item = item

    def convert(self, text: str, base: str) -> list:
        if text == "":
            return []
        return [self.item.convert(part, base) for part in text.split(",")]

    def shown(self) -> str:
        return f"<list[{self.item.ref}]>"


class UnionType(Converter):
    """Each member in order, with `none` meaning `None` when `None` is a member."""

    __slots__ = ("members", "nullable")

    def __init__(self, members: list[Converter], nullable: bool) -> None:
        names = [m.ref for m in members] + (["None"] if nullable else [])
        super().__init__(" | ".join(names))
        self.members = members
        self.nullable = nullable

    def choices(self) -> list[str] | None:
        found: list[str] = []
        for member in self.members:
            listed = member.choices()
            if listed is None:
                return None
            found.extend(listed)
        return found

    def convert(self, text: str, base: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
        if self.nullable and text.lower() == "none":
            return None
        problems = []
        for member in self.members:
            try:
                return member.convert(text, base)
            except ConvertError as e:
                problems.append(e)
        if len(problems) == 1:
            raise problems[0]
        raise ConvertError(f"`{text}` doesn't fit any of {self.ref}", self.choices())

    def shown(self) -> str:
        return "<" + "|".join([m.ref for m in self.members] + (["none"] if self.nullable else [])) + ">"


class UnsupportedType(Converter):
    """A type the command line can't express. A `@parameter` of the same name converts it."""

    __slots__ = ("hint",)

    def __init__(self, hint: object) -> None:
        super().__init__(f"type:{hint_name(hint)}")
        self.hint = hint

    def convert(self, text: str, base: str) -> Any:  # noqa: ANN401 -- a value from a Zestfile
        raise ConvertError(
            f"the type `{hint_name(self.hint)}` can't be read from the command line. "
            "Define a `@parameter` with this name to convert it"
        )

    def shown(self) -> str:
        return f"<{hint_name(self.hint)}>"


def _listed(choices: list[str]) -> str:
    return ", ".join(f"`{c}`" for c in choices)


def hint_name(hint: object) -> str:
    if isinstance(hint, type):
        return hint.__qualname__
    return str(hint)


_SIMPLE: dict[type, Callable[[], Converter]] = {
    str: StrType,
    int: IntType,
    float: FloatType,
    bool: BoolType,
    Path: PathType,
}


def evaluate(hint: Any, namespace: dict | None) -> Any:  # noqa: ANN401 -- a type hint from a Zestfile
    """A string hint evaluated in `namespace`. Any other hint, and a string that can't be evaluated, is
    returned as it is."""
    if not isinstance(hint, str):
        return hint
    try:
        return eval(hint, namespace if namespace is not None else {})
    except Exception:  # noqa: BLE001 -- any failure means the name isn't usable as a type
        return hint


def converter_for(hint: Any, namespace: dict | None = None) -> Converter:  # noqa: ANN401 -- a type hint from a Zestfile
    """The converter for a type hint. A string hint is evaluated in `namespace`.

    Supported: `str`, `int`, `float`, `bool`, `Path`, `Literal[...]`, an `Enum`, `list[X]`, `X | None`,
    `Optional[X]` and `X | Y`. Anything else gives a converter that reports the type as needing a
    `@parameter`.
    """
    if isinstance(hint, str):
        hint = evaluate(hint, namespace)
        if isinstance(hint, str):
            return UnsupportedType(hint)
    if isinstance(hint, declarations.Marked):
        return converter_for(hint.inner, namespace)
    if hint is Any or hint is object:
        return StrType()
    if hint is type(None):
        return UnionType([], True)
    simple = _SIMPLE.get(hint) if isinstance(hint, type) else None
    if simple is not None:
        return simple()
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        return EnumType(hint)
    origin = getattr(hint, "__origin__", None)
    arguments = getattr(hint, "__args__", ())
    if isinstance(hint, types.UnionType) or (origin is not None and _is_typing(origin, "Union")):
        members = [a for a in arguments if a is not type(None)]
        converters = [converter_for(a, namespace) for a in members]
        return UnionType(converters, len(members) != len(arguments))
    if origin is list and len(arguments) == 1:
        return ListType(converter_for(arguments[0], namespace))
    if origin is not None and _is_typing(origin, "Literal"):
        return LiteralType(tuple(arguments))
    return UnsupportedType(hint)


def _is_typing(origin: object, name: str) -> bool:
    typing = sys.modules.get("typing")
    return typing is not None and origin is getattr(typing, name, None)


class ParameterKind(enum.StrEnum):
    """How a parameter of a function is passed."""

    POSITIONAL = "positional"
    KEYWORD = "keyword"
    VARARGS = "varargs"


class Parameter(NamedTuple):
    """One parameter of a task or `@parameter` function, as read from its code object."""

    name: str
    kind: ParameterKind
    hint: Any
    """The annotation, MISSING when there is none."""
    default: Any
    """MISSING when there is none."""


def read_parameters(fn: types.FunctionType) -> list[Parameter]:
    """The parameters of `fn` in definition order, without `inspect`. `**kwargs` is left out."""
    code = fn.__code__
    annotations = annotations_of(fn)
    names = code.co_varnames
    positional = code.co_argcount
    keyword_only = code.co_kwonlyargcount
    defaults = fn.__defaults__ or ()
    first_default = positional - len(defaults)
    found = []
    for index in range(positional):
        default = defaults[index - first_default] if index >= first_default else MISSING
        found.append(
            Parameter(
                names[index],
                ParameterKind.POSITIONAL,
                annotations.get(names[index], MISSING),
                default,
            )
        )
    kwdefaults = fn.__kwdefaults__ or {}
    for name in names[positional : positional + keyword_only]:
        found.append(
            Parameter(
                name,
                ParameterKind.KEYWORD,
                annotations.get(name, MISSING),
                kwdefaults.get(name, MISSING),
            )
        )
    if code.co_flags & _VARARGS:
        name = names[positional + keyword_only]
        found.append(Parameter(name, ParameterKind.VARARGS, annotations.get(name, MISSING), MISSING))
    return found


def annotations_of(fn: types.FunctionType) -> dict:
    try:
        return dict(fn.__annotations__)
    except NameError:
        return dict(annotationlib.get_annotations(fn, format=annotationlib.Format.FORWARDREF))


class Info(NamedTuple):
    """What lowering and conversion need to know about one parameter."""

    name: str
    role: ir.Role
    converter: Converter
    default: Any
    """MISSING when there is none."""
    keyed: bool
    kind: ParameterKind
    template: str | None = None
    """The text of an `Out` template."""


def classify(fn: types.FunctionType) -> list[Info]:
    """Each parameter of the task function `fn` with its role, converter and default.

    A parameter whose default is `needs(...)` is a dependency; one annotated `Out` or `Scratch` is an
    output; `Interactive` reads as a `bool`; `*args` collects the arguments after `--`. Without an
    annotation the type is taken from the default, and is `str` when there is none. A default of
    `each(...)` makes the parameter sweep: it has no default value of its own.
    """
    namespace = fn.__globals__
    infos = []
    for p in read_parameters(fn):
        hint = evaluate(p.hint, namespace)
        default = MISSING if isinstance(p.default, declarations.EachDecl) else p.default
        keyed = True
        role = ir.Role.VALUE
        template = None
        while isinstance(hint, declarations.Marked):
            if hint.marker is declarations.Unkeyed:
                keyed = False
            hint = hint.inner
        if hint is declarations.Unkeyed:
            keyed = False
            hint = MISSING
        if p.kind == ParameterKind.VARARGS:
            role = ir.Role.ARGS
        elif isinstance(p.default, declarations.Needs):
            role = ir.Role.NEEDS
        elif hint is declarations.Out:
            role = ir.Role.OUT
            template = p.default if isinstance(p.default, str) else None
        elif hint is declarations.Scratch:
            role = ir.Role.SCRATCH
        elif hint is declarations.Interactive:
            role = ir.Role.INTERACTIVE
            hint = bool
        converter = inferred(default) if hint is MISSING or isinstance(hint, declarations._Marker) else None
        if converter is None:
            converter = converter_for(hint, namespace)
        infos.append(Info(p.name, role, converter, default, keyed, p.kind, template))
    return infos


def inferred(default: Any) -> Converter:  # noqa: ANN401 -- a value from a Zestfile
    for kind in (bool, int, float, str, Path):
        if isinstance(default, kind):
            return _SIMPLE[kind]()
    if default is None:
        return UnionType([StrType()], True)
    return StrType()


def call_task(fn: types.FunctionType, values: dict[str, Any], args: tuple = ()) -> Any:  # noqa: ANN401 -- a value from a Zestfile
    """Call `fn` with `values` by parameter name and `args` for its `*args`.

    A parameter with no entry in `values` takes its default. When the function has `*args`, every
    positional parameter before it is passed by position, because `*args` can't be reached otherwise.
    """
    code = fn.__code__
    if not code.co_flags & _VARARGS:
        return fn(**values)
    names = code.co_varnames[: code.co_argcount]
    defaults = fn.__defaults__ or ()
    first_default = len(names) - len(defaults)
    positional = []
    for index, name in enumerate(names):
        if name in values:
            positional.append(values[name])
        elif index >= first_default:
            positional.append(defaults[index - first_default])
        else:
            raise TypeError(f"{fn.__name__}() is missing a value for `{name}`")
    keywords = {k: v for k, v in values.items() if k not in names}
    return fn(*positional, *args, **keywords)

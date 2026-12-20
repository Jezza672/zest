"""Lowering declarations to task specs (wiki Architecture §2)."""

import os
import sys

from zest.core import ir
from zest.core.encoding import Encoded, NotEncodable
from zest.core.errors import UsageError
from zest.frontend import declarations as decl
from zest.frontend import globbing, types, values
from zest.frontend.callbacks import Callbacks
from zest.frontend.loader import LoadedZestfile


def clean_doc(doc: str | None) -> str:
    """A docstring with the common indentation removed."""
    if not doc:
        return ""
    lines = doc.expandtabs().split("\n")
    indent = min(
        (len(line) - len(line.lstrip()) for line in lines[1:] if line.strip()),
        default=0,
    )
    cleaned = [lines[0].strip(), *(line[indent:].rstrip() for line in lines[1:])]
    return "\n".join(cleaned).strip()


class LoweredSpecs:
    """The specs of a Zestfile: `public` has the ones for its public tasks, by name.

    `linked` has the ones for the other tasks and sources that those reach through `needs` and `each`, by key:
    ones the Zestfile creates without a public name, and ones imported from other modules. They can't be listed
    or run by name.
    """

    __slots__ = ("linked", "public")

    def __init__(self, public: dict[str, ir.TaskSpec], linked: dict[ir.TaskId, ir.TaskSpec]) -> None:
        """Gathers the specs of a Zestfile.

        Args:
            public: The specs of its public tasks, by name.
            linked: The specs of the other tasks and sources its links reach, by key.
        """
        self.public = public
        self.linked = linked


class _Extra:
    """A task or source a link reaches that isn't a public task of the Zestfile.

    It holds what a worker needs to find the task, and how it is shown.
    """

    __slots__ = ("decl", "full_path", "locator", "name")

    def __init__(self, target: decl.TaskDecl, locator: str, full_path: str, name: str) -> None:
        self.decl = target
        self.locator = locator
        self.full_path = full_path
        self.name = name


class _Targets:
    """The tasks a Zestfile's links name.

    A task bound to a public name is that task. Any other gets a spec of its own, made after the ones whose
    links reach it, and an identity (wiki Architecture §2):

    - owned by the Zestfile and bound to a name in it: `<Zestfile>:<name>`;
    - owned by no Zestfile and bound to a name in its module: `<module file>:<name>`, the same for every
      Zestfile, so a plugin's source is one source in an invocation;
    - anything else: the identity of the first task or source whose link reaches it, in the order the
      Zestfile declares them, followed by the link: `lint.cfg`, `build.needs[0]`, `flow.impl.fpga`,
      `regress.runs.seed`. A worker follows the same links (`loader.find`).
    """

    def __init__(self, loaded: LoadedZestfile) -> None:
        self.loaded = loaded
        self.decls: dict[ir.TaskId, decl.TaskDecl] = {_key(loaded, n): t for n, t in loaded.tasks.items()}
        self.by_decl: dict[int, ir.TaskId] = {id(t): _key(loaded, n) for n, t in reversed(loaded.tasks.items())}
        self.extra: dict[ir.TaskId, _Extra] = {}
        self.todo: list[ir.TaskId] = []

    def key(self, target: object, what: str, here: tuple[str, str], link: str) -> ir.TaskId:
        """The key of the task a link names.

        `here` is the locator name and full path of the task whose link it is, and `link` the link's own
        name within it.

        Raises:
            UsageError: `target` isn't a task or source, or belongs to another Zestfile.
        """
        loaded = self.loaded
        if not isinstance(target, decl.TaskDecl):
            raise UsageError(
                f"`{what}` takes a task or a source, not {type(target).__name__}\n"
                "declare it as a function in a Zestfile, or with `@source`"
            )
        if target.owner not in (None, loaded.module_name):
            raise UsageError(
                f"`{what}` names `{target.name}`, which belongs to another Zestfile\nbring it in with `include(...)`"
            )
        known = self.by_decl.get(id(target))
        if known is not None:
            return known
        if target.owner is not None and (name := _bound_name(loaded.bound, target)) is not None:
            extra = _Extra(target, name, f"{loaded.path}:{name}", name)
        elif target.owner is None and (found := _imported_name(target)) is not None:
            module, name, file = found
            extra = _Extra(target, f"{module}:{name}", f"{file}:{name}", name)
        else:
            extra = _Extra(target, f"{here[0]}.{link}", f"{here[1]}.{link}", _display(target, here[0], link))
        key = ir.task_id(extra.full_path)
        self.by_decl[id(target)] = key
        if key not in self.decls:
            self.decls[key] = target
            self.extra[key] = extra
            self.todo.append(key)
        return key


def _bound_name(bound: dict[str, decl.TaskDecl], target: decl.TaskDecl) -> str | None:
    """A name that a Zestfile binds to `target` at its top level, a public one when there is one."""
    names = sorted((n for n, v in bound.items() if v is target), key=lambda n: n.startswith("_"))
    return names[0] if names else None


def _imported_name(target: decl.TaskDecl) -> tuple[str, str, str] | None:
    """Finds the module, the name and the file of a top-level binding of a task or source that no Zestfile owns.

    Returns None when its module binds it to no name.
    """
    module = sys.modules.get(target.module or "")
    if module is None:
        return None
    name = _bound_name({n: v for n, v in list(vars(module).items()) if isinstance(v, decl.TaskDecl)}, target)
    if name is None:
        return None
    return target.module or "", name, getattr(module, "__file__", None) or target.module or ""


def _display(target: decl.TaskDecl, parent: str, link: str) -> str:
    """How a task or source that no name reaches is shown: a static source by its call, else its link path."""
    if target.static is not None:
        shown = [repr(os.fspath(p)) for p in target.static[0]]
        if len(shown) > _SHOWN_PATTERNS:
            shown = [*shown[:_SHOWN_PATTERNS], "\u2026"]
        return f"source({', '.join(shown)})"
    return f"{parent.rpartition(':')[2]}.{link}"


_SHOWN_PATTERNS = 2

# What a source can't declare: it has no output directory, no cache entry, no test or interactive run and no
# executor of its own. `Scratch`, `@uses` and `needs` are fine.
_SOURCE_FLAGS = (ir.Flag.CACHED, ir.Flag.INTERACTIVE, ir.Flag.TEST)


def lower(loaded: LoadedZestfile, callbacks: Callbacks | None = None, root: str | None = None) -> LoweredSpecs:
    """The specs of the Zestfile: one for each of its public tasks, by name, and the linked ones.

    An alias made with `bind` is a spec of its own name whose runs are runs of the original task: it has
    the original's id and full path, and the bound parameters are fixed. Parameters, links and the defaults
    that are values are lowered too. `callbacks` receives the Python side: the tasks, the types that read
    command-line values and the functions that `each` calls.

    A task or source that a link reaches without being a public task of the Zestfile has a spec in `linked`,
    with the identity and locator that `_Targets` describes. One that no Zestfile owns runs in `root`, the
    project root (the Zestfile's own directory when `root` is None).

    Raises:
        UsageError: a `needs` or `each` names something that isn't a task or source, a value can't be
            encoded, a static source has a pattern of the wrong shape, or a source declares something a
            source can't have.
    """
    cb = callbacks if callbacks is not None else Callbacks()
    public: dict[str, ir.TaskSpec] = {}
    linked: dict[ir.TaskId, ir.TaskSpec] = {}
    targets = _Targets(loaded)
    for name, task in loaded.tasks.items():
        base_name = next((n for n, d in loaded.tasks.items() if d is task.base), name)
        full_path = f"{loaded.path}:{base_name}"
        public[name] = _spec(loaded, task, name, full_path, name, _key(loaded, name), cb, targets)
    while targets.todo:
        key = targets.todo.pop(0)
        extra = targets.extra[key]
        directory = (root or loaded.directory) if extra.decl.owner is None else ""
        linked[key] = _spec(
            loaded, extra.decl, extra.name, extra.full_path, extra.locator, key, cb, targets, directory, False
        )
    return LoweredSpecs(public, linked)


def _spec(
    loaded: LoadedZestfile,
    task: decl.TaskDecl,
    name: str,
    full_path: str,
    locator: str,
    key: ir.TaskId,
    cb: Callbacks,
    targets: _Targets,
    directory: str = "",
    named: bool = True,
) -> ir.TaskSpec:
    cb.tasks.setdefault(key, (loaded, task))
    params, links = _signature(loaded, task, key, cb, targets, (locator, full_path))
    spec = ir.TaskSpec(
        id=ir.task_id(full_path),
        full_path=full_path,
        locator=ir.Locator(loaded.path, loaded.module_name, locator, directory),
        kind=task.kind,
        flags=_flags(task, params),
        name=name,
        doc=clean_doc(task.fn.__doc__),
        params=params,
        links=links,
        outputs=ir.Outputs(
            template=_template(params),
            creates=task.creates,
            modifies=task.modifies,
            local=tuple(str(p) for p in task.local),
            fingerprint=getattr(task.fingerprint, "__name__", None) if task.fingerprint is not None else None,
        ),
        version=None if task.version is None else str(task.version),
        key=key,
        named=named and not name.startswith("_"),
    )
    if task.kind == ir.Kind.SOURCE:
        _check_source(spec, task)
    return spec


def _flags(task: decl.TaskDecl, params: tuple[ir.ParamSlot, ...]) -> ir.Flag:
    """Returns the task's flags, with `CACHED` added for a task that produces files.

    A task produces files when it takes `out` or uses `@creates` or `@modifies`, unless it is `@always`.
    """
    flags = task.flags
    produces = any(p.role == ir.Role.OUT for p in params) or task.creates or task.modifies
    if task.kind == ir.Kind.TASK and not flags & ir.Flag.ALWAYS and produces:
        flags |= ir.Flag.CACHED
    return flags


def _template(params: tuple[ir.ParamSlot, ...]) -> str | None:
    """The text of the first `Out` template among the parameters, or None when there is none."""
    for p in params:
        if p.role == ir.Role.OUT and p.default is not None:
            return p.default.text
    return None


def _check_source(spec: ir.TaskSpec, task: decl.TaskDecl) -> None:
    """Refuse what a source can't declare.

    Raises:
        UsageError: a source with an output directory, a cache, a test or interactive run, or an executor of
            its own; or a static source whose pattern or `exclude` pattern has the wrong shape.
    """
    refused = []
    if any(p.role == ir.Role.OUT for p in spec.params):
        refused.append("an `Out` parameter")
    if any(p.role == ir.Role.INTERACTIVE for p in spec.params):
        refused.append("an `Interactive` parameter")
    if spec.flags & ir.Flag.CACHED:
        refused.append("`@cached`")
    if spec.flags & ir.Flag.INTERACTIVE:
        refused.append("`@interactive`")
    if spec.flags & ir.Flag.TEST:
        refused.append("`@test`")
    if spec.outputs.creates:
        refused.append("`@creates`")
    if spec.outputs.modifies:
        refused.append("`@modifies`")
    if spec.runs_on:
        refused.append("`@runs_on`")
    if refused:
        raise UsageError(
            f"`{spec.name}` is a source, which can't have {', '.join(refused)}\n"
            "a source is evaluated on every invocation and makes no files; "
            "use a task for work that writes output or is cached"
        )
    for pattern in (*task.static[0], *task.static[2]) if task.static is not None else ():
        problem = globbing.shape_error(pattern)
        if problem is not None:
            raise UsageError(f"`{spec.name}`: {problem}")


def _key(loaded: LoadedZestfile, name: str) -> ir.TaskId:
    """The key of the task a Zestfile binds to `name` (see `TaskSpec.key`)."""
    return ir.task_id(f"{loaded.path}:{name}")


def _ir_param(slot: values.Slot, directory: str, cb: Callbacks) -> ir.ParamSlot:
    """The spec of a parameter, remembering how to turn its default into a value."""
    default = values.default_encoding(slot, directory)
    if default is not None and slot.role in (ir.Role.VALUE, ir.Role.INTERACTIVE):
        cb.values.default_of(default, slot, directory)
    return ir.ParamSlot(
        name=slot.name,
        role=slot.role,
        type_ref=values.type_ref(slot),
        default=default,
        keyed=slot.keyed,
        settable=slot.settable,
        shared=slot.shared is not None,
        fixed=bool(slot.fixed),
    )


def _signature(
    loaded: LoadedZestfile,
    task: decl.TaskDecl,
    key: ir.TaskId,
    cb: Callbacks,
    targets: _Targets,
    here: tuple[str, str],
) -> tuple[tuple[ir.ParamSlot, ...], tuple[ir.Link, ...]]:
    directory = loaded.directory
    slots = values.slots(loaded, task)
    found: dict[str, ir.ParamSlot] = {}
    by_name: dict[str, values.Slot] = {}
    links: list[ir.Link] = []

    def encode(value: object, what: str, name: str) -> Encoded:
        try:
            return cb.values.encode(values.absolute(value, directory))
        except NotEncodable as err:
            raise UsageError(f"`{name}=` in {what} isn't a value Zest can use: {err}") from None

    def fixed_value(reached: list[decl.TaskDecl], name: str, value: object, what: str) -> Encoded:
        """Returns the encoding of a value given to a parameter of the tasks a link reaches.

        The first of the tasks that has the parameter reads it, so a `@parameter` value carries the parameter's tag.
        """
        for target in reached:
            if name in {i.name for i in types.classify(target.fn)}:
                slot = next(s for s in values.slots(loaded, target, {name: value}) if s.name == name)
                enc = values.default_encoding(slot, directory)
                assert enc is not None, "a fixed value has an encoding"
                cb.values.default_of(enc, slot, directory)
                return enc
        return encode(value, what, name)  # `check` reports the parameter the targets lack

    def lower_each(param: str, e: decl.EachDecl, what: str, reached: list[decl.TaskDecl], link: str) -> ir.Each:
        arg = e.arg
        if isinstance(arg, decl.TaskDecl):
            return ir.Each(param, ir.EachKind.TASK, target=targets.key(arg, what, here, link))
        if hasattr(arg, "__code__"):
            cid = f"{key}#{len(cb.functions)}"
            cb.functions[cid] = (arg, directory)
            names = tuple(i.name for i in types.classify(arg) if i.role != ir.Role.ARGS)
            return ir.Each(param, ir.EachKind.CALLBACK, callback=cid, args=names)
        try:
            encoded = tuple(fixed_value(reached, param, v, what) for v in e.values())
        except (UsageError, TypeError) as err:
            raise UsageError(f"`each` in {what} can't use its values: {err}") from None
        return ir.Each(param, ir.EachKind.LIST, values=encoded)

    def lower_link(param: str | None, n: decl.Needs, link: str) -> ir.Link:
        what = f"needs(...) of `{task.name}`"
        fixed = []
        sweeps = []
        choice = n.target if isinstance(n.target, decl.ChooseDecl) else None
        branches = ()
        if choice is not None:
            branches = tuple(
                (label, targets.key(t, what, here, f"{link}.{label}")) for label, t in choice.branches.items()
            )
            if not branches:
                raise UsageError(f"`choose({choice.param!r})` in {what} has no branches")
        else:
            target_key = targets.key(n.target, what, here, link)
        reached = [targets.decls[k] for k in [t for _, t in branches] or [target_key]]
        for name, value in n.fixed.items():
            if isinstance(value, decl.EachDecl):
                sweeps.append(lower_each(name, value, what, reached, f"{link}.{name}"))
            else:
                fixed.append((name, fixed_value(reached, name, value, what)))
        if choice is not None:
            default = None if choice.default is None else cb.values.encode(choice.default)
            return ir.Link(
                param,
                None,
                tuple(fixed),
                tuple(sweeps),
                ir.Choose(choice.param, branches, default),
            )
        return ir.Link(param, target_key, tuple(fixed), tuple(sweeps))

    sweeps = []
    for slot in slots:
        by_name[slot.name] = slot
        found[slot.name] = _ir_param(slot, directory, cb)
    for p in types.read_parameters(task.fn):
        if isinstance(p.default, decl.EachDecl):
            sweeps.append((p.name, p.default))
    for name, each in sweeps:
        sweep = lower_each(name, each, f"`{name}` of `{task.name}`", [task], name)
        found[name] = found[name]._replace(sweep=sweep)
    for i, n in enumerate(task.links):
        links.append(lower_link(None, n, f"needs[{i}]"))
    for p in types.read_parameters(task.fn):
        if isinstance(p.default, decl.Needs):
            links.append(lower_link(p.name, p.default, p.name))
    cb.slots.setdefault(key, by_name)
    return tuple(found.values()), tuple(links)

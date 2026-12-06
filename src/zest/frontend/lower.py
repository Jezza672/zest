"""Lowering declarations to task specs (architecture.md §2)."""

from zest.core import ir
from zest.core.encoding import Encoded, NotEncodable
from zest.core.errors import UsageError
from zest.frontend import declarations as decl
from zest.frontend import types, values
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


def lower(
    loaded: LoadedZestfile, callbacks: Callbacks | None = None
) -> dict[str, ir.TaskSpec]:
    """A spec for each task of the Zestfile, by name.

    An alias made with `bind` is a spec of its own name whose runs are runs of the original task: it has
    the original's id and full path, and the bound parameters are fixed. Parameters, links and the defaults
    that are values are lowered too. `callbacks` receives the Python side: the tasks, the types that read
    command-line values and the functions that `each` calls.

    Raises:
        UsageError: a `needs` or `each` names something that isn't a task of this Zestfile, or a value that
            can't be encoded.
    """
    cb = callbacks if callbacks is not None else Callbacks()
    specs = {}
    for name, task in loaded.tasks.items():
        base_name = next((n for n, d in loaded.tasks.items() if d is task.base), name)
        full_path = f"{loaded.path}:{base_name}"
        key = _key(loaded, name)
        cb.tasks[key] = (loaded, task)
        params, links = _signature(loaded, task, key, cb)
        specs[name] = ir.TaskSpec(
            id=ir.task_id(full_path),
            full_path=full_path,
            locator=ir.Locator(loaded.path, loaded.module_name, name),
            kind=task.kind,
            flags=task.flags,
            name=name,
            doc=clean_doc(task.fn.__doc__),
            params=params,
            links=links,
            key=key,
        )
    return specs


def _key(loaded: LoadedZestfile, name: str) -> ir.TaskId:
    """The key of the task a Zestfile binds to `name` (see `TaskSpec.key`)."""
    return ir.task_id(f"{loaded.path}:{name}")


def _target_key(loaded: LoadedZestfile, target, what: str) -> ir.TaskId:
    """The key of the task a link names, by the name the Zestfile binds it to."""
    if not isinstance(target, decl.TaskDecl):
        raise UsageError(
            f"`{what}` takes a task or a source, not {type(target).__name__}\n"
            "declare it as a function in a Zestfile, or with `@source`"
        )
    if target.owner != loaded.module_name:
        raise UsageError(
            f"`{what}` names `{target.name}`, which belongs to another Zestfile\nbring it in with `include(...)`"
        )
    for name, bound in loaded.tasks.items():
        if bound is target:
            return _key(loaded, name)
    raise UsageError(
        f"`{what}` names `{target.name}`, which isn't bound to a public name in its Zestfile\n"
        "assign it to a name that doesn't start with `_`"
    )


def _ir_param(slot: values.Slot, directory: str, cb: Callbacks) -> ir.ParamSlot:
    """The spec of a parameter, remembering how to turn its default into a value."""
    default = values.default_encoding(slot, directory)
    if default is not None and slot.role in (ir.VALUE, ir.INTERACTIVE):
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
    loaded: LoadedZestfile, task: decl.TaskDecl, key: ir.TaskId, cb: Callbacks
):
    directory = loaded.directory
    slots = values.slots(loaded, task)
    found: dict[str, ir.ParamSlot] = {}
    by_name: dict[str, values.Slot] = {}
    links: list[ir.Link] = []

    def encode(value, what: str, name: str) -> Encoded:
        try:
            return cb.values.encode(values.absolute(value, directory))
        except NotEncodable as err:
            raise UsageError(
                f"`{name}=` in {what} isn't a value Zest can use: {err}"
            ) from None

    def fixed_value(
        targets: list[decl.TaskDecl], name: str, value, what: str
    ) -> Encoded:
        """The encoding of a value given to a parameter of the tasks a link reaches, as the first of them that
        has the parameter reads it, so a `@parameter` value carries the parameter's tag."""
        for target in targets:
            if name in {i.name for i in types.classify(target.fn)}:
                slot = next(
                    s
                    for s in values.slots(loaded, target, {name: value})
                    if s.name == name
                )
                enc = values.default_encoding(slot, directory)
                assert enc is not None, "a fixed value has an encoding"
                cb.values.default_of(enc, slot, directory)
                return enc
        return encode(
            value, what, name
        )  # `check` reports the parameter the targets lack

    def lower_each(
        param: str, e: decl.EachDecl, what: str, targets: list[decl.TaskDecl]
    ) -> ir.Each:
        arg = e.arg
        if isinstance(arg, decl.TaskDecl):
            return ir.Each(param, ir.EACH_TASK, target=_target_key(loaded, arg, what))
        if hasattr(arg, "__code__"):
            cid = f"{key}#{len(cb.functions)}"
            cb.functions[cid] = (arg, directory)
            names = tuple(i.name for i in types.classify(arg) if i.role != ir.ARGS)
            return ir.Each(param, ir.EACH_CALLBACK, callback=cid, args=names)
        try:
            encoded = tuple(fixed_value(targets, param, v, what) for v in e.values())
        except (UsageError, TypeError) as err:
            raise UsageError(f"`each` in {what} can't use its values: {err}") from None
        return ir.Each(param, ir.EACH_LIST, values=encoded)

    def lower_link(param: str | None, n: decl.Needs) -> ir.Link:
        what = f"needs(...) of `{task.name}`"
        fixed = []
        sweeps = []
        choice = n.target if isinstance(n.target, decl.ChooseDecl) else None
        branches = ()
        if choice is not None:
            branches = tuple(
                (label, _target_key(loaded, t, what))
                for label, t in choice.branches.items()
            )
            if not branches:
                raise UsageError(
                    f"`choose({choice.param!r})` in {what} has no branches"
                )
        else:
            target_key = _target_key(loaded, n.target, what)
        targets = [
            loaded.tasks[n]
            for n in _names_of(loaded, [t for _, t in branches] or [target_key])
        ]
        for name, value in n.fixed.items():
            if isinstance(value, decl.EachDecl):
                sweeps.append(lower_each(name, value, what, targets))
            else:
                fixed.append((name, fixed_value(targets, name, value, what)))
        if choice is not None:
            default = (
                None if choice.default is None else cb.values.encode(choice.default)
            )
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
        sweep = lower_each(name, each, f"`{name}` of `{task.name}`", [task])
        found[name] = found[name]._replace(sweep=sweep)
    for n in task.links:
        links.append(lower_link(None, n))
    for p in types.read_parameters(task.fn):
        if isinstance(p.default, decl.Needs):
            links.append(lower_link(p.name, p.default))
    cb.slots[key] = by_name
    return tuple(found.values()), tuple(links)


def _names_of(loaded: LoadedZestfile, keys: list[ir.TaskId]) -> list[str]:
    """The names a Zestfile binds to the tasks with these keys."""
    return [name for key in keys for name in loaded.tasks if _key(loaded, name) == key]

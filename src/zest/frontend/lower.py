"""Lowering declarations to task specs (architecture.md §2)."""

from zest.core import ir
from zest.frontend import values
from zest.frontend.loader import LoadedZestfile


def clean_doc(doc: str | None) -> str:
    """A docstring with the common indentation removed."""
    if not doc:
        return ""
    lines = doc.expandtabs().split("\n")
    indent = min((len(line) - len(line.lstrip()) for line in lines[1:] if line.strip()), default=0)
    cleaned = [lines[0].strip(), *(line[indent:].rstrip() for line in lines[1:])]
    return "\n".join(cleaned).strip()


def lower(loaded: LoadedZestfile) -> dict[str, ir.TaskSpec]:
    """A spec for each task of the Zestfile, by name.

    An alias made with `bind` is a spec of its own name whose runs are runs of the original task: it has
    the original's id and full path, and the bound parameters are fixed.
    """
    specs = {}
    for name, decl in loaded.tasks.items():
        base_name = next((n for n, d in loaded.tasks.items() if d is decl.base), name)
        full_path = f"{loaded.path}:{base_name}"
        params = tuple(
            ir.ParamSlot(
                name=slot.name,
                role=slot.role,
                type_ref=values.type_ref(slot),
                default=values.default_encoding(slot, loaded.directory),
                keyed=slot.keyed,
                settable=slot.settable,
                shared=slot.shared is not None,
                fixed=bool(slot.fixed),
            )
            for slot in values.slots(loaded, decl)
        )
        specs[name] = ir.TaskSpec(
            id=ir.task_id(full_path),
            full_path=full_path,
            locator=ir.Locator(loaded.path, loaded.module_name, name),
            kind=ir.TASK,
            flags=decl.flags,
            name=name,
            doc=clean_doc(decl.fn.__doc__),
            params=params,
        )
    return specs

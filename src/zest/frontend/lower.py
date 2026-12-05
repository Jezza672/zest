"""Lowering declarations to task specs (architecture.md §2)."""

from zest.core import ir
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
    """A spec for each task of the Zestfile, by name."""
    specs = {}
    for name, decl in loaded.tasks.items():
        full_path = f"{loaded.path}:{name}"
        specs[name] = ir.TaskSpec(
            id=ir.task_id(full_path),
            full_path=full_path,
            locator=ir.Locator(loaded.path, loaded.module_name, name),
            kind=ir.TASK,
            flags=decl.flags,
            name=name,
            doc=clean_doc(decl.fn.__doc__),
        )
    return specs

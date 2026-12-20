"""The `zest` command. `main()` is the console script's entry point.

`__complete` is dispatched before anything else is imported (J43).
"""

import os
import sys
from typing import TYPE_CHECKING

from zest._version import __version__
from zest.core.errors import UsageError

if TYPE_CHECKING:
    # Imported only for annotations: the fast path imports these modules inside the functions that need them (J43).
    from zest.session.invocation import Invocation
    from zest.surfaces.args import Args
    from zest.surfaces.console import Console

# Flags in the grammar that have no behaviour; using one is an error that says so.
_LATER = (
    "why",
    "what",
    "jobs",
    "on",
    "preset",
    "cache",
    "clear",
    "completions",
)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["__complete"]:
        # `__complete` is answered before anything else of the CLI is imported (J43).
        from zest.surfaces import completion

        return completion.run(argv[1:])
    try:
        return _run(argv)
    except Exception as e:
        # Zest's own errors say what exit code they stand for (J49); anything else is a bug and is raised.
        code = getattr(e, "exit_code", None)
        if code is None:
            raise
        # Imported here so that `__complete` doesn't pay for the console (J43).
        from zest.surfaces.console import Console

        Console().error(str(e))
        return code
    except KeyboardInterrupt:
        return 130


def _run(argv: list[str]) -> int:
    # Imported here so that `__complete` doesn't pay for them (J43).
    from zest.surfaces import args as argmod
    from zest.surfaces import reports
    from zest.surfaces.console import Console

    args = argmod.parse(argv)
    console = Console()
    if args.flag("version"):
        console.text(f"zest {__version__}\n")
        return 0
    for key in _LATER:
        if args.flag(key):
            flag = next(name for name, (k, _) in argmod.FLAGS.items() if k == key and name.startswith("--"))
            raise UsageError(f"`{flag}` isn't supported")
    directory = args.flag("directory")
    if directory:
        try:
            os.chdir(directory)
        except OSError as e:
            raise UsageError(f"can't change to `{directory}`: {e.strerror}") from e
    if args.flag("help") and not args.tasks:
        console.text(reports.usage())
        return 0

    # Imported here so that `--version` and `--help` don't import the session and the Zestfile frontend (J43).
    from zest.session.invocation import Invocation

    inv = Invocation(args, console)
    try:
        inv.locate()
        goes_on = inv.will_execute()
        if goes_on:
            inv.start()
        inv.load()
        if not goes_on:
            return _answer(inv, args, console)
        return inv.execute()
    finally:
        inv.finish()


def _answer(inv: Invocation, args: Args, console: Console) -> int:
    """The fast-path commands: the task list, `--help` for named tasks and `--where`."""
    # Imported here for the same reason as in `_run`: only the commands that reach this point need them (J43).
    from zest.session import fastpath
    from zest.surfaces import reports

    if args.flag("plan"):
        rows = inv.plan()
        if rows is not None:
            console.text(reports.plan(rows))
        return 1 if inv.failed() else 0
    if args.flag("log"):
        if not args.tasks:
            raise UsageError("`--log` needs a task: `zest <task> --log`")
        for _, records in fastpath.logs_of(inv):
            console.show_log(records)
        return 0
    if args.flag("where") and not args.tasks:
        raise UsageError("`--where` needs a task: `zest <task> --where`")
    if args.flag("where"):
        _, graph, _ = inv.expand_graph("sweeps")
        for run_id in graph.requested:
            console.text(inv.run_location(graph, run_id) + "\n")
        return 0
    if args.flag("help"):
        plan = inv.expand([spec for _, spec in inv.wanted()])
        resolved = inv.resolve(plan, allow_missing=True)
        try:
            _, graph, _ = inv.expand_graph()
        except UsageError:
            graph = None  # a value is missing, so the output locations aren't known yet
        for index in dict.fromkeys(plan.roots):
            spec = plan.requests[index].spec
            locations = inv.locations_of(graph, spec) if graph is not None else []
            h = fastpath.task_help(inv, plan, resolved, index, locations)
            console.text(reports.task_help(h.name, h.doc, h.rows, h.outputs, h.args, h.needs))
        return 0
    rows, parameters = fastpath.task_list(inv.default_specs(), bool(args.flag("all"))), fastpath.shared_parameters(inv)
    console.text(reports.task_list(rows, parameters))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The `zest` command: `main` is the console script's entry point.

`__complete` is dispatched before anything else is imported (J43).
"""

import contextlib
import functools
import os
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

from zest._version import __version__
from zest.core.errors import HasExitCode, UsageError

if TYPE_CHECKING:
    # Imported only for annotations: the fast path imports these modules inside the functions that need them (J43).
    from zest.core.resources import Offer
    from zest.session.loading import Project, Zestfiles
    from zest.surfaces.args import Args
    from zest.surfaces.console import Console


def main(argv: list[str] | None = None) -> int:
    """Run the `zest` command.

    Args:
        argv: The command-line arguments after the program name. Defaults to `sys.argv[1:]`.

    Returns:
        The exit code: 0 on success, the `exit_code` of a Zest error, or 130 after Ctrl-C.
    """
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["__complete"]:
        # `__complete` is answered before anything else of the CLI is imported (J43).
        from zest.surfaces import completion

        return completion.run(argv[1:])
    try:
        return _run(argv)
    except Exception as e:
        # Zest's own errors say what exit code they stand for (J49); anything else is a bug and is raised.
        if not isinstance(e, HasExitCode):
            raise
        # Imported here so that `__complete` doesn't pay for the console (J43).
        from zest.surfaces.console import Console

        Console().error(str(e))
        return e.exit_code
    except KeyboardInterrupt:
        return 130


def _run(argv: list[str]) -> int:
    """Run a command line other than `__complete`.

    Args:
        argv: The command-line arguments after the program name.

    Returns:
        The exit code.

    Raises:
        UsageError: The command line or a Zestfile is wrong. `main` reports it and returns its exit code. The
            same holds for the other errors of Zest that have an exit code.
    """
    # Imported here so that `__complete` doesn't pay for them (J43).
    from zest.surfaces import args as argmod
    from zest.surfaces.console import Console

    args = argmod.parse(argv)
    console = Console()
    with contextlib.closing(console):
        return _command(args, console)


def _command(args: Args, console: Console) -> int:
    """Run a parsed command line other than `__complete`.

    Args:
        args: The parsed command line.
        console: Where output goes. The caller closes it.

    Returns:
        The exit code.

    Raises:
        UsageError: The command line or a Zestfile is wrong. `main` reports it and returns its exit code. The
            same holds for the other errors of Zest that have an exit code.
    """
    # Imported here so that `__complete` doesn't pay for them (J43).
    from zest.surfaces import reports

    if args.flag("version"):
        console.text(f"zest {__version__}\n")
        return 0
    shell = args.value("completions")
    if shell is not None:
        # Imported here so that other commands don't load the script text.
        from zest.surfaces import completion_scripts

        try:
            text = completion_scripts.script(shell)
        except ValueError as e:
            raise UsageError(f"`--completions`: {e}") from e
        console.text(text)
        return 0
    directory = args.value("directory")
    if directory:
        try:
            os.chdir(directory)
        except OSError as e:
            raise UsageError(f"can't change to `{directory}`: {e.strerror}") from e
    if args.flag("help") and not args.tasks:
        console.text(reports.usage())
        return 0

    # Imported here so that `--version` and a bare `--help` don't import the session and the Zestfile frontend (J43).
    from zest.session import loading, ports

    project = loading.locate_project(args, os.getcwd())
    if args.flag("cache") or args.flag("clear"):
        return _cache(args, project, console)
    what = args.value("what")
    if what is not None:
        if args.tasks:
            raise UsageError("`--what` takes a path and no task: `zest --what <path>`")
        # Reading the manifests needs the state layer, which the other commands that stop after loading keep out
        # (J45).
        from zest.session import provenance

        found = provenance.produced(project, what)
        console.text(reports.what(found.path, found.task, found.given, args.value("directory") or ""))
        return 0
    will_execute = ports.will_execute(args)
    if will_execute or args.flag("plan") or args.flag("why"):
        # Running or planning tasks needs the executor and the state layer, which the fast path keeps out (J43, J45):
        # `Invocation` imports them.
        from zest.session.invocation import Invocation

        inv = Invocation(args, console, project)
        if will_execute:
            return inv.run()
        # `--why` shows the same table as `--plan`, with every difference named instead of the first few.
        rows = inv.plan(full=args.flag("why"))
        if rows is not None:
            console.text(reports.plan(rows))
        return 1 if inv.outcome.failed else 0
    return _answer(loading.load(project, args, loading.project_settings(project, args)), args, console)


def _cache(args: Args, project: Project, console: Console) -> int:
    """Answer `--cache`: show what the cache holds, or with `--clear` empty it.

    Args:
        args: The parsed command line.
        project: The located project.
        console: Where output goes.

    Returns:
        0.

    Raises:
        UsageError: `--clear` is given without `--cache`, or a task is named.
        StateError: `--clear` can't write `.zest/`.
    """
    if not args.flag("cache"):
        raise UsageError("`--clear` goes with `--cache`: `zest --cache --clear`")
    if args.tasks:
        raise UsageError("`--cache` takes no task: `zest --cache [--clear]`")
    # Reading the totals needs the state layer, which the commands that stop after loading keep out (J45).
    from zest.session import cache, loading
    from zest.surfaces import reports

    zestfiles = loading.load(project, args, loading.project_settings(project, args))
    if args.flag("clear"):
        # Only `--clear` needs the modules that move entries and start the tidy-up.
        from zest.session import clear

        removed = clear.clear(project)
        console.text(f"removed {removed} cache {'entry' if removed == 1 else 'entries'}\n")
        return 0
    found = cache.usage_of(project, zestfiles.settings.cache_size())
    rows = [(row.task, row.size, row.entries, row.saved) for row in found.tasks]
    console.text(reports.cache_usage(rows, found.total, found.limit))
    return 0


def _answer(zestfiles: Zestfiles, args: Args, console: Console) -> int:
    """Answer the commands that stop after loading: the task list, `--help` for named tasks, `--where` and `--log`.

    Args:
        zestfiles: The loaded Zestfiles.
        args: The parsed command line.
        console: Where output goes.

    Returns:
        The exit code.

    Raises:
        UsageError: `--log` or `--where` is given without a task, or the tasks can't be resolved or built. `main`
            reports it and returns its exit code.
    """
    # Imported here for the same reason as in `_run`: only the commands that reach this point need them (J43).
    from zest.session import fastpath, graphing
    from zest.surfaces import reports

    outcome = graphing.Outcome()
    with contextlib.ExitStack() as cleanup:

        @functools.cache
        def evaluator() -> graphing.SourceEvaluator:
            """Start the worker that evaluates sources, on the first call."""
            # A sweep over a source needs a worker, which the fast path keeps out. This is called only then (J45).
            from zest.session.placement import local_capacity
            from zest.session.running import Runner
            from zest.session.workspace import Workspace

            workspace = cleanup.enter_context(
                Workspace(zestfiles.project.root, local_capacity(zestfiles.settings), zestfiles.settings.cache_size())
            )
            return Runner(zestfiles, args, console, workspace, outcome)

        def build(evaluate: graphing.Evaluate, offers: Sequence[Offer] = ()) -> graphing.Built:
            """Expand the requested tasks into a graph.

            Args:
                evaluate: Which sources to evaluate while expanding.
                offers: What each executor in use can give, which the resources of the runs are checked against.

            Returns:
                The graph with what building it left behind.
            """
            return graphing.expand_graph(zestfiles, args, console, outcome, evaluate, evaluator, offers)

        if args.flag("log"):
            if not args.tasks:
                raise UsageError("`--log` needs a task: `zest <task> --log`")
            # Reading a stored log needs the state layer, which the other commands here keep out (J45).
            from zest.session import runlogs

            for _, records in runlogs.logs_of(zestfiles, build(graphing.Evaluate.SWEEPS).graph):
                console.show_log(records)
            return 0
        if args.flag("where") and not args.tasks:
            raise UsageError("`--where` needs a task: `zest <task> --where`")
        if args.flag("where"):
            built = build(graphing.Evaluate.SWEEPS, zestfiles.placement.offers())
            for run_id in built.graph.requested:
                console.text(graphing.run_location(zestfiles, built.graph, run_id) + "\n")
            for task, producer in built.evaluation.unknown:
                # The points of a sweep over a run that needs a task aren't known until that task has run (J44).
                console.error(
                    f"the locations of `{task}` can't be known until `{producer}` has run\n"
                    "a task can sweep its own parameter only over a source that needs no task, so give the values of "
                    "the sweep on the command line"
                )
            return 1 if built.evaluation.unknown else 0
        if args.flag("help"):
            plan = graphing.expand(zestfiles, [spec for _, spec in zestfiles.wanted(args.tasks)])
            resolved = graphing.resolve(plan, zestfiles, args, console, allow_missing=True)
            try:
                graph = build(graphing.Evaluate.NONE).graph
            except UsageError:
                graph = None  # a value is missing, so the output locations aren't known yet
            for index in dict.fromkeys(plan.roots):
                spec = plan.requests[index].spec
                locations = graphing.locations_of(zestfiles, graph, spec) if graph is not None else []
                h = fastpath.task_help(plan, resolved, index, locations)
                console.text(reports.task_help(h.name, h.doc, h.rows, h.outputs, h.args, h.needs))
            return 0
    rows = fastpath.task_list(zestfiles.default_specs(), args.flag("all"))
    console.text(reports.task_list(rows, fastpath.shared_parameters(zestfiles)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

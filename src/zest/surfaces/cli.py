"""The `zest` command. `main()` is the console script's entry point.

`__complete` is dispatched before anything else is imported (J43).
"""

import sys

# Flags in the grammar that have no behaviour; using one is an error that says so.
_LATER = (
    "plan", "why", "log", "where", "what", "rerun", "jobs", "on", "preset", "force", "cache", "clear",
    "completions",
)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["__complete"]:
        return 0  # no candidates are offered
    try:
        return _run(argv)
    except Exception as e:
        # Zest's own errors say what exit code they stand for (J49); anything else is a bug and is raised.
        code = getattr(e, "exit_code", None)
        if code is None:
            raise
        from zest.surfaces.console import Console

        Console().error(str(e))
        return code
    except KeyboardInterrupt:
        return 130


def _run(argv: list[str]) -> int:
    import os

    from zest._version import __version__
    from zest.core.errors import UsageError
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
            raise UsageError(f"`{flag}` isn't implemented yet")
    directory = args.flag("directory")
    if directory:
        try:
            os.chdir(directory)
        except OSError as e:
            raise UsageError(f"can't change to `{directory}`: {e.strerror}") from e
    if args.flag("help") and not args.tasks:
        console.text(reports.usage())
        return 0

    from zest.session.invocation import Invocation

    inv = Invocation(args, console)
    try:
        inv.locate()
        goes_on = inv.will_execute()
        if goes_on:
            inv.start()
        inv.load()
        if not goes_on:
            return _answer(inv, args, console, reports)
        return inv.execute()
    finally:
        inv.finish()


def _answer(inv, args, console, reports) -> int:
    """The fast-path commands: the task list and `--help` for named tasks."""
    from zest.session import fastpath

    if args.flag("help"):
        for name, doc in fastpath.help_for(inv.specs_for(args.tasks)):
            console.text(reports.task_help(name, doc))
        return 0
    console.text(reports.task_list(fastpath.task_list(inv.default_specs(), bool(args.flag("all")))))
    return 0


if __name__ == "__main__":
    sys.exit(main())

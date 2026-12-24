"""Formats the text the user reads: the task list, a task's `--help`, the `--plan` table and failure text.

A failed run reports its chain, the command that runs it again and the tasks that didn't run. The session
passes facts and rows of strings; this module words them.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING

from zest.core.encoding import Encoded

if TYPE_CHECKING:
    # Annotation-only imports of modules kept off the fast path (J45).
    from zest.exec.protocol import ErrorInfo
    from zest.session.pytest_session import Failure

MAX_NOT_RUN_LISTED = 10
"""How many requested tasks that couldn't run are listed after a failure; the rest are counted."""

LOG_LINES_IN_TEST_REPORT = 40
"""How many lines from the end of a failed run's log a failed pytest test shows."""

USAGE = "usage: zest [options] [task ...] [name=value ...]"

FLAG_HELP = """\
  --help, -h            with task names, everything about those tasks; otherwise this text
  --list [--all]        list tasks; --all includes hidden ones
  --where               print the output directory of each named task
  --plan                show what would run, without running anything
  --why                 explain why tasks would rerun
  --log                 show the log of a task's most recent run
  --what <path>         show the task and values that produced a file or directory
  --cache [--clear]     show how much space the cache uses and what it has saved; --clear empties it
  --keep-going, -k      keep running independent tasks after one fails
  -C <dir>              run as if zest were started in <dir>
  --version             print the version"""


def usage() -> str:
    """Word a bare `--help`: the usage line and the flags."""
    return f"{USAGE}\n\nFlags:\n{FLAG_HELP}\n"


def _rows(rows: list[tuple[str, str, str, str]]) -> list[str]:
    """Align parameter rows into lines of the form `name = shown  doc  status`.

    Args:
        rows: One (name, shown value, description, where the value came from) tuple for each parameter.

    Returns:
        One line for each row, with the columns padded to the widest cell; empty when there are no rows.
    """
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    lines = []
    for row in rows:
        name, shown, doc, status = (cell.ljust(widths[i]) for i, cell in enumerate(row))
        lines.append(f"  {name} = {shown}    {doc}    {status}".rstrip())
    return lines


CACHED_MARK = "\u25cf"


def task_list(
    rows: list[tuple],
    parameters: list[tuple[str, str, str, str]] | None = None,
) -> str:
    """Word the task list.

    A cached task carries a mark, which a legend on the heading line explains.

    Args:
        rows: One (name, one-line description) or (name, description, cached) tuple for each task.
        parameters: The shared parameters as (name, type or choices, description, default), shown in a section of
            their own.

    Returns:
        The text, ending in a newline.
    """
    if not rows:
        text = "Tasks\n  (none)\n"
    else:
        width = max(len(row[0]) for row in rows)
        marked = any(len(row) > 2 and row[2] for row in rows)
        lines = [f"Tasks{' ' * (width + 2)}{CACHED_MARK} = cached" if marked else "Tasks"]
        for row in rows:
            name, summary = row[0], row[1]
            mark = (CACHED_MARK if len(row) > 2 and row[2] else " ") + "  " if marked else ""
            lines.append(f"  {name.ljust(width)}  {mark}{summary}".rstrip())
        text = "\n".join(lines) + "\n"
    if parameters:
        text += "\nParameters\n" + "\n".join(_rows(parameters)) + "\n"
    return text


def task_help(
    name: str,
    doc: str,
    parameters: list[tuple[str, str, str, str]] | None = None,
    outputs: list[str] | None = None,
    passthrough: list[str] | None = None,
    needs: list[tuple[str, list[str]]] | None = None,
) -> str:
    """Word `--help` for one task.

    Args:
        name: The task's name.
        doc: The task's docstring; its first line follows the name.
        parameters: One (name, shown value, description, where the value came from) tuple for each parameter.
        outputs: The output directories.
        passthrough: The names of parameters that collect the arguments after `--`.
        needs: For each dependency, its name and the names of what it depends on.

    Returns:
        The text, ending in a newline.
    """
    summary, _, rest = doc.partition("\n")
    head = f"{name} \u2014 {summary}" if summary else name
    parts = [head]
    if rest.strip():
        parts.append(rest.strip("\n"))
    parts.extend(_rows(parameters or []))
    if needs:
        chain = [f"{name} \u2190 {', '.join(below)}" if below else name for name, below in needs]
        parts.append("  needs: " + "; ".join(chain))
    for name_ in passthrough or []:
        parts.append(f"  {name_}: the arguments after `--`")
    for path in outputs or []:
        parts.append(f"  outputs: {path}")
    return "\n".join(parts) + "\n"


def size_text(size: int) -> str:
    """Word a number of bytes as `512 B`, `48.2 KB`, `1.5 MB` or `2.3 GB`, in the units of the `cache-size` setting.

    Args:
        size: The size in bytes.

    Returns:
        The wording, in the largest unit that keeps the number at 1 or more; a unit is 1000 of the one before. The
        number is rounded before the unit is chosen, so it never reads `1000.0 KB`.
    """
    if size < 1000:
        return f"{size} B"
    shown = size / 1000
    for unit in ("KB", "MB"):
        if round(shown, 1) < 1000:
            return f"{shown:.1f} {unit}"
        shown /= 1000
    return f"{shown:.1f} GB"


def duration_text(seconds: float, tenths: bool = False) -> str:
    """Word a length of time as `0s`, `45s`, `3m12s` or `2h04m`.

    Args:
        seconds: The length in seconds.
        tenths: Whether a time under ten seconds shows a decimal, as `0.2s`, instead of whole seconds.

    Returns:
        The wording.
    """
    if tenths and round(seconds, 1) < 10:
        return f"{max(seconds, 0.0):.1f}s"
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def cache_usage(rows: Sequence[tuple[str, int, int, float]], total: int, limit: int) -> str:
    """Word `zest --cache`: the space and the saved time of each task, and the total against `cache-size`.

    Args:
        rows: One (task, size in bytes, number of entries, seconds saved) tuple for each task.
        total: What the cache is charged in all, in bytes.
        limit: The `cache-size` setting in bytes.

    Returns:
        The text, ending in a newline.
    """
    lines = ["Cache"]
    if not rows:
        lines.append("  (empty)")
    else:
        width = max(len(task) for task, *_ in rows)
        for task, size, entries, saved in rows:
            lines.append(
                f"  {task.ljust(width)}  {size_text(size):>10}  {entries:>5} {'entry' if entries == 1 else 'entries'}"
                f"  saved {duration_text(saved, tenths=True)}"
            )
    lines.append(f"Total {size_text(total)} of {size_text(limit)}")
    return "\n".join(lines) + "\n"


def plan(rows: Sequence[tuple[str, str, str, str]]) -> str:
    """Word the `--plan` table.

    A task with several runs, or a fan-out that waits for a result, shows its count after its name.

    Args:
        rows: One (task, number of runs or "?", outcome, reason) tuple for each task.

    Returns:
        The table, one line for each task, ending in a newline.
    """
    labels = [f"{name} \u00d7 {count}" if count != "1" else name for name, count, _, _ in rows]
    width = max((len(label) for label in labels), default=0)
    outcome_width = max((len(outcome) for _, _, outcome, _ in rows), default=0)
    lines = []
    for label, (_, _, outcome, reason) in zip(labels, rows, strict=True):
        lines.append(f"  {label.ljust(width)}  {outcome.ljust(outcome_width)}  {reason}".rstrip())
    return "\n".join(lines) + "\n"


def what(shown: str, task: str, given: Sequence[str], directory: str) -> str:
    """Word `--what`: the task and values that produced a path, and the command that rebuilds it.

    Args:
        shown: The path as the user is shown it.
        task: The task as it is typed on the command line.
        given: The `name=value` pairs of the run that produced the path.
        directory: The `-C` directory, empty for none.

    Returns:
        Two lines, the second of which is the command, ending in a newline.
    """
    label = f"{task} ({' '.join(given)})" if given else task
    command = rerun_command(task, given, directory, ())
    return f"{shown} was made by {label}\n  rebuild with: {command}\n"


def run_label(task: str, own: Sequence[tuple[str, Encoded]]) -> str:
    """Describe a run on one line: its task and every value it receives.

    Args:
        task: The task's name.
        own: The values the run receives.

    Returns:
        `task (name=value ...)`, or the task alone when the run receives nothing.
    """
    given = [f"{n}={e.text}" for n, e in own]
    return f"{task} ({' '.join(given)})" if given else task


def chain_text(chain: Sequence[str], label: str) -> str:
    """Word the chain from a requested task to the failed run, as the failure line shows it.

    Args:
        chain: The names of the tasks from the requested one down to the one the failed run belongs to.
        label: The failed run as `run_label` words it.

    Returns:
        The names and the label joined with arrows.
    """
    return " \u2192 ".join([*chain, label])


def rerun_command(task: str, given: Sequence[str], directory: str, passthrough: Sequence[str]) -> str:
    """Word the command that runs a task again.

    Args:
        task: The task as it is named on the command line.
        given: The `key=value` pairs the task needs.
        directory: The `-C` directory, empty for none.
        passthrough: The arguments after `--`, empty for none.

    Returns:
        The command, with each argument quoted for a shell.
    """
    # Imported here: it costs about 0.2 ms, which `--version` and a bare `--help` don't need to pay.
    import shlex

    parts = ["zest"]
    if directory:
        parts.append(f"-C {shlex.quote(directory)}")
    parts.append(shlex.quote(task))
    parts.extend(shlex.quote(g) for g in given)
    if passthrough:
        parts.append("--")
        parts.extend(shlex.quote(a) for a in passthrough)
    return " ".join(parts)


def failure_text(name: str, error: ErrorInfo, rerun: str) -> str:
    """Word a failed run: its traceback when it has one, otherwise its message, then the command that runs it again.

    Args:
        name: The failed run, with the tasks that led to it, as `chain_text` words it.
        error: What the run raised.
        rerun: The command that runs it again, as `rerun_command` words it.

    Returns:
        The lines, each ending in a newline.
    """
    if error.traceback:
        text = error.traceback.rstrip("\n") + f"\n{name} failed\n"
    else:
        text = f"{name} failed: {error.message}\n"
    for note in error.notes:
        text += f"  {note}\n"
    return text + f"  rerun with: {rerun}\n"


def failed_test_report(failures: Sequence[Failure], message: str) -> str:
    """Word why a test collected by the pytest plugin didn't pass.

    A test whose own run failed shows the failure, the rerun command and the end of the log. A test that needs a
    run that failed starts with the name of that run. A failure's full report is shown once; the other tests that
    need the run get one line that points to it. The first line says which run failed and why, since pytest shows
    it in its summary of failed tests.

    Args:
        failures: The failed runs that stopped the test, in the order they failed.
        message: What stopped the test; empty for none.

    Returns:
        The report, as plain text with `->` in the chain.
    """
    heads: list[str] = []
    bodies: list[str] = []
    for failure in failures:
        failed = failure.failed
        head = chain_text(failure.chain, run_label(failed.task, failed.own)).replace("\u2192", "->")
        if failure.chain:
            heads.append(f"dependency `{failed.task}` failed")
        elif failed.error.traceback:
            reason = failed.error.message.splitlines()[0] if failed.error.message else ""
            heads.append(f"`{failed.task}` failed: {reason}")
        if failure.repeated:
            bodies.append(f"{head} failed; the full report is with the first test that needs it")
            continue
        rerun = failed.rerun
        command = rerun_command(rerun.task, rerun.given, rerun.directory, rerun.passthrough)
        bodies.append(failure_text(head, failed.error, command).rstrip("\n"))
        tail = failure.log.splitlines()[-LOG_LINES_IN_TEST_REPORT:]
        if tail:
            bodies.append(f"end of the log of {failed.task}:")
            bodies.extend(f"  {line}" for line in tail)
    return "\n".join([*heads, *([message] if message else []), *bodies])


def not_run_lines(chains: Sequence[Sequence[str]], label: str) -> list[str]:
    """List the lines that name the requested tasks that couldn't run because of a failure.

    Args:
        chains: For each such task, the names of the tasks from it down to the one the failed run belongs to.
        label: The failed run as `run_label` words it.

    Returns:
        One chain for each of the first `MAX_NOT_RUN_LISTED` tasks, then a count of the rest.
    """
    lines = [chain_text(chain, label) for chain in chains[:MAX_NOT_RUN_LISTED]]
    if len(chains) > MAX_NOT_RUN_LISTED:
        lines.append(f"{len(chains) - MAX_NOT_RUN_LISTED} more")
    return lines

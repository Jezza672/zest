"""Formats the task list, a task's `--help` and the `--plan` table as text, from rows of strings that the session builds."""

USAGE = "usage: zest [options] [task ...] [name=value ...]"

FLAG_HELP = """\
  --help, -h            with task names, everything about those tasks; otherwise this text
  --list [--all]        list tasks; --all includes hidden ones
  --where               print the output directory of each named task
  --plan                show what would run, without running anything
  --keep-going, -k      keep running independent tasks after one fails
  -C <dir>              run as if zest were started in <dir>
  --version             print the version"""


def usage() -> str:
    return f"{USAGE}\n\nFlags:\n{FLAG_HELP}\n"


def _rows(rows: list[tuple[str, str, str, str]]) -> list[str]:
    """Aligned parameter lines: `name = shown  doc  status`."""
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
    """The task list: `rows` are (name, one-line description) or (name, description, cached). A cached task
    carries a mark, which a legend on the heading line explains. `parameters` are the shared parameters as
    (name, type or choices, description, default), shown in a section of their own."""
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
    """Everything about one task: its description, each parameter with its type or choices, its
    description and where its value comes from, where its outputs go, and the pass-through arguments."""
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


def plan(rows: list[tuple[str, str, str, str]]) -> str:
    """The plan: `rows` are (task, number of runs or "?", outcome, reason).

    A task with several runs, or a fan-out that waits for a result, shows its count after its name.
    """
    labels = [f"{name} \u00d7 {count}" if count != "1" else name for name, count, _, _ in rows]
    width = max((len(label) for label in labels), default=0)
    outcome_width = max((len(outcome) for _, _, outcome, _ in rows), default=0)
    lines = []
    for label, (_, _, outcome, reason) in zip(labels, rows, strict=True):
        lines.append(f"  {label.ljust(width)}  {outcome.ljust(outcome_width)}  {reason}".rstrip())
    return "\n".join(lines) + "\n"

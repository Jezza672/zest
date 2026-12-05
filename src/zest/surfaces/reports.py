"""Text for the task list and `--help`, from plain data."""

USAGE = "usage: zest [options] [task ...] [name=value ...]"

FLAG_HELP = """\
  --help, -h            with task names, everything about those tasks; otherwise this text
  --list [--all]        list tasks; --all includes hidden ones
  --keep-going, -k      keep running independent tasks after one fails
  -C <dir>              run as if zest were started in <dir>
  --version             print the version"""


def usage() -> str:
    return f"{USAGE}\n\nFlags:\n{FLAG_HELP}\n"


def task_list(rows: list[tuple[str, str]]) -> str:
    """The task list: `rows` are (name, one-line description)."""
    if not rows:
        return "Tasks\n  (none)\n"
    width = max(len(name) for name, _ in rows)
    lines = ["Tasks"]
    for name, summary in rows:
        lines.append(f"  {name.ljust(width)}  {summary}".rstrip())
    return "\n".join(lines) + "\n"


def task_help(name: str, doc: str) -> str:
    summary, _, rest = doc.partition("\n")
    head = f"{name} — {summary}" if summary else name
    parts = [head]
    if rest.strip():
        parts.append(rest.strip("\n"))
    return "\n".join(parts) + "\n"

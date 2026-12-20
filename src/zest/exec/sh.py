"""The `sh` helper: runs a shell command from a task, forwards its output to the terminal and captures it.

`zest.sh` loads this module on first use, so a Zestfile's top level doesn't import `subprocess` or `threading`.
"""

import errno
import os
import selectors
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from string.templatelib import Interpolation, Template, convert

from zest.exec import capture
from zest.state import logs


class ShError(Exception):
    """Raised by `sh` when a command exits with a non-zero code and `check` is on.

    The task that doesn't catch it fails. `result` holds the captured output and the exit code.

    Attributes:
        result: What the command printed and its exit code.
    """

    def __init__(self, message: str, result: ShResult) -> None:
        """Record the failure.

        Args:
            message: The text of the error, which names the exit code and the command.
            result: What the command printed and its exit code.
        """
        super().__init__(message)
        self.result = result


class ShResult:
    """What a command run by `sh` printed and its exit code.

    Attributes:
        out: Captured standard output.
        err: Captured standard error.
        code: The exit code.

    Examples:
        ```python
        result = sh("echo hello")
        result.out    # captured stdout
        result.err    # captured stderr
        result.code   # exit code
        ```
    """

    __slots__ = ("code", "err", "out")

    def __init__(self, out: str, err: str, code: int) -> None:
        """Hold the captured output and exit code of a command.

        Args:
            out: Captured standard output.
            err: Captured standard error.
            code: The exit code.
        """
        self.out = out
        self.err = err
        self.code = code

    def __repr__(self) -> str:
        """The exit code and both captured streams."""
        return f"ShResult(code={self.code}, out={self.out!r}, err={self.err!r})"


def _quote_items(value: Iterable[object]) -> str:
    """Quote each item for the shell and join them with spaces.

    Args:
        value: The items of a list or other iterable put into a t-string.

    Returns:
        The quoted items, separated by spaces.
    """
    return " ".join(shlex.quote(_text(item)) for item in value)


def _text(value: object) -> str:
    """Turn a value put into a command into text.

    Args:
        value: The value from the t-string.

    Returns:
        A file name decoded from `bytes`, otherwise `str(value)`.
    """
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return str(value)


def render(template: Template) -> tuple[str, list[str]]:
    """Build the command text for a t-string, with each value quoted for the shell.

    A list or other iterable becomes separate arguments. A value that already has quotes around it in
    the template gets a warning, because the quoting is then usually wrong.

    Args:
        template: The t-string a task passed to `sh`.

    Returns:
        The command text, and the warnings about the template, in the order the values appear.
    """
    parts: list[str] = []
    warnings: list[str] = []
    items = list(template)
    for i, item in enumerate(items):
        if not isinstance(item, Interpolation):
            parts.append(item)
            continue
        previous = items[i - 1] if i > 0 else ""
        following = items[i + 1] if i + 1 < len(items) else ""
        before = previous if isinstance(previous, str) else ""
        after = following if isinstance(following, str) else ""
        if before[-1:] in ("'", '"') and after[:1] == before[-1:]:
            warnings.append(
                f"sh: `{{{item.expression}}}` has quotes around it in the command; sh quotes values itself, "
                "so remove them"
            )
        value = item.value
        if item.conversion:
            value = convert(value, item.conversion)
        if item.format_spec:
            value = format(value, item.format_spec)
        if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
            parts.append(shlex.quote(_text(value)))
        else:
            parts.append(_quote_items(value))
    return "".join(parts), warnings


def _forward(fd: int, data: bytes) -> None:
    """Write command output to the terminal, after Python's own buffered output so the order is kept.

    Args:
        fd: The file descriptor: 1 for standard output, 2 for standard error.
        data: The bytes to write.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def sh(
    command: str | Template,
    *,
    quiet: bool = False,
    check: bool = True,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, object] | None = None,
    shell: str | None = None,
) -> ShResult:
    """Run a shell command from a task, forward its output to the terminal and capture it.

    The output goes to the terminal unless `quiet` is on, and is also captured in the task's log. A
    non-zero exit code raises `ShError`, so the task fails, unless `check` is off.

    In an interactive run on a terminal, the command uses the task's terminal for its input and output, so it can
    read what the person types and sees a terminal. Its output is in the log but not in the result, whose `out` and
    `err` are empty, and `quiet` has no effect.

    Use a t-string to put values into a command. `sh` quotes each value for you and expands a list, or any
    other iterable, into separate arguments. Don't put quotes around a value yourself: Zest warns about that, and
    about an f-string with values in it, because both usually mean the quoting is wrong. A plain string is fine
    for a command with no values in it.

    Args:
        command: The command, as a string or a t-string.
        quiet: Capture the output in the task's log without forwarding it to the terminal.
        check: Raise `ShError` when the exit code isn't zero. Turn it off to handle the exit code yourself.
        cwd: The working directory for the command. Without it, the directory of the Zestfile that defines the
            task.
        env: Variables to add to the environment the command inherits. A value of None removes a variable.
        shell: The shell to run the command with. Without it, the system default.

    Returns:
        The captured output and the exit code.

    Raises:
        TypeError: `command` is neither a string nor a t-string.
        ShError: The command exited with a non-zero code and `check` is on.
        OSError: `cwd` doesn't exist, or `shell` can't be run. A command that doesn't exist exits with code 127
            and raises `ShError`.

    Examples:
        ```python
        result = sh("echo hello")
        print(result.out, result.code)

        srcs = [Path("rtl/a b.sv"), Path("rtl/c.sv")]
        sh(t"lint-tool --top {top} {srcs}")    # runs: lint-tool --top soc 'rtl/a b.sv' rtl/c.sv

        sh("synth-tool --version", quiet=True, env={"TOOL_HOME": "/opt/tool", "DEBUG": None})
        ```

    See https://github.com/Jezza672/zest/blob/main/docs/Zestfiles.md#sh.
    """
    if isinstance(command, Template):
        text, warnings = render(command)
        for warning in warnings:
            capture.warn(warning)
    elif isinstance(command, str):
        text = command
    else:
        raise TypeError(f"sh takes a string or a t-string, not {type(command).__name__}")

    child_env = None
    if env:
        child_env = dict(os.environ)
        for key, value in env.items():
            if value is None:
                child_env.pop(key, None)
            else:
                child_env[key] = str(value)
    args = [shell, "-c", text] if shell else text
    cwd_arg = os.fspath(cwd) if cwd is not None else None

    def spawn(argv: str | list[str], use_shell: bool) -> subprocess.Popen:
        """Start the command with its output piped back.

        Args:
            argv: The command text, or the program and its arguments.
            use_shell: Run `argv` through the system shell.

        Returns:
            The started process.

        Raises:
            OSError: The program or shell can't be started.
        """
        return subprocess.Popen(
            argv, shell=use_shell, cwd=cwd_arg, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )

    if isinstance(capture.current(), capture.TerminalCapture):
        return _run_on_terminal(args if shell else text, not shell, cwd_arg, child_env, text, check)
    try:
        proc = spawn(args, not shell)
    except OSError as e:
        if not shell or e.errno != errno.ENOEXEC:
            raise
        # a shell script without a #! line: a shell would run it with /bin/sh, so do the same
        proc = spawn(["/bin/sh", shell, "-c", text], False)
    assert proc.stdout is not None and proc.stderr is not None
    chunks: dict[int, list[bytes]] = {1: [], 2: []}
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, 1)
    sel.register(proc.stderr, selectors.EVENT_READ, 2)
    try:
        while sel.get_map():
            for key, _ in sel.select():
                data = os.read(key.fd, 65536)
                if not data:
                    sel.unregister(key.fileobj)
                    continue
                chunks[key.data].append(data)
                if quiet:
                    capture.write_quiet(logs.LogKind.STDOUT if key.data == 1 else logs.LogKind.STDERR, data)
                else:
                    _forward(key.data, data)
        code = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        sel.close()
        proc.stdout.close()
        proc.stderr.close()
    result = ShResult(b"".join(chunks[1]).decode(errors="replace"), b"".join(chunks[2]).decode(errors="replace"), code)
    if check and code != 0:
        raise ShError(f"command exited with code {code}: {text}", result)
    return result


def _run_on_terminal(
    argv: str | list[str], use_shell: bool, cwd: str | None, env: Mapping[str, str] | None, text: str, check: bool
) -> ShResult:
    """Run a command with the task's terminal as its standard input, output and error.

    Args:
        argv: The command text, or the shell and its arguments.
        use_shell: Run `argv` through the system shell.
        cwd: The command's working directory.
        env: The command's environment; None to inherit.
        text: The command as written, for the failure message.
        check: Raise `ShError` when the exit code isn't zero.

    Returns:
        The exit code, with empty output.

    Raises:
        OSError: The program or shell can't be started.
        ShError: The command exited with a non-zero code and `check` is on.
    """
    code = subprocess.run(argv, shell=use_shell, cwd=cwd, env=env, check=False).returncode
    result = ShResult("", "", code)
    if check and code != 0:
        raise ShError(f"command exited with code {code}: {text}", result)
    return result

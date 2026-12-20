"""`sh`: run a shell command, forward its output and capture it (Zestfiles.md, Helpers)."""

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
    """A command exited with a non-zero code and `check` was on."""

    def __init__(self, message: str, result: ShResult) -> None:
        super().__init__(message)
        self.result = result


class ShResult:
    __slots__ = ("code", "err", "out")

    def __init__(self, out: str, err: str, code: int) -> None:
        self.out = out
        self.err = err
        self.code = code

    def __repr__(self) -> str:
        return f"ShResult(code={self.code}, out={self.out!r}, err={self.err!r})"


def _quote_items(value: Iterable[object]) -> str:
    return " ".join(shlex.quote(_text(item)) for item in value)


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return str(value)


def render(template: Template) -> tuple[str, list[str]]:
    """The command text for a t-string, with each value quoted, and the warnings about it.

    A list or other iterable becomes separate arguments. A value that already has quotes around it in
    the template gets a warning, because the quoting is then usually wrong.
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
    """Run `command` (a string or a t-string) in a shell and return its `ShResult`."""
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
        return subprocess.Popen(
            argv, shell=use_shell, cwd=cwd_arg, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )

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

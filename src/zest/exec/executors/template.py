"""Run tasks through a command rendered from a template.

The executor writes a spec for each job, renders the submit command from the template, runs it on a waiting
thread and reads the result file when it exits (wiki Architecture §7, *Executors*). The submit command is expected
to wait until the job has ended. The job's own output goes to the run's log, so what the command prints itself goes
to a file next to the spec, whose end is shown when the job leaves no result.
"""

import os
import shlex
import subprocess
import threading
from collections.abc import Mapping

from zest.core.errors import UsageError
from zest.core.resources import Capacity, template_fields
from zest.exec import procs
from zest.exec.executors.farm import FarmExecutor, FarmHandle
from zest.state.layout import Layout

SUBMIT_OUTPUT_TAIL_BYTES = 4000  # bytes of the submit command's output that go into the failure message


def render(template: str, command: list[str], amounts: Mapping[str, int]) -> str:
    """Fill in a command template for a job.

    The result is for `/bin/sh -c`. `{command}` becomes the job's command with each word quoted for the shell, and
    every other placeholder the amount of the resource it names.

    Args:
        template: The executor's `submit` or `interactive` template.
        command: The words of the command that runs the job.
        amounts: The amount of each resource the run uses, `cpus` included.

    Returns:
        The command line.

    Raises:
        UsageError: The template isn't valid, or has a placeholder for a resource that `amounts` doesn't have.
    """
    fields = template_fields(template)
    missing = [name for name in fields if name != "command" and name not in amounts]
    if missing:
        raise UsageError(
            f"the template `{template}` has the placeholder `{{{missing[0]}}}`, but the task doesn't use "
            f"`{missing[0]}`\nadd `@uses({missing[0]}=...)` to the task, or take the placeholder out of the template"
        )
    return template.format_map({**amounts, "command": shlex.join(command)})


class TemplateExecutor(FarmExecutor):
    """Runs work items as jobs that a rendered command line submits, one job per item."""

    def __init__(
        self,
        name: str,
        submit: str,
        interactive: str | None,
        capacity: Capacity,
        layout: Layout,
        invocation: str,
        root: str,
        python: str | None = None,
    ) -> None:
        """Prepare the executor without submitting a job.

        Args:
            name: The executor's name, as shown to the user.
            submit: The command template that submits a job and waits until it has ended.
            interactive: The command template for interactive items; None for an executor that has none.
            capacity: What the executor can give.
            layout: The `.zest/` layout, which gives the run directory for specs and results.
            invocation: The id of the invocation, which names the run directory.
            root: The project root, which the submit commands run in.
            python: The interpreter that runs jobs. The one running Zest when omitted.
        """
        super().__init__(name, capacity, layout, invocation, root, python)
        self.submit = submit
        self.interactive = interactive
        self._procs: dict[int, subprocess.Popen] = {}
        self._stopped: set[int] = set()

    def _launch(self, handle: FarmHandle, amounts: Mapping[str, int]) -> None:
        """Run the submit command for a job and wait for it on a thread of its own.

        An interactive item uses the interactive template, when there is one, and the terminal of the invoker. The
        command's own output goes to a file next to the job's spec.

        Args:
            handle: The job to start.
            amounts: The amount of each resource the job's item uses.
        """
        template, interactive = self.submit, False
        if handle.item.interactive and self.interactive is not None:
            template, interactive = self.interactive, True
            handle.terminal = True
        try:
            line = render(template, list(handle.job.command), amounts)
        except UsageError as e:
            self._ended(handle, None, f"`{self.name}` can't run the task\n{e}")
            return
        try:
            if interactive:
                proc = procs.popen_in_group(["/bin/sh", "-c", line], cwd=self.root)
            else:
                with open(handle.job.output, "wb") as out:
                    proc = procs.popen_in_group(
                        ["/bin/sh", "-c", line],
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=subprocess.STDOUT,
                        cwd=self.root,
                    )
        except OSError as e:
            self._ended(handle, None, f"couldn't run the submit command of `{self.name}`: {e.strerror or e}")
            return
        self._procs[handle.id] = proc
        threading.Thread(target=self._wait, args=(handle, proc), name=f"zest-wait-{handle.id}", daemon=True).start()

    def _wait(self, handle: FarmHandle, proc: subprocess.Popen) -> None:
        """Wait for a submit command to exit and report it. Runs on a thread of its own.

        This thread is the only one that collects the command. When `_stop` stopped it, the processes it left in
        its group are stopped here, after the command has been collected.

        Args:
            handle: The job the command submitted.
            proc: The command.
        """
        status = proc.wait()
        self._procs.pop(handle.id, None)
        if handle.id in self._stopped:
            self._stopped.discard(handle.id)
            procs.stop_leftovers(proc)
        self._ended(handle, status, _tail(handle.job.output))

    def _stop(self, handle: FarmHandle) -> None:
        """Terminate the submit command and the processes it started.

        Most job schedulers cancel a job when their submit command is terminated. The cancel marker covers the rest.
        The waiting thread collects the command, so this only signals it.

        Args:
            handle: The job to stop.
        """
        proc = self._procs.get(handle.id)
        if proc is not None:
            self._stopped.add(handle.id)
            procs.stop_started(proc)


def _tail(path: str) -> str:
    """Read the end of a submit command's output, for the message about a job that left no result.

    Args:
        path: The file the command's output went to.

    Returns:
        The last bytes decoded, with surrounding whitespace removed; empty when the file can't be read.
    """
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - SUBMIT_OUTPUT_TAIL_BYTES))
            return f.read().decode(errors="replace").strip()
    except FileNotFoundError:
        return ""  # an interactive command writes to the terminal, so there is no file

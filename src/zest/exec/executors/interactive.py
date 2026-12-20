"""Interactive runs on this machine: a fresh `zest._job` process on the user's terminal (wiki Architecture §7, J39).

An interactive run never goes to a pooled worker, whose input and output carry the worker protocol. It runs as a
job, like a farm job, whose standard input, output and error are the invoker's. The job gives the task a
pseudo-terminal (`zest.exec.capture`) and copies everything shown into the run's log.
"""

from zest.core.resources import LOCAL_EXECUTOR, Capacity
from zest.exec.executors.template import TemplateExecutor
from zest.state.layout import Layout

_COMMAND_ONLY = "{command}"
"""A command template that runs the job's command as it is."""


class InteractiveJobs(TemplateExecutor):
    """Runs interactive work items as local `zest._job` processes that share the invoker's terminal.

    It is a template executor whose command is the job's command, so a job is started, waited for, read and
    cancelled as a farm job is. The local executor gives it the interactive items.
    """

    def __init__(
        self, capacity: Capacity, layout: Layout, invocation: str, root: str, python: str | None = None
    ) -> None:
        """Prepare the executor without starting a job.

        Args:
            capacity: What the machine can give.
            layout: The `.zest/` layout, which gives the run directory for specs and results.
            invocation: The id of the invocation, which names the run directory.
            root: The project root, which jobs run in.
            python: The interpreter that runs jobs. The one running Zest when omitted.
        """
        super().__init__(LOCAL_EXECUTOR, _COMMAND_ONLY, _COMMAND_ONLY, capacity, layout, invocation, root, python)

    @property
    def busy(self) -> bool:
        """Whether a job has started and its end hasn't been reported."""
        return bool(self._running)

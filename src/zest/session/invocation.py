"""One invocation of a command that runs tasks or plans them, one step at a time.

See wiki Architecture §1, *Lifecycle of an invocation*.

Each step is a method that returns what the next step needs: the project's workspace, the loaded Zestfiles, the
checked graph and the exit code. The work of a step is done by the module that owns it: `loading`, `graphing`,
`planning`, `running` and `workspace`. This module imports the executor and the state layer, so commands that
answer after loading and need neither (the task list, `--help`, `--where`, completion) use `loading`,
`graphing` and `fastpath` instead.
"""

from zest.core.errors import RunFailed
from zest.core.resources import Offer
from zest.exec.executors.local import LocalExecutor
from zest.session import graphing, loading, planning
from zest.session.demands import local_capacity
from zest.session.graphing import Built, Evaluate, Outcome
from zest.session.loading import Project, Zestfiles
from zest.session.planning import PlanRow
from zest.session.ports import CommandLine, Terminal
from zest.session.running import Runner
from zest.session.workspace import Workspace


class Invocation:
    """The lifecycle of one command in a located project.

    The caller locates the project (`loading.locate_project`) and passes it in, so that commands answered on the
    fast path get a `Project` without importing this module, which pulls in the executor and the state layer.
    """

    def __init__(self, args: CommandLine, console: Terminal, project: Project) -> None:
        """Prepare to run a command.

        Args:
            args: The parsed command line.
            console: Where output, warnings and failures go.
            project: The project the command works in, as `loading.locate_project` found it.
        """
        self.args = args
        self.console = console
        self.project = project
        self.settings = loading.project_settings(project, args)
        """The invocation's settings, shared by everything that reads one."""
        self.outcome = Outcome()
        """Whether a task or source has failed, which decides the exit code."""

    def run(self) -> int:
        """Run the tasks the command line names.

        It loads the Zestfiles, builds and checks the graph, executes it and finishes (wiki Architecture §1,
        *Lifecycle of an invocation*).

        Returns:
            0 when everything succeeded, `RunFailed.exit_code` when a task or source failed.

        Raises:
            UsageError: A value or name no task takes, or a check that fails before anything runs.
            CheckError: The graph has a structural error or conflicting writes and reads.
        """
        with self._workspace() as workspace:
            self.start(workspace)
            zestfiles = self.load()
            runner = Runner(zestfiles, self.args, self.console, workspace, self.outcome)
            built = self._build_unless_failed(zestfiles, runner)
            return RunFailed.exit_code if built is None else runner.execute(built)

    def _workspace(self) -> Workspace:
        """Describe the project's `.zest/` and the local executor.

        Returns:
            The workspace, which the caller enters. The settings for the local executor are read now.

        Raises:
            UsageError: A setting has the wrong form.
        """
        return Workspace(self.project.root, local_capacity(self.settings))

    def plan(self, full: bool = False) -> list[PlanRow] | None:
        """Work out what a run would do, for `--plan` and `--why` (wiki Architecture §1, *Lifecycle of an invocation*).

        Sources are evaluated while the graph is built, so that the number of runs is known. A source that
        fails is reported. Without `--keep-going` there is no plan. With it, the plan shows the source as failed
        and what depends on it as not run, and `outcome.failed` is set. Every other run is decided by the
        function execution uses, from the same records (wiki Architecture §5, *One decision function*).

        Args:
            full: Name every difference between a run's inputs and the earlier run's, instead of the first few.

        Returns:
            One row for each task, or None when a source failed and there is no plan to show.

        Raises:
            UsageError: A value or name no task takes, or a key that can't be built.
            CheckError: The graph has a structural error or conflicting writes and reads.
        """
        with self._workspace() as workspace:
            zestfiles = self.load()
            runner = Runner(zestfiles, self.args, self.console, workspace, self.outcome)
            built = self._build_unless_failed(zestfiles, runner)
            if built is None:
                return None
            forecasts = runner.forecast(built)
            limit = None if full else planning.SUMMARY_CHANGES
            return planning.plan_rows(zestfiles, built.graph, built.evaluation, forecasts, limit)

    def start(self, workspace: Workspace) -> LocalExecutor:
        """Create `.zest/` and start the first worker.

        The worker's start-up then overlaps loading the Zestfiles and expanding the graph (wiki Architecture §1,
        *Lifecycle of an invocation*).

        Args:
            workspace: The project's workspace.

        Returns:
            The workspace's executor.
        """
        return workspace.executor

    def load(self) -> Zestfiles:
        """Execute the Zestfiles the command needs and collect their declarations.

        Returns:
            The loaded Zestfiles.

        Raises:
            UsageError: A Zestfile can't be loaded or lowered, or a `path:task` names no Zestfile.
        """
        return loading.load(self.project, self.args, self.settings)

    def build(self, zestfiles: Zestfiles, runner: Runner) -> Built:
        """Expand the requested tasks into a graph, evaluating the sources that need no task, and check it.

        Args:
            zestfiles: The loaded Zestfiles.
            runner: Evaluates the sources.

        Returns:
            The graph. After a failed source, without `--keep-going`, `outcome.failed` is set and the graph has
            passed the access check but not the structural check.

        Raises:
            RunFailed: A source that a sweep needs fails.
            UsageError: A value or name that no task takes.
            CheckError: A structural error in the graph, a failed output or read check, or a run that uses more of
                a resource than a pool or every executor can give.
        """
        offers = [Offer(LocalExecutor.name, runner.workspace.capacity)]
        return graphing.expand_graph(
            zestfiles, self.args, self.console, self.outcome, Evaluate.ALL, lambda: runner, offers
        )

    def _build_unless_failed(self, zestfiles: Zestfiles, runner: Runner) -> Built | None:
        """Build the graph, and report whether the invocation can go on.

        Args:
            zestfiles: The loaded Zestfiles.
            runner: Evaluates the sources.

        Returns:
            The built graph, or None when a source that a sweep needs failed, or a source failed and
            `--keep-going` isn't given.
        """
        try:
            built = self.build(zestfiles, runner)
        except RunFailed:
            return None
        if self.outcome.failed and not self.args.flag("keep_going"):
            return None
        return built

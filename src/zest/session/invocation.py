"""One invocation of a command that runs tasks or plans them: the lifecycle, one step at a time (wiki
Architecture §1, *Lifecycle of an invocation*).

Each step is a method that returns what the next step needs: the project's workspace, the loaded Zestfiles, the
checked graph and the exit code. The work of a step is done by the module that owns it: `loading`, `graphing`,
`planning`, `running` and `workspace`. This module imports the executor and the state layer, so commands that
answer after loading and need neither (the task list, `--help`, `--where`, completion) use `loading`,
`graphing` and `fastpath` instead.
"""

from zest.core.errors import RunFailed
from zest.exec.executors.local import LocalExecutor
from zest.session import graphing, loading, planning
from zest.session.graphing import Built, Evaluate, Outcome
from zest.session.loading import Project, Zestfiles
from zest.session.planning import PlanRow
from zest.session.ports import CommandLine, Terminal
from zest.session.running import Runner
from zest.session.workspace import Workspace


class Invocation:
    """The lifecycle of one command in a located project."""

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
        self.outcome = Outcome()
        """Whether a task or source has failed, which decides the exit code."""

    def run(self) -> int:
        """Run the tasks the command line names (lifecycle steps 3 to 9).

        Returns:
            0 when everything succeeded, `RunFailed.exit_code` when a task or source failed.

        Raises:
            UsageError: A value or name no task takes, or a check that fails before anything runs.
            CheckError: The graph has a structural error or conflicting writes and reads.
        """
        with Workspace(self.project.root) as workspace:
            self.start(workspace)
            zestfiles = self.load()
            runner = Runner(zestfiles, self.args, self.console, workspace, self.outcome)
            try:
                built = self.build(zestfiles, runner)
            except RunFailed:
                return RunFailed.exit_code
            if self.outcome.failed and not self.args.flag("keep_going"):
                return RunFailed.exit_code
            return runner.execute(built)

    def plan(self) -> list[PlanRow] | None:
        """What a run would do, for `--plan` (lifecycle step 8).

        Sources are evaluated while the graph is built, so that the number of runs is known. A source that
        fails is reported. Without `--keep-going` there is no plan. With it, the plan shows the source as failed
        and what depends on it as not run, and `outcome.failed` is set.

        Returns:
            One row for each task, or None when a source failed and there is no plan to show.
        """
        with Workspace(self.project.root) as workspace:
            zestfiles = self.load()
            runner = Runner(zestfiles, self.args, self.console, workspace, self.outcome)
            try:
                built = self.build(zestfiles, runner)
            except RunFailed:
                return None
            if self.outcome.failed and not self.args.flag("keep_going"):
                return None
            return planning.plan_rows(zestfiles, built.graph, built.evaluation)

    def start(self, workspace: Workspace) -> LocalExecutor:
        """Create `.zest/` and start the first worker, so that its start-up overlaps loading (lifecycle step 3).

        Args:
            workspace: The project's workspace.

        Returns:
            The workspace's executor.
        """
        return workspace.executor

    def load(self) -> Zestfiles:
        """Execute the Zestfiles the command needs and collect their declarations (lifecycle step 3)."""
        return loading.load(self.project, self.args)

    def build(self, zestfiles: Zestfiles, runner: Runner) -> Built:
        """Expand the requested tasks into a checked graph, evaluating the sources that need no task
        (lifecycle steps 5 to 7).

        Args:
            zestfiles: The loaded Zestfiles.
            runner: Evaluates the sources.

        Returns:
            The graph. Without `--keep-going` and after a failed source, the graph is unchecked, and
            `outcome.failed` is set.

        Raises:
            RunFailed: A source that a sweep needs fails.
            UsageError: A value or name that no task takes.
            CheckError: A structural error in the graph, or a failed output or read check.
        """
        return graphing.expand_graph(zestfiles, self.args, self.console, self.outcome, Evaluate.ALL, lambda: runner)

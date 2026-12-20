"""Works out what each run uses: the amount of each resource, and the limits of the pools it draws from.

The amounts of a task are declared with `@uses`. A run's amounts can depend on its parameters, so they are worked
out per run, once the graph is expanded (wiki Architecture §4, *Checks before anything runs*, and §7, *Scheduler*).
"""

import os
from collections.abc import Sequence

from zest.core.errors import CallbackError, UsageError
from zest.core.graph import Graph
from zest.core.ir import RunId
from zest.core.resources import CPUS, DEFAULT_CPUS, Capacity, Demand, Offer, Unmet, exceeds_executors, exceeds_pool
from zest.frontend.settings import Settings
from zest.session.loading import Zestfiles
from zest.session.ports import CommandLine


class Demands:
    """The demand of each run of a graph, worked out on first use and remembered."""

    def __init__(self, zestfiles: Zestfiles, graph: Graph) -> None:
        """Prepare to work out demands.

        Args:
            zestfiles: The loaded Zestfiles, which hold the `@uses` declarations, the callbacks that evaluate
                them and the pool limits.
            graph: The graph; runs that fan-outs add later are included.
        """
        self.zestfiles = zestfiles
        self.graph = graph
        self._found: dict[RunId, Demand] = {}

    def of(self, run_id: RunId) -> Demand:
        """Find what a run uses.

        Args:
            run_id: The run.

        Returns:
            The amount of each resource, with `cpus` as the task gives it or one CPU, and the limit of each
            pool the run draws from.

        Raises:
            UsageError: A function that gives an amount fails or doesn't return a whole number.
        """
        if run_id not in self._found:
            self._found[run_id] = self._work_out(run_id)
        return self._found[run_id]

    def unmet(self, run_ids: Sequence[RunId], offers: Sequence[Offer]) -> list[tuple[RunId, Unmet]]:
        """Find the runs that use more of a resource than a pool or every executor can give.

        A run that uses more CPUs than an executor has isn't one of them: it runs alone on that executor.

        Args:
            run_ids: The runs to check.
            offers: What each executor in use can give.

        Returns:
            Each such run with the first resource it can't have.

        Raises:
            UsageError: A function that gives an amount fails or doesn't return a whole number.
        """
        found = []
        for run_id in run_ids:
            demand = self.of(run_id)
            problem = exceeds_pool(demand) or exceeds_executors(demand, offers)
            if problem is not None:
                found.append((run_id, problem))
        return found

    def _work_out(self, run_id: RunId) -> Demand:
        """Evaluate the amounts of a run.

        Args:
            run_id: The run.

        Returns:
            Its demand.

        Raises:
            UsageError: A function that gives an amount fails or doesn't return a whole number.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        values = dict(run.assignment)
        amounts: dict[str, int] = {CPUS: DEFAULT_CPUS}
        for use in spec.uses:
            if use.callback is None:
                amounts[use.name] = use.amount
                continue
            got = self.zestfiles.callbacks.amount(use.callback, tuple((a, values[a]) for a in use.args if a in values))
            if isinstance(got, CallbackError):
                raise UsageError(f"`{spec.name}` can't work out how much `{use.name}` it uses: {got.message}")
            amounts[use.name] = got
        pools = self.zestfiles.pools.limits_for(spec.locator.zestfile, amounts)
        return Demand(amounts, pools)


def describe(unmet: Unmet, name: str) -> str:
    """Word the error for a run that uses more of a resource than anything can give.

    Args:
        unmet: The resource and what limits it.
        name: The run, as an error message shows it.

    Returns:
        The message, which says what to change.
    """
    if unmet.holder == "pool":
        return (
            f"{name} uses {unmet.amount} of `{unmet.resource}`, but its pool allows {unmet.limit}\n"
            f"use at most {unmet.limit} of `{unmet.resource}` in `@uses`, or raise the pool in `pools(...)`"
        )
    return (
        f"{name} uses {unmet.amount} of `{unmet.resource}`, but no executor in use has more than {unmet.limit} "
        f"(`{unmet.holder}`)\nuse less of `{unmet.resource}` in `@uses`, or raise the limit of the executor "
        "(`local-resources` for this machine)"
    )


def local_capacity(args: CommandLine, root: str) -> Capacity:
    """Work out what the local machine can give: its CPUs and the `local-resources` setting.

    Args:
        args: The parsed command line, whose `-j` sets the CPUs.
        root: The project root, where the settings files are.

    Returns:
        The capacity of the local executor. It takes at most as many runs at once as it has CPUs, so a run that
        uses no CPUs still counts as a job.

    Raises:
        UsageError: A setting has the wrong form.
    """
    jobs = args.value("jobs")
    settings = Settings(root, {} if jobs is None else {"cpus": jobs}, os.environ)
    cpus = settings.cpus()
    return Capacity({**settings.local_resources(), CPUS: cpus}, max_jobs=cpus)

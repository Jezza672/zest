"""Works out what each run uses: the amount of each resource, and the limits of the pools it draws from.

The amounts of a task are declared with `@uses`. A run's amounts can depend on its parameters, so they are worked
out per run, once the graph is expanded (wiki Architecture §4, *Checks before anything runs*, and §7, *Scheduler*).
"""

from collections.abc import Sequence
from functools import cached_property

from zest.core.errors import CallbackError, UsageError
from zest.core.graph import Graph
from zest.core.ir import Flag, Role, RunId
from zest.core.resources import (
    CPUS,
    DEFAULT_CPUS,
    Capacity,
    Demand,
    Offer,
    Unfilled,
    Unmet,
    exceeds_executors,
    exceeds_pool,
    unfilled_placeholder,
)
from zest.frontend.settings import Settings
from zest.session.loading import Zestfiles
from zest.session.placement import Placement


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

    @cached_property
    def placement(self) -> Placement:
        """Which executors each run may go to, worked out when the first demand is asked for.

        Returns:
            The placement.

        Raises:
            UsageError: A setting has the wrong form, or the `executor` setting names an executor that isn't
                declared.
        """
        return placement_of(self.zestfiles)

    def of(self, run_id: RunId) -> Demand:
        """Find what a run uses.

        Args:
            run_id: The run.

        Returns:
            The amount of each resource, with `cpus` as the task gives it or one CPU, the limit of each
            pool the run draws from, and the executors the run may go to.

        Raises:
            UsageError: A function that gives an amount fails or doesn't return a whole number, or the task's
                `@runs_on` names an executor that no Zestfile declares.
            CheckError: A required task has none of its executors in use.
        """
        if run_id not in self._found:
            self._found[run_id] = self._work_out(run_id)
        return self._found[run_id]

    def interactive(self, run_id: RunId) -> bool:
        """Say whether a run is interactive.

        Args:
            run_id: The run.

        Returns:
            True when its task is `@interactive`, or an `Interactive` parameter of the run is true.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        if spec.flags & Flag.INTERACTIVE:
            return True
        shown = {name: encoded.text for name, encoded in run.own}
        return any(slot.role == Role.INTERACTIVE and shown.get(slot.name) == "true" for slot in spec.params)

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

    def unfilled(self, run_ids: Sequence[RunId], offers: Sequence[Offer]) -> list[tuple[RunId, Unfilled]]:
        """Find the runs whose executors have a template placeholder that the run has no amount for.

        Args:
            run_ids: The runs to check.
            offers: What each executor in use can give, with the placeholders of its templates.

        Returns:
            Each such run with the first placeholder it has no amount for.

        Raises:
            UsageError: A function that gives an amount fails or doesn't return a whole number.
        """
        found = []
        for run_id in run_ids:
            problem = unfilled_placeholder(self.of(run_id), offers)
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
        return Demand(amounts, pools, self.placement.names_for(spec, self.interactive(run_id)))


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


def describe_unfilled(unfilled: Unfilled, name: str) -> str:
    """Word the error for a run whose executor's template has a placeholder the run has no amount for.

    Args:
        unfilled: The executor and the placeholder.
        name: The run, as an error message shows it.

    Returns:
        The message, which says what to change.
    """
    return (
        f"{name} can go to `{unfilled.executor}`, whose command template has the placeholder "
        f"`{{{unfilled.resource}}}`, but the task doesn't use `{unfilled.resource}`\n"
        f"add `@uses({unfilled.resource}=...)` to the task, or take the placeholder out of the template"
    )


def local_capacity(settings: Settings) -> Capacity:
    """Work out what the local machine can give: its CPUs and the `local-resources` setting.

    Args:
        settings: The invocation's settings, with `-j` among its flags.

    Returns:
        The capacity of the local executor. It takes at most as many runs at once as it has CPUs, so a run that
        uses no CPUs still counts as a job.

    Raises:
        UsageError: A setting has the wrong form.
    """
    cpus = settings.cpus()
    return Capacity({**settings.local_resources(), CPUS: cpus}, max_jobs=cpus)


def placement_of(zestfiles: Zestfiles) -> Placement:
    """Gather the executors of an invocation and its choice of them.

    Args:
        zestfiles: The loaded Zestfiles, which declare the executors and hold the settings.

    Returns:
        The placement.

    Raises:
        UsageError: A setting has the wrong form, or the `executor` setting names an executor that isn't declared.
    """
    settings = zestfiles.settings
    return Placement(zestfiles.executors, local_capacity(settings), settings.executor())

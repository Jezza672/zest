"""What runs use and what executors and pools can give (wiki Architecture §4, *Checks before anything runs*, and §7).

A run's `Demand` is the amount of each resource it uses and the limit of each pool it draws from. An executor's
`Capacity` is what it can give. The scheduler places runs with these (`zest.exec.resources`), and the checks before
anything runs use them to find a run that no executor or pool could ever take.
"""

from collections.abc import Mapping, Sequence
from typing import NamedTuple

LOCAL_EXECUTOR = "local"
"""The name of the executor that runs work on this machine."""

CPUS = "cpus"
"""The one resource name that means something to Zest: the CPU budget of local work."""

DEFAULT_CPUS = 1
"""The CPUs a run uses when its task doesn't say."""


class Capacity(NamedTuple):
    """What an executor can give at once."""

    limits: Mapping[str, int]
    """The amount of each resource the executor has. A resource that isn't listed is unlimited on it."""
    max_jobs: int | None = None
    """The most runs the executor takes at once; None for no limit of its own."""


class Offer(NamedTuple):
    """What one executor in use can give."""

    executor: str
    """The executor's name."""
    capacity: Capacity


class Demand(NamedTuple):
    """What a run uses."""

    amounts: Mapping[str, int]
    """The amount of each resource the run uses, `cpus` included."""
    pools: Mapping[str, int]
    """For each resource of `amounts` that is a pool of the run's Zestfile, the pool's limit."""

    @property
    def cpus(self) -> int:
        """The CPUs the run uses."""
        return self.amounts[CPUS]


class PoolLimits:
    """The limits of the pools that Zestfiles declare with `pools(...)`.

    A pool's limit applies to the tasks of the Zestfile that declares it. A Zestfile that uses a pool without
    declaring it takes the limit from the Zestfile that includes it, or from the one that includes that one.
    """

    def __init__(self, declared: Mapping[str, Mapping[str, int]], included_by: Mapping[str, str]) -> None:
        """Gather what Zestfiles declare.

        Args:
            declared: The pools each Zestfile declares, by Zestfile path and then pool name.
            included_by: The Zestfile that includes each included Zestfile, by path.
        """
        self._declared = declared
        self._included_by = included_by

    def limit(self, zestfile: str, name: str) -> int | None:
        """Find the limit of a pool for the tasks of a Zestfile.

        Args:
            zestfile: The path of the Zestfile that owns the task.
            name: The resource's name.

        Returns:
            The limit from the nearest Zestfile that declares the pool, going from `zestfile` out through the
            Zestfiles that include it; None when none of them declares it, which means `name` isn't a pool there.
        """
        current: str | None = zestfile
        while current is not None:
            found = self._declared.get(current, {}).get(name)
            if found is not None:
                return found
            current = self._included_by.get(current)
        return None

    def limits_for(self, zestfile: str, amounts: Mapping[str, int]) -> dict[str, int]:
        """Find the pools a task draws from.

        Args:
            zestfile: The path of the Zestfile that owns the task.
            amounts: The resources the task uses.

        Returns:
            The limit of each resource in `amounts` that is a pool for `zestfile`.
        """
        limits = {}
        for name in amounts:
            limit = self.limit(zestfile, name)
            if limit is not None:
                limits[name] = limit
        return limits


class Unmet(NamedTuple):
    """A resource that a run needs more of than anything can give."""

    resource: str
    amount: int
    """What the run uses."""
    limit: int
    """The most that is available: an executor's amount, or the pool's limit."""
    holder: str
    """What has the limit: an executor's name, or `pool`."""


def exceeds_pool(demand: Demand) -> Unmet | None:
    """Find a pool that a run uses more of than its limit.

    Args:
        demand: What the run uses.

    Returns:
        The first such resource; None when every pool the run draws from can hold it.
    """
    for name, limit in demand.pools.items():
        if demand.amounts[name] > limit:
            return Unmet(name, demand.amounts[name], limit, "pool")
    return None


def exceeds_executors(demand: Demand, offers: Sequence[Offer]) -> Unmet | None:
    """Find a resource, other than CPUs, that no executor has enough of.

    A run that needs more CPUs than an executor has isn't refused: it runs alone on the first executor.

    Args:
        demand: What the run uses.
        offers: What each executor in use can give.

    Returns:
        The first resource that every executor limits below the amount; None when some executor can give each
        resource, or `offers` is empty.
    """
    if not offers:
        return None
    for name, amount in demand.amounts.items():
        if name == CPUS:
            continue
        limits = [(o.executor, o.capacity.limits[name]) for o in offers if name in o.capacity.limits]
        if len(limits) == len(offers) and all(amount > limit for _, limit in limits):
            who, limit = max(limits, key=lambda item: item[1])
            return Unmet(name, amount, limit, who)
    return None

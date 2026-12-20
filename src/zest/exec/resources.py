"""Counts what running work uses, and says where a run may start (wiki Architecture §7, *Scheduler*).

A `Budget` holds the capacity of each executor in use, the amounts running work uses on each, and the amounts
drawn from each pool across the invocation. The scheduler asks it where a run fits and tells it when a run starts and
ends.

A run goes to the first of its candidate executors (all of them unless the caller names some) with room for its amounts
and under its `max_jobs`. A run that uses more CPUs than every candidate has runs alone on the first: it waits until
nothing else runs there, and it is charged all of that executor's CPUs, so nothing else starts beside it. A pool only
admits a run when the amount in use after it starts stays within the pool's limit, whichever executor the run is on.
A run that needs the user's terminal waits while another such run has it.
"""

from collections.abc import Mapping, Sequence
from typing import NamedTuple

from zest.core.resources import CPUS, Capacity, Demand


class Charge(NamedTuple):
    """What a started run takes, which `Budget.give_back` returns when the run ends."""

    executor: int
    """The index of the executor the run is on."""
    amounts: Mapping[str, int]
    """What the run takes of the executor's resources. A run that uses more CPUs than the executor has takes all
    of them."""
    pools: Mapping[str, int]
    """What the run takes of each pool."""
    terminal: bool = False
    """Whether the run holds the user's terminal."""


class Budget:
    """The room left on each executor and in each pool."""

    def __init__(self, capacities: Sequence[Capacity]) -> None:
        """Start with nothing running.

        Args:
            capacities: What each executor can give, in the order runs are tried on them. At least one.
        """
        assert capacities, "a budget needs at least one executor"
        self._capacities = capacities
        self._used: list[dict[str, int]] = [{} for _ in capacities]
        self._running = [0 for _ in capacities]
        self._pool_used: dict[str, int] = {}
        self._terminal_held = False

    def too_large(self, demand: Demand, candidates: Sequence[int] | None = None) -> bool:
        """Say whether a run uses more CPUs than every executor it may go to has.

        Args:
            demand: What the run uses.
            candidates: The indexes of the executors the run may go to, in order of preference. All of them when
                None.

        Returns:
            True when each of the executors limits CPUs and all of them to less than `demand` uses.
        """
        return all(
            CPUS in self._capacities[i].limits and demand.cpus > self._capacities[i].limits[CPUS]
            for i in self._range(candidates)
        )

    def place(self, demand: Demand, large_waiting: bool = False, candidates: Sequence[int] | None = None) -> int | None:
        """Find the executor a run can start on now.

        Args:
            demand: What the run uses.
            large_waiting: Whether a run that is too large for its executors is waiting to start on the first of
                `candidates`. That executor then takes no other run, so that it empties and the large run can
                start.
            candidates: The indexes of the executors the run may go to, in order of preference. All of them when
                None.

        Returns:
            The index of the first executor with room; None when the run has to wait. A run that is too large
            for every executor has room on the first one only when nothing runs there.
        """
        if not self._pools_fit(demand) or (demand.terminal and self._terminal_held):
            return None
        order = self._range(candidates)
        if self.too_large(demand, candidates):
            return order[0] if self._running[order[0]] == 0 else None
        for position, index in enumerate(order):
            if position == 0 and large_waiting:
                continue
            if self._fits(index, demand.amounts):
                return index
        return None

    def take(self, index: int, demand: Demand) -> Charge:
        """Count a run that starts on an executor.

        Args:
            index: The executor's index, from `place`.
            demand: What the run uses.

        Returns:
            What the run takes, to give back when it ends.
        """
        limits = self._capacities[index].limits
        taken = {
            name: min(amount, limits[name]) if name == CPUS and name in limits else amount
            for name, amount in demand.amounts.items()
        }
        pools = {name: demand.amounts[name] for name in demand.pools}
        for name, amount in taken.items():
            self._used[index][name] = self._used[index].get(name, 0) + amount
        for name, amount in pools.items():
            self._pool_used[name] = self._pool_used.get(name, 0) + amount
        self._running[index] += 1
        self._terminal_held = self._terminal_held or demand.terminal
        return Charge(index, taken, pools, demand.terminal)

    def give_back(self, charge: Charge) -> None:
        """Count a run that has ended.

        Args:
            charge: What `take` returned for the run.
        """
        for name, amount in charge.amounts.items():
            self._used[charge.executor][name] -= amount
        for name, amount in charge.pools.items():
            self._pool_used[name] -= amount
        self._running[charge.executor] -= 1
        if charge.terminal:
            self._terminal_held = False

    def _range(self, candidates: Sequence[int] | None) -> Sequence[int]:
        """Say which executors a run may go to.

        Args:
            candidates: The indexes the caller names, or None for every executor.

        Returns:
            The indexes, in order of preference.
        """
        return range(len(self._capacities)) if candidates is None else candidates

    def _fits(self, index: int, amounts: Mapping[str, int]) -> bool:
        """Say whether amounts fit in what is left on an executor, and the executor is under its `max_jobs`.

        Args:
            index: The executor's index.
            amounts: What the run uses.

        Returns:
            True when the run fits.
        """
        capacity = self._capacities[index]
        if capacity.max_jobs is not None and self._running[index] >= capacity.max_jobs:
            return False
        used = self._used[index]
        return all(
            name not in capacity.limits or used.get(name, 0) + amount <= capacity.limits[name]
            for name, amount in amounts.items()
        )

    def _pools_fit(self, demand: Demand) -> bool:
        """Say whether the pools a run draws from have room for it.

        Args:
            demand: What the run uses.

        Returns:
            True when each pool stays within its limit with the run counted.
        """
        return all(self._pool_used.get(name, 0) + demand.amounts[name] <= limit for name, limit in demand.pools.items())

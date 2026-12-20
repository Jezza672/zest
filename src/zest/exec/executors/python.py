"""Run tasks through a Python executor that the user wrote.

The executor's `submit`, `submit_interactive`, `cancel` and `close` are called from one thread, and `wait` is
called from one thread for each job (J41). The one thread is the one that calls this executor's `start`, `cancel`
and `close`, which is the scheduler's.
"""

import sys
import threading
from collections.abc import Mapping
from typing import Any

from zest.core.resources import Capacity
from zest.exec.executors.farm import FarmExecutor, FarmHandle
from zest.state.layout import Layout


class PythonExecutor(FarmExecutor):
    """Runs work items as the jobs that an executor object from a Zestfile starts."""

    def __init__(
        self,
        name: str,
        farm: Any,  # noqa: ANN401 -- the object a Zestfile gave to `executor`
        capacity: Capacity,
        layout: Layout,
        invocation: str,
        root: str,
        python: str | None = None,
    ) -> None:
        """Prepare the executor without submitting a job.

        Args:
            name: The executor's name, as shown to the user.
            farm: The user's object. Its `submit(command, resources)` returns an object with `wait()` and
                `cancel()`. It may also have `submit_interactive(command, resources)` and `close()`.
            capacity: What the executor can give.
            layout: The `.zest/` layout, which gives the run directory for specs and results.
            invocation: The id of the invocation, which names the run directory.
            root: The project root.
            python: The interpreter that runs jobs. The one running Zest when omitted.
        """
        super().__init__(name, capacity, layout, invocation, root, python)
        self.farm = farm
        self._jobs: dict[int, Any] = {}

    def _launch(self, handle: FarmHandle, amounts: Mapping[str, int]) -> None:
        """Call the user's `submit`, or `submit_interactive` for an interactive item, and start waiting for the job.

        Args:
            handle: The job to start.
            amounts: The amount of each resource the item uses, which `submit` receives as its resources.
        """
        interactive = getattr(self.farm, "submit_interactive", None) if handle.item.interactive else None
        submit = interactive if callable(interactive) else self.farm.submit
        try:
            job = submit(list(handle.job.command), dict(amounts))
        except Exception as e:  # noqa: BLE001 -- the user's `submit` may fail with anything
            self._ended(handle, None, f"`submit` of `{self.name}` raised {type(e).__name__}: {e}")
            return
        self._jobs[handle.id] = job
        threading.Thread(target=self._wait, args=(handle, job), name=f"zest-wait-{handle.id}", daemon=True).start()

    def _wait(self, handle: FarmHandle, job: Any) -> None:  # noqa: ANN401 -- the object `submit` returned
        """Call the job's `wait` and report the job's end. Runs on a thread of its own.

        Args:
            handle: The job.
            job: The object `submit` returned.
        """
        status, detail = None, ""
        try:
            status = job.wait()
        except Exception as e:  # noqa: BLE001 -- the user's `wait` may fail with anything
            detail = f"`wait` of a job of `{self.name}` raised {type(e).__name__}: {e}"
        self._jobs.pop(handle.id, None)
        self._ended(handle, status if isinstance(status, int) else None, detail)

    def _stop(self, handle: FarmHandle) -> None:
        """Call the job's `cancel`, which may run while its `wait` is blocked on another thread.

        Args:
            handle: The job to stop.
        """
        job = self._jobs.pop(handle.id, None)
        if job is None:
            return
        try:
            job.cancel()
        except Exception as e:  # noqa: BLE001 -- the user's `cancel` may fail with anything, and the others still need to stop
            print(f"warning: `cancel` of a job of `{self.name}` raised {type(e).__name__}: {e}", file=sys.stderr)

    def close(self) -> None:
        """Call the user's `close`, when the object has one, and warn when it raises."""
        close = getattr(self.farm, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception as e:  # noqa: BLE001 -- the user's `close` may fail with anything, and cleanup goes on
            print(f"warning: `close` of `{self.name}` raised {type(e).__name__}: {e}", file=sys.stderr)

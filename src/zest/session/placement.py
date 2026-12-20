"""Decides which executors a run may go to (wiki Architecture §7, *Scheduler* and *Executors*, and §4).

A task runs on `local` unless `@runs_on` names other executors. The `executor` setting (`--on`) replaces the executors of
every task that isn't `required=True`, and a required task runs only on the executors of its `@runs_on` that the
setting includes. The setting `all` stands for `local` and then every declared executor, in the order of
declaration. Sources always run on `local`.
"""

import difflib
from collections.abc import Mapping

from zest.core import ir
from zest.core.errors import CheckError, UsageError
from zest.core.resources import ALL_EXECUTORS, CPUS, LOCAL_EXECUTOR, Capacity, Offer, template_fields
from zest.frontend.declarations import ExecutorDecl
from zest.frontend.settings import Settings


class Placement:
    """The executors of an invocation, and which of them each task may use."""

    def __init__(self, executors: Mapping[str, ExecutorDecl], local: Capacity, chosen: tuple[str, ...] | None) -> None:
        """Gather the executors and the invocation's choice of them.

        Args:
            executors: The declared executors by name, in the order they were declared.
            local: What the local machine can give.
            chosen: The `executor` setting as a list of names; None to leave each task to its own executors.

        Raises:
            UsageError: The setting names an executor that no Zestfile declares.
        """
        self.executors = executors
        self.local = local
        self.chosen = None if chosen is None else self._expand(chosen)

    def offers(self) -> list[Offer]:
        """List what each executor can give, with the placeholders its command templates use.

        Returns:
            The offer of `local`, then one for each declared executor.

        Raises:
            UsageError: A command template isn't valid.
        """
        offers = [Offer(LOCAL_EXECUTOR, self.local)]
        for name, decl in self.executors.items():
            offers.append(Offer(name, capacity_of(decl), _placeholders(decl)))
        return offers

    def names_for(self, spec: ir.TaskSpec, interactive: bool) -> tuple[str, ...]:
        """Find the executors a run of a task may go to, in order of preference.

        Args:
            spec: The task.
            interactive: Whether the run is interactive. It then goes only to executors that can run an
                interactive task; when there is none, a task that isn't `required=True` runs locally.

        Returns:
            The names of the executors.

        Raises:
            UsageError: The task's `@runs_on` names an executor that no Zestfile declares.
            CheckError: A `required=True` task has none of its executors in use, or is interactive and none of its
                executors can run an interactive task.
        """
        if spec.kind == ir.Kind.SOURCE:
            return (LOCAL_EXECUTOR,)
        own = spec.runs_on or (LOCAL_EXECUTOR,)
        required = bool(spec.flags & ir.Flag.REQUIRED)
        if self.chosen is None or required:
            for name in own:
                self._check_known(name, f"`{spec.name}` runs on `{name}`")
        if self.chosen is None:
            names = own
        elif required:
            names = tuple(n for n in own if n in self.chosen)
            if not names:
                raise CheckError(
                    f"`{spec.name}` runs only on {_listed(own)}, and none of them is in use\n"
                    f"add one to the `executor` setting (`--on`), such as `--on={','.join((*self.chosen, own[0]))}`"
                )
        else:
            names = self.chosen
        if not interactive:
            return names
        capable = tuple(n for n in names if n == LOCAL_EXECUTOR or self.executors[n].has_interactive)
        if capable:
            return capable
        if required:
            raise CheckError(
                f"`{spec.name}` is interactive and runs only on {_listed(names)}, which have no interactive command\n"
                "give the executor an `interactive=` template or `submit_interactive`, or let the task run on `local`"
            )
        return (LOCAL_EXECUTOR,)

    def _expand(self, chosen: tuple[str, ...]) -> tuple[str, ...]:
        """Turn the names of the setting into the executors they stand for.

        Args:
            chosen: The names, which may include `all`.

        Returns:
            The executors in order of preference, each once.

        Raises:
            UsageError: A name isn't an executor.
        """
        names: dict[str, None] = {}
        for name in chosen:
            if name == ALL_EXECUTORS:
                names.update(dict.fromkeys((LOCAL_EXECUTOR, *self.executors)))
                continue
            self._check_known(name, f"the executor setting (`--on`) names `{name}`")
            names[name] = None
        return tuple(names)

    def _check_known(self, name: str, subject: str) -> None:
        """Check that an executor exists.

        Args:
            name: The executor's name.
            subject: What refers to the executor, worded for the error message.

        Raises:
            UsageError: No Zestfile declares an executor called `name`.
        """
        if name == LOCAL_EXECUTOR or name in self.executors:
            return
        close = difflib.get_close_matches(name, [LOCAL_EXECUTOR, *self.executors], n=1)
        hint = f" Did you mean `{close[0]}`?" if close else ""
        known = ", ".join(f"`{n}`" for n in (LOCAL_EXECUTOR, *self.executors))
        raise UsageError(
            f"{subject}, but no Zestfile declares an executor called `{name}`.{hint}\n"
            f"the executors are: {known}; declare one with `executor(...)` in the project's Zestfile"
        )


def capacity_of(decl: ExecutorDecl) -> Capacity:
    """Find what a declared executor can give.

    Args:
        decl: The executor.

    Returns:
        The resources it lists and its `max_jobs`.
    """
    return Capacity(dict(decl.resources), decl.max_jobs)


def _listed(names: tuple[str, ...]) -> str:
    """Write executor names for a message.

    Args:
        names: The names.

    Returns:
        The names in backquotes, separated by commas.
    """
    return ", ".join(f"`{n}`" for n in names)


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


def _placeholders(decl: ExecutorDecl) -> tuple[str, ...]:
    """List the resources the command templates of an executor have placeholders for.

    Args:
        decl: The executor.

    Returns:
        The names in the `submit` and `interactive` templates, `command` left out, each once.

    Raises:
        UsageError: A template isn't valid.
    """
    templates = [t for t in (decl.submit, decl.interactive) if t is not None]
    return tuple(dict.fromkeys(f for t in templates for f in template_fields(t) if f != "command"))

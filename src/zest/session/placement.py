"""Decides which executors a run may go to (wiki Architecture §7, *Scheduler* and *Executors*, and §4).

A task runs on `local` unless `@runs_on` names other executors. The `executor` setting (`--on`) replaces the executors of
every task that isn't `required=True`, and a required task runs only on the executors of its `@runs_on` that the
setting includes. The setting `all` stands for `local` and then every declared executor, in the order of
declaration. Sources always run on `local`.

An executor name means what the nearest Zestfile that declares it says, as `ExecutorScopes` works out for each task.
"""

import difflib
import os
from collections.abc import Iterator, Mapping

from zest.core import ir
from zest.core.errors import CheckError, UsageError
from zest.core.resources import ALL_EXECUTORS, CPUS, LOCAL_EXECUTOR, Capacity, Offer, template_fields
from zest.frontend.declarations import ExecutorDecl
from zest.frontend.settings import Settings


class ExecutorScopes:
    """The executors Zestfiles declare, and which of them a name means in each Zestfile.

    A name is looked up in the Zestfile of the task first, then in the Zestfile that includes that one, then in the
    Zestfile that includes that one, and so on, and last in the Zestfile at the project root. The nearest declaration
    wins, so a Zestfile can declare an executor with the name of one in a Zestfile it includes or that includes it.
    """

    def __init__(
        self, declared: Mapping[str, Mapping[str, ExecutorDecl]], included_by: Mapping[str, str], root: str
    ) -> None:
        """Gather the declarations and give each its own key.

        Args:
            declared: The executors each Zestfile declares, by Zestfile path and then name. The order is the order
                `all` lists them in; the project root's Zestfile is first.
            included_by: The Zestfile that includes each included Zestfile, by path.
            root: The path of the project root's Zestfile, where a name is looked up last. It needn't declare
                anything, and needn't be in `declared`.
        """
        self.root = root
        self._included_by = included_by
        executors: dict[str, ExecutorDecl] = {}
        keys: dict[str, dict[str, str]] = {}
        names: dict[str, None] = {}
        for path, decls in declared.items():
            for name, decl in decls.items():
                names[name] = None
                key = name
                if key in executors:
                    where = os.path.relpath(os.path.dirname(path), os.path.dirname(root))
                    key = f"{name}@{where}"
                executors[key] = decl
                keys.setdefault(path, {})[name] = key
        self.executors = executors
        """Every declared executor by key. The key is the name for the first declaration of a name, and
        `<name>@<directory of the Zestfile, from the project root>` for a later one that declares the same name."""
        self.names = tuple(names)
        """Every name any Zestfile declares, in order of declaration, each once."""
        self._keys = keys

    def key(self, zestfile: str, name: str) -> str | None:
        """Find which executor a name means in a Zestfile.

        Args:
            zestfile: The path of the Zestfile that the task is in.
            name: The executor's name.

        Returns:
            The key of the nearest declaration of `name`; None when no Zestfile that `zestfile` sees declares it.
        """
        for path in self._lookup_path(zestfile):
            key = self._keys.get(path, {}).get(name)
            if key is not None:
                return key
        return None

    def _lookup_path(self, zestfile: str) -> Iterator[str]:
        """List the Zestfiles a name is looked up in, nearest first.

        Args:
            zestfile: The path of the Zestfile that the task is in.

        Yields:
            `zestfile`, the Zestfiles that include it one after another, and then the project root's Zestfile.
        """
        seen: set[str] = set()
        current: str | None = zestfile
        while current is not None and current not in seen:
            seen.add(current)
            yield current
            current = self._included_by.get(current)
        if self.root not in seen:
            yield self.root

    def declared_in(self, name: str) -> list[str]:
        """List the Zestfiles that declare an executor.

        Args:
            name: The executor's name.

        Returns:
            Their paths, in order of declaration.
        """
        return [path for path, keys in self._keys.items() if name in keys]


class Placement:
    """The executors of an invocation, and which of them each task may use."""

    def __init__(self, scopes: ExecutorScopes, local: Capacity, chosen: tuple[str, ...] | None) -> None:
        """Gather the executors and the invocation's choice of them.

        Args:
            scopes: The declared executors and what each name means in each Zestfile.
            local: What the local machine can give.
            chosen: The `executor` setting as a list of names; None to leave each task to its own executors.

        Raises:
            UsageError: The setting names an executor that no Zestfile declares.
        """
        self.scopes = scopes
        self.local = local
        self.chosen = None if chosen is None else self._expand(chosen)

    def offers(self) -> list[Offer]:
        """List what each executor can give, with the placeholders its command templates use.

        Returns:
            The offer of `local`, then one for each declared executor, named by its key.

        Raises:
            UsageError: A command template isn't valid.
        """
        offers = [Offer(LOCAL_EXECUTOR, self.local)]
        for key, decl in self.scopes.executors.items():
            offers.append(Offer(key, capacity_of(decl), _placeholders(decl)))
        return offers

    def names_for(self, spec: ir.TaskSpec, interactive: bool) -> tuple[str, ...]:
        """Find the executors a run of a task may go to, in order of preference.

        An executor name means the declaration that the task's Zestfile sees first (`ExecutorScopes`).

        Args:
            spec: The task.
            interactive: Whether the run is interactive. It then goes only to executors that can run an
                interactive task; when there is none, a task that isn't `required=True` runs locally.

        Returns:
            The keys of the executors, which are their names unless Zestfiles declare one name more than once.

        Raises:
            UsageError: The task's `@runs_on` names an executor that its Zestfile doesn't see.
            CheckError: A `required=True` task has none of its executors in use, a task has none of the executors
                the setting names in its Zestfile, or a `required=True` task is interactive and none of its
                executors can run an interactive task.
        """
        if spec.kind == ir.Kind.SOURCE:
            return (LOCAL_EXECUTOR,)
        zestfile = spec.locator.zestfile
        own = spec.runs_on or (LOCAL_EXECUTOR,)
        required = bool(spec.flags & ir.Flag.REQUIRED)
        if self.chosen is None or required:
            for name in own:
                self._check_seen(name, zestfile, f"`{spec.name}` runs on `{name}`")
        if self.chosen is None:
            wanted = own
        elif required:
            wanted = tuple(n for n in own if n in self.chosen)
            if not wanted:
                raise CheckError(
                    f"`{spec.name}` runs only on {_listed(own)}, and none of them is in use\n"
                    f"add one to the `executor` setting (`--on`), such as `--on={','.join((*self.chosen, own[0]))}`"
                )
        else:
            wanted = tuple(n for n in self.chosen if n == LOCAL_EXECUTOR or self.scopes.key(zestfile, n) is not None)
            if not wanted:
                raise CheckError(
                    f"`{spec.name}` can't use any of the executors in the `executor` setting (`--on`): "
                    f"{_listed(self.chosen)}, and its Zestfile doesn't see them\n"
                    "add `local` or an executor that its Zestfile declares or inherits, to the setting"
                )
        names = tuple(self._key(zestfile, n) for n in wanted)
        if not interactive:
            return names
        capable = tuple(n for n in names if n == LOCAL_EXECUTOR or self.scopes.executors[n].has_interactive)
        if capable:
            return capable
        if required:
            raise CheckError(
                f"`{spec.name}` is interactive and runs only on {_listed(wanted)}, which have no interactive command\n"
                "give the executor an `interactive=` template or `submit_interactive`, or let the task run on `local`"
            )
        return (LOCAL_EXECUTOR,)

    def _key(self, zestfile: str, name: str) -> str:
        """Find the key of the executor a name means in a Zestfile.

        Args:
            zestfile: The path of the Zestfile that the task is in.
            name: The executor's name, which `local` or a name the Zestfile sees.

        Returns:
            `local`, or the executor's key.
        """
        if name == LOCAL_EXECUTOR:
            return name
        key = self.scopes.key(zestfile, name)
        assert key is not None  # `names_for` has checked that the Zestfile sees the name
        return key

    def _expand(self, chosen: tuple[str, ...]) -> tuple[str, ...]:
        """Turn the names of the setting into the executors they stand for.

        Args:
            chosen: The names, which may include `all`.

        Returns:
            The names in order of preference, each once, with `all` replaced by `local` and every declared name.

        Raises:
            UsageError: A name isn't an executor that some Zestfile declares.
        """
        names: dict[str, None] = {}
        for name in chosen:
            if name == ALL_EXECUTORS:
                names.update(dict.fromkeys((LOCAL_EXECUTOR, *self.scopes.names)))
                continue
            self._check_declared(name, f"the executor setting (`--on`) names `{name}`")
            names[name] = None
        return tuple(names)

    def _check_declared(self, name: str, subject: str) -> None:
        """Check that some Zestfile declares an executor.

        Args:
            name: The executor's name.
            subject: What refers to the executor, worded for the error message.

        Raises:
            UsageError: No Zestfile declares an executor called `name`.
        """
        if name == LOCAL_EXECUTOR or name in self.scopes.names:
            return
        close = difflib.get_close_matches(name, [LOCAL_EXECUTOR, *self.scopes.names], n=1)
        hint = f" Did you mean `{close[0]}`?" if close else ""
        known = ", ".join(f"`{n}`" for n in (LOCAL_EXECUTOR, *self.scopes.names))
        raise UsageError(
            f"{subject}, but no Zestfile declares an executor called `{name}`.{hint}\n"
            f"the executors are: {known}; declare one with `executor(...)` in the project's Zestfile"
        )

    def _check_seen(self, name: str, zestfile: str, subject: str) -> None:
        """Check that a task's Zestfile sees an executor.

        Args:
            name: The executor's name.
            zestfile: The path of the Zestfile that the task is in.
            subject: What refers to the executor, worded for the error message.

        Raises:
            UsageError: No Zestfile declares the executor, or the Zestfiles that declare it aren't `zestfile`, one that
                includes it, or the project root's.
        """
        self._check_declared(name, subject)
        if name == LOCAL_EXECUTOR or self.scopes.key(zestfile, name) is not None:
            return
        elsewhere = ", ".join(
            f"`{os.path.relpath(p, os.path.dirname(self.scopes.root))}`" for p in self.scopes.declared_in(name)
        )
        raise UsageError(
            f"{subject}, but its Zestfile doesn't see an executor called `{name}`, which is declared only in {elsewhere}\n"
            "a Zestfile sees the executors it declares, then those of the Zestfiles that include it, then those of "
            "the project's Zestfile; declare it in one of them"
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

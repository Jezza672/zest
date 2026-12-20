"""Says what differs between the inputs of a run and the inputs of an earlier run of the same task.

`--plan` and `--why` use it for a run that has to run because no cache entry matches its key. The earlier run is
found in history, which keeps the latest run of each parameter assignment (wiki Architecture §6, *History and
logs*). Both runs have a component map (wiki Architecture §5, *Cache keys*), and the components that differ say
what changed: the code, a parameter, a dependency's result or the content of a file.
"""

import json
import os
from collections.abc import Mapping
from typing import NamedTuple

from zest.core import keys
from zest.core.graph import Graph
from zest.core.ir import RunId, TaskId
from zest.session.loading import Zestfiles, relative
from zest.state import history
from zest.state.layout import Layout

_RANK = {
    keys.ComponentKind.TASK: 0,
    keys.ComponentKind.KEY_FORMAT: 0,
    keys.ComponentKind.CODE: 1,
    keys.ComponentKind.VERSION: 2,
    keys.ComponentKind.PARAM: 3,
    keys.ComponentKind.ARGS: 4,
    keys.ComponentKind.LOCAL: 5,
    keys.ComponentKind.RESULT: 6,
    keys.ComponentKind.CONTENT: 7,
}
"""Where a component's difference comes in the explanation: the code first, then the parameters, the results of
dependencies and the files. Kinds that aren't listed come last."""


class Comparison(NamedTuple):
    """An earlier run and whether it had the same parameters as the run it is compared with."""

    record: history.RunRecord
    """The earlier run's record."""
    then: dict[str, str]
    """The earlier run's component map, name to hex."""
    same: bool
    """True when the earlier run had the same keyed parameter values."""


class Listed(NamedTuple):
    """What a listing holds for one path an input names."""

    kind: keys.ContentKind
    """Whether the path was missing, a file or a directory."""
    digest: str
    """The digest of the file, or of the directory's listing."""
    files: dict[str, str]
    """The digest of each file below a directory, by relative path; empty for anything else."""


class Explainer:
    """Compares the key components of runs of one graph with those of the earlier runs in history."""

    def __init__(self, zestfiles: Zestfiles, graph: Graph, layout: Layout) -> None:
        """Prepare to explain the runs of a graph.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph the runs belong to.
            layout: The project's `.zest/`.
        """
        self.zestfiles = zestfiles
        self.graph = graph
        self.layout = layout
        self._latest: dict[TaskId, history.RunRecord | None] = {}

    def earlier(self, run_id: RunId) -> Comparison | None:
        """Find the run that a run's inputs are compared with.

        That is the latest run with the same keyed parameter values, and when there is none, the latest run of
        the same task, which had other values.

        Args:
            run_id: The run.

        Returns:
            The earlier run; None when it has none, or the earlier run kept no component map because it wasn't
            cached.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        exact = history.read(self.layout, spec.id, keys.assignment_digest(run.assignment, run.keyed))
        if exact is not None:
            return Comparison(exact, exact.components, True) if exact.components is not None else None
        if spec.id not in self._latest:
            self._latest[spec.id] = history.latest(self.layout, spec.id)
        other = self._latest[spec.id]
        if other is None or other.components is None:
            return None
        return Comparison(other, other.components, False)

    def changes(
        self, run_id: RunId, compared: Comparison, components: Mapping[str, bytes], listings: Mapping[str, bytes]
    ) -> list[str]:
        """List what differs between a run's inputs and an earlier run's.

        Args:
            run_id: The run.
            compared: The earlier run.
            components: The run's component map.
            listings: The listings behind the run's content components, by the digest of the component in hex.

        Returns:
            One phrase for each difference, such as `parameter `width` is 16, was 8` or `rtl/alu.sv changed`. It
            is empty when the inputs are the same. The location the runs write to isn't compared when their
            parameters differ, because it follows from the parameters.
        """
        then = compared.then
        now = {name: value.hex() for name, value in components.items()}
        names = sorted(
            (n for n in now.keys() | then.keys() if now.get(n) != then.get(n) and not self._skipped(n, compared)),
            key=lambda n: (_RANK.get(n.partition(":")[0], 8), n),
        )
        phrases: list[str] = []
        for name in names:
            phrases.extend(self._phrases(run_id, name, then.get(name), now.get(name), compared, listings))
        return phrases

    def _skipped(self, name: str, compared: Comparison) -> bool:
        """Say whether a component's difference is left out of the explanation.

        Args:
            name: The component's name.
            compared: The earlier run.

        Returns:
            True for the output locations of a run compared with a run that had other parameter values.
        """
        return not compared.same and name.startswith("location:")

    def _phrases(
        self,
        run_id: RunId,
        name: str,
        then: str | None,
        now: str | None,
        compared: Comparison,
        listings: Mapping[str, bytes],
    ) -> list[str]:
        """Word the difference of one component.

        Args:
            run_id: The run.
            name: The component's name, such as `param:width` or `content:src`.
            then: The component's digest in hex in the earlier run; None when it had none.
            now: The component's digest in hex in the run; None when it has none.
            compared: The earlier run.
            listings: The listings behind the run's content components, by the digest of the component in hex.

        Returns:
            The phrases that say what differs.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        kind, _, label = name.partition(":")
        if kind == keys.ComponentKind.CODE:
            return [f"the code of `{spec.name}` or of what it calls changed"]
        if kind == keys.ComponentKind.VERSION:
            return ["its cache version changed"]
        if kind == keys.ComponentKind.PARAM:
            was = dict(compared.record.values).get(label)
            now_text = {n: e.text for n, e in run.assignment}.get(label)
            if then is None:
                return [f"parameter `{label}` is new"]
            if now is None:
                return [f"parameter `{label}` was removed"]
            if was is not None and now_text is not None:
                return [f"parameter `{label}` is {now_text}, was {was}"]
            return [f"parameter `{label}` changed"]
        if kind == keys.ComponentKind.ARGS:
            return ["the arguments after `--` changed"]
        if kind == keys.ComponentKind.LOCAL:
            return ["its `local=` patterns changed"]
        if kind == keys.ComponentKind.RESULT:
            return [self._dependency(run_id, label)]
        if kind == keys.ComponentKind.CONTENT:
            found = self._files(then, now, listings)
            return found or [f"the files given to `{label}` changed"]
        if kind == keys.ComponentKind.TASK:
            return ["its task path changed"]
        if kind == keys.ComponentKind.KEY_FORMAT:
            return ["the format of cache keys changed"]
        if kind == keys.ComponentKind.LOCATION:
            return ["where it writes changed"]
        return [f"`{name}` changed"]

    def _dependency(self, run_id: RunId, label: str) -> str:
        """Word that the result of a dependency changed.

        Args:
            run_id: The run.
            label: The name of the parameter the result goes to, or `#<position>` for the decorator form.

        Returns:
            The phrase, naming the dependency's task.
        """
        specs = self.zestfiles.specs
        for index, edge in enumerate(self.graph.edges.get(run_id, ())):
            if (edge.param if edge.param is not None else f"#{index}") == label:
                names = dict.fromkeys(specs[self.graph.runs[p].task].name for p in edge.producers)
                if names:
                    return f"the result of `{', '.join(names)}` changed"
        return "the result of a dependency changed"

    def _files(self, then: str | None, now: str | None, listings: Mapping[str, bytes]) -> list[str]:
        """Name the files that differ between two listings of an input's content.

        Args:
            then: The digest in hex of the earlier listing; None when it had none.
            now: The digest in hex of the listing now; None when there is none.
            listings: The listings of the run, by digest in hex. The earlier listing is read from history.

        Returns:
            One phrase for each path or file that was added, removed or changed; empty when a listing isn't
            stored.
        """
        before = history.read_listing(self.layout, then) if then is not None else None
        after = listings.get(now) if now is not None else None
        if before is None or after is None:
            return []
        old, new = _parse(before), _parse(after)
        cwd = self.zestfiles.project.cwd
        phrases = []
        for path in dict.fromkeys([*new, *old]):
            shown = relative(path, cwd)
            a, b = old.get(path), new.get(path)
            if a is None:
                phrases.append(f"{shown} was added")
            elif b is None:
                phrases.append(f"{shown} was removed")
            elif a == b:
                continue
            elif a.kind == keys.ContentKind.MISSING:
                phrases.append(f"{shown} now exists")
            elif b.kind == keys.ContentKind.MISSING:
                phrases.append(f"{shown} no longer exists")
            elif a.kind == keys.ContentKind.DIR and b.kind == keys.ContentKind.DIR:
                for rel in dict.fromkeys([*b.files, *a.files]):
                    if a.files.get(rel) == b.files.get(rel):
                        continue
                    verb = "was added" if rel not in a.files else "was removed" if rel not in b.files else "changed"
                    phrases.append(f"{relative(os.path.join(path, rel), cwd)} {verb}")
            else:
                phrases.append(f"{shown} changed")
        return phrases


def _parse(data: bytes) -> dict[str, Listed]:
    """Read a listing of the paths an input holds.

    Args:
        data: The listing as the planner stores it: a JSON list of `[path, kind, digest, [[name, digest], ...]]`.

    Returns:
        What each path held, by path.
    """
    return {path: Listed(keys.ContentKind(kind), digest, dict(files)) for path, kind, digest, files in json.loads(data)}

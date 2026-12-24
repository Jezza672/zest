"""Work items: what a worker is given to run one run (wiki Architecture §1, *Inside the session*).

A work item holds the run's converted and pickled values, its pass-through arguments, the results of what it
depends on, its output locations and the Zestfile snapshot it runs. `WorkItems` builds them for one graph, and
`Pickles` pickles each converted value once per invocation.
"""

import hashlib
import os
import pickle
from collections.abc import Mapping
from typing import NamedTuple

from zest.core import ir, keys
from zest.core.encoding import Encoded
from zest.core.errors import UsageError
from zest.core.graph import Graph
from zest.core.ir import RunId, TaskSpec
from zest.exec import protocol
from zest.exec.protocol import ResultEnvelope, WorkItem
from zest.frontend import values
from zest.frontend.callbacks import NO_VALUE
from zest.frontend.types import MISSING
from zest.frontend.values import Origin
from zest.session.demands import Demands
from zest.session.loading import Zestfiles
from zest.session.ports import CommandLine
from zest.state import layout
from zest.state.layout import Layout


class Outputs(NamedTuple):
    """Where a run writes."""

    outs: tuple[tuple[str, str], ...]
    """The (name, absolute path) of each output directory."""
    creates: tuple[tuple[str, str], ...]
    """The (template, absolute path) of each `@creates`."""
    keyed: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...]
    """For each output location, the (name, tag, text) of the values behind its hash."""


def run_id(spec: TaskSpec, resolved: values.Resolved) -> str:
    """Compute the id of a run: its task and each of its parameter values, framed with the parameter's name.

    The pass-through arguments aren't part of it. A `bind` alias with the same values as its original is the
    same run.

    Args:
        spec: The run's task.
        resolved: The run with its values converted.

    Returns:
        The first 16 hex digits of the digest.
    """
    identity = hashlib.sha256(spec.id.encode())
    for value in resolved.values:
        if value.encoded is not None:
            name = value.name.encode()
            data = value.encoded.data
            identity.update(len(name).to_bytes(4, "big") + name)
            identity.update(len(data).to_bytes(8, "big") + data)
    return identity.hexdigest()[:16]


class Pickles:
    """Pickles converted values, once per invocation for equal values (J16)."""

    def __init__(self, cwd: str) -> None:
        """Start with nothing pickled.

        Args:
            cwd: The directory `zest` ran in, which a worker needs to convert a value again.
        """
        self.cwd = cwd
        self._pickled: dict[tuple[type, bytes], bytes | None] = {}

    def pickled(self, value: object, encoded: Encoded) -> bytes | None:
        """Pickle a converted value.

        Args:
            value: The converted value.
            encoded: Its canonical encoding, which tells equal values apart.

        Returns:
            The pickle, or None when the value can't be pickled.
        """
        key = (type(value), encoded.data)
        payload = self._pickled.get(key, MISSING)
        if payload is MISSING:
            try:
                payload = pickle.dumps(value)
            except Exception:  # noqa: BLE001 -- any pickling failure means the worker converts it
                payload = None
            if encoded.data:
                self._pickled[key] = payload
        return payload

    def again_entry(self, name: str, text: str | None, fixed: Mapping[str, object] | None, task: str) -> tuple:
        """Make the entry of a value the worker converts again.

        Args:
            name: The parameter's name.
            text: The text the value came from; None for a default or a value a link fixed.
            fixed: The values the `needs` link fixed, which are pickled with the entry.
            task: The task's name, for the error.

        Returns:
            `(name, None, (text, directory `zest` ran in, pickled fixed values))`.

        Raises:
            UsageError: A value fixed by a link can't be pickled.
        """
        try:
            pickled = pickle.dumps(dict(fixed or {}))
        except Exception as e:
            raise UsageError(
                f"a value fixed by a `needs` link for `{task}` can't be pickled, and "
                f"`{name}` has to be converted again where the task runs: {e}. "
                "Fix values of a plain type, for example a str, number, Path or a class "
                "defined at the top level of the Zestfile"
            ) from e
        return (name, None, (text, self.cwd, pickled))

    def payload(self, resolved: values.Resolved) -> tuple[tuple[tuple, ...], tuple[bytes, ...]]:
        """Convert the values of a resolved run and its pass-through arguments.

        A value that can't be pickled goes as the text it came from, to be converted again where the task runs.

        Args:
            resolved: The run with its values converted.

        Returns:
            The value entries as a work item carries them, and the pickled pass-through arguments.
        """
        entries = []
        for value in resolved.values:
            if value.encoded is None or value.typed is MISSING:
                continue
            payload = self.pickled(value.typed, value.encoded)
            if payload is not None:
                entries.append((value.name, payload, None))
            else:
                entries.append(
                    self.again_entry(
                        value.name,
                        value.raw,
                        resolved.request.fixed,
                        resolved.request.spec.name,
                    )
                )
        args = tuple(pickle.dumps(a) for a in resolved.args)
        return tuple(entries), args


class WorkItems:
    """Builds the work items of the runs of one graph."""

    def __init__(
        self,
        zestfiles: Zestfiles,
        graph: Graph,
        args: CommandLine,
        state: Layout,
        invocation: str,
        pickles: Pickles,
        demands: Demands,
    ) -> None:
        """Prepare to build the work items of a graph.

        Args:
            zestfiles: The loaded Zestfiles.
            graph: The graph; runs that fan-outs add later are built too.
            args: The parsed command line, for the pass-through arguments.
            state: The project's `.zest/`, where Zestfile snapshots are kept and logs go.
            invocation: This invocation's id.
            pickles: The pickles of converted values, shared by every graph of the invocation.
            demands: What each run uses, which also says which runs are interactive.
        """
        self.zestfiles = zestfiles
        self.graph = graph
        self.args = args
        self.state = state
        self.invocation = invocation
        self.pickles = pickles
        self.demands = demands
        self._values: dict[RunId, tuple[tuple, tuple]] = {}

    def log_path(self, run_id: RunId) -> str:
        """Find where a run writes its live log.

        Args:
            run_id: The run.

        Returns:
            The absolute path, in the invocation's run directory.
        """
        return os.path.join(self.state.run_dir(self.invocation), f"{run_id}.log")

    def values(self, run_id: RunId) -> tuple[tuple, tuple]:
        """Convert the values and pass-through arguments of a run, as a work item carries them.

        Args:
            run_id: The run.

        Returns:
            The value entries and the pickled pass-through arguments. Both are made once per run.

        Raises:
            UsageError: A value fixed by a link can't be pickled.
        """
        if run_id in self._values:
            return self._values[run_id]
        callbacks = self.zestfiles.callbacks
        table = callbacks.values
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        found = []
        defaults = {p.name: p.default for p in spec.params}
        for name, enc in run.own:
            if enc.tag.startswith("unencodable:") and defaults.get(name) == enc:
                continue  # the task takes its own default from its signature, not an unpickled copy of it
            value = table.python(enc)
            if value is NO_VALUE:
                continue
            payload = self.pickles.pickled(value, enc)
            if payload is not None:
                found.append((name, payload, None))
                continue
            text = self.graph.given.get((run.task, name))
            origin = table.default_slot(enc)
            fixed = {}
            if text is None and origin is not None and origin[0].fixed == Origin.LINKED:
                fixed = {name: origin[0].default}
            found.append(self.pickles.again_entry(name, text, fixed, spec.name))
        args = ()
        if self.args.passthrough and any(s.role == ir.Role.ARGS for s in spec.params):
            texts = tuple(self.args.passthrough)
            args = tuple(pickle.dumps(a) for a in callbacks.passthrough(run.task, texts))
        self._values[run_id] = (tuple(found), args)
        return self._values[run_id]

    def item(self, run_id: RunId, results: Mapping[RunId, ResultEnvelope], outputs: Outputs) -> WorkItem:
        """Build the work item for a run whose dependencies have finished.

        The item carries no cache fields. The planner adds them for a run that has an entry. It says whether the run
        is interactive.

        Args:
            run_id: The run.
            results: The envelope of each finished run, which holds the results of the run's dependencies.
            outputs: The run's output locations.

        Returns:
            The work item. The snapshots of its Zestfile and the Zestfiles that one includes are stored in `.zest/` when
            they aren't there yet.
        """
        run = self.graph.runs[run_id]
        spec = self.zestfiles.specs[run.task]
        loaded = self.zestfiles.files[spec.locator.zestfile]
        group = [loaded, *loaded.included_files()]
        for member in group:
            layout.store_snapshot(self.state, member.digest, member.source)
        snapshots = tuple(protocol.Snapshot(m.module_name, m.path, m.digest) for m in group)
        python = self.zestfiles.callbacks.values.python
        values, args = self.values(run_id)
        inputs = {}
        for edge in self.graph.edges[run_id]:
            if edge.param is None:
                continue
            if edge.swept:
                pairs = tuple(
                    (tuple(python(e) for e in point), results[p].value)
                    for p, point in zip(edge.producers, edge.points, strict=True)
                )
                inputs[edge.param] = ("many", edge.swept, pairs)
            else:
                inputs[edge.param] = ("one", results[edge.producers[0]].value)
        scratch = tuple(s.name for s in spec.params if s.role == ir.Role.SCRATCH)
        extra: dict = {}
        if spec.kind != ir.Kind.SOURCE:
            extra["assignment"] = keys.assignment_digest(run.assignment, run.keyed)
            extra["values_text"] = tuple((n, e.text) for n, e in run.assignment if n in run.keyed)
        return protocol.WorkItem(
            invocation=self.invocation,
            run=run_id,
            task=protocol.TaskRef(spec.full_path, spec.locator, snapshots),
            log=self.log_path(run_id),
            values=values,
            args=args,
            outs=outputs.outs,
            inputs=pickle.dumps(inputs),
            scratch=scratch,
            creates=outputs.creates,
            keyed=outputs.keyed,
            scratch_dir=self.zestfiles.settings.scratch_dir(),
            fingerprint=bool(spec.outputs.fingerprint),
            local=tuple(spec.outputs.local),
            modifies=tuple(spec.outputs.modifies),
            modifies_base=loaded.directory,
            output_dir=self.zestfiles.settings.output_dir(),
            snapshots=tuple(m.digest for m in group),
            interactive=self.demands.interactive(run_id),
            **extra,
        )

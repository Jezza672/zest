"""Planning: the facts about a run, gathered from the state, and the cache key built from them (wiki Architecture §5).

The planner computes a run's component map just before the run would start, which is when the inputs have to
be hashed: another run in the invocation may have changed them before. Hashing goes through the file index, so
unchanged files aren't read again. The facts then go to `core.decide`, which makes the decision.
"""

import json
import os
from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple

from zest.core import ir, keys
from zest.core.encoding import NotEncodable, paths_in
from zest.core.expand import Graph, Run
from zest.frontend import codedigest
from zest.state import entries, facts, hashing, manifests
from zest.state.fileindex import FileIndex

if TYPE_CHECKING:
    # Invocation imports this module, so the import is for annotations only.
    from zest.exec.protocol import ResultEnvelope
    from zest.session.invocation import Invocation


class Phase(StrEnum):
    """The mode `entry_facts` checks output locations in."""

    PLAN = "plan"
    EXECUTE = "execute"


class ContentKind(StrEnum):
    """What a `Path` given to a run turned out to be. The words are hashed into content components."""

    MISSING = "missing"
    FILE = "file"
    DIR = "dir"


class Content(NamedTuple):
    """What a `Path` stands for as an input: a file's digest, a directory's listing digest and the digest of
    each file in it, or nothing when it doesn't exist. `watch` is what the job checks after the run: the stat
    of a file, or the listing of a directory with each file's stat."""

    kind: ContentKind
    digest: bytes
    files: tuple[tuple[str, bytes], ...]
    watch: tuple | None


class Prepared(NamedTuple):
    """A run's cache key and everything that was learned while computing it."""

    components: dict[str, bytes]
    key: bytes
    listings: dict[str, bytes]
    watch_files: tuple
    watch_dirs: tuple
    watch_locations: tuple
    skip: tuple[str, ...]


def check_encodable(spec: ir.TaskSpec, run: Run) -> None:
    """Refuse a run whose keyed value has no canonical encoding, because nothing would stand for it in the key.

    Raises:
        NotEncodable: a value that counts towards the key can't be encoded.
    """
    for name, enc in run.own:
        if name in run.keyed and enc.tag.startswith("unencodable:"):
            kind = enc.tag.partition(":")[2]
            raise NotEncodable(
                f"`{spec.name}` is cached, but its parameter `{name}` holds a value of type `{kind}` that can't be "
                "part of a cache key\nuse a str, number, bool, Path, Enum or a list, tuple, dict or set of those, "
                "define a `@parameter`, or mark the parameter `Unkeyed`"
            )


def _inside(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + os.sep)


class Planner:
    """Computes keys for the runs of one graph and looks up what the state holds for them."""

    def __init__(self, inv: Invocation, graph: Graph, index: FileIndex) -> None:
        self.inv = inv
        self.graph = graph
        self.index = index
        self._code: dict[str, codedigest.CodeInfo] = {}
        self._content: dict[tuple, Content] = {}
        self._writes: dict[str, list[ir.Write]] = {}

    # inputs ----------------------------------------------------------------------------------------------

    def writes(self, run_id: str) -> list[ir.Write]:
        """The places a run writes: its output directory and `@creates` paths, as absolute paths."""
        if run_id not in self._writes:
            found = self.inv.run_paths(self.graph, [run_id], False)
            self._writes[run_id] = list(found[0].writes) if found else []
        return self._writes[run_id]

    def forget(self, run_id: str) -> None:
        """Drop the memoised content of every path that a finished run wrote, or that holds what it wrote."""
        written = [w.path for w in self.writes(run_id)]
        if not written:
            return
        for key in [k for k in self._content if any(_inside(w, k[0]) or _inside(k[0], w) for w in written)]:
            del self._content[key]

    def code_info(self, spec: ir.TaskSpec) -> codedigest.CodeInfo:
        """The code digest of a task, and the f-strings its code passes to `sh`."""
        key = spec.table_key
        if key not in self._code:
            inv = self.inv
            assert inv.callbacks is not None
            loaded, decl = inv.callbacks.tasks[key]
            extra = [
                s.shared.decl.fn.__name__ for s in inv.callbacks.slots.get(key, {}).values() if s.shared is not None
            ]
            fingerprint = getattr(decl, "fingerprint", None)
            if fingerprint is not None:
                extra.append(fingerprint.__name__)
            owned = decl.owner is not None
            self._code[key] = codedigest.task_code(
                inv.layout,
                decl.fn,
                loaded.path if owned else None,
                loaded.source if owned else None,
                extra,
                plugin=not owned,
            )
        return self._code[key]

    def content(self, path: str, skip: tuple[str, ...]) -> Content:
        """The content of a `Path` that a run was given: the digest of a file, or of the sorted list of every
        file below a directory with each file's relative name and digest, leaving out `skip`."""
        inside = tuple(sorted(s for s in skip if _inside(s, path)))
        memo = (path, inside)
        found = self._content.get(memo)
        if found is None:
            found = self._content[memo] = self._hash(path, inside)
        return found

    def _hash(self, path: str, skip: tuple[str, ...]) -> Content:
        try:
            info = os.stat(path)
        except OSError:
            return Content(ContentKind.MISSING, b"", (), (path, None))
        if not os.path.isdir(path):
            digest = self.index.digest(path, info)
            return Content(ContentKind.FILE, digest, (), (path, hashing.stat_key(info)))
        listing = hashing.walk_tree(path, {*skip, self.inv.layout.zest if self.inv.layout else ""})
        per_file = {f.rel: self.index.digest(f.path, f.stat) for f in listing}
        digest = hashing.tree_digest(listing, lambda f: per_file[f.rel])
        return Content(
            ContentKind.DIR, digest, tuple(per_file.items()), (path, tuple((f.rel, f.stat) for f in listing))
        )

    # keys ------------------------------------------------------------------------------------------------

    def prepare(self, run_id: str, results: Mapping[str, ResultEnvelope]) -> Prepared:
        """The component map and key of a run whose dependencies have finished, with the listings behind its
        content components and what the job checks after the run."""
        inv = self.inv
        assert inv.layout is not None and inv.callbacks is not None
        graph = self.graph
        run = graph.runs[run_id]
        spec = inv.all_specs()[run.task]
        check_encodable(spec, run)
        comps: dict[str, bytes] = {
            "task": spec.full_path.encode(),
            "key-format": str(keys.FORMAT).encode(),
            "code": self.code_info(spec).digest,
            "version": (spec.version or "").encode(),
        }
        for name, enc in run.own:
            if name in run.keyed:
                comps[f"param:{name}"] = enc.data
        if inv.args.passthrough and any(s.role == ir.Role.ARGS for s in spec.params):
            comps["args"] = hashing.frame(*(a.encode("utf-8", "surrogateescape") for a in inv.args.passthrough))
        if spec.outputs.local:
            # An entry holds no content for these files, so another policy needs another entry.
            comps["local"] = hashing.frame(*(str(x).encode() for x in sorted(spec.outputs.local)))
        writes = self.writes(run_id)
        for w in writes:
            if w.kind == ir.WriteKind.OUT:
                comps["location:out"] = w.path.encode()
            elif w.kind == ir.WriteKind.CREATES:
                comps[f"location:creates:{w.path}"] = w.path.encode()
        skip = (inv.layout.zest, *(w.path for w in writes))

        groups: dict[str, list[str]] = {}
        for name, enc in run.own:
            if name in run.keyed:
                found = paths_in(enc)
                if found:
                    groups.setdefault(name, []).extend(found)
        watch_locations = []
        for index, edge in enumerate(graph.edges.get(run_id, ())):
            label = edge.param if edge.param is not None else f"#{index}"
            parts = []
            for i, producer in enumerate(edge.producers):
                made = results[producer]
                point = hashing.frame(*(e.data for e in edge.points[i])) if edge.swept else b""
                parts.append(hashing.frame(point, made.result_digest or b""))
                produced = self.writes(producer)
                for path in made.paths:
                    if not any(_inside(path, w.path) for w in produced):
                        groups.setdefault(label, []).append(path)
                for w in produced:
                    manifest = manifests.read(inv.layout, w.path)
                    if manifest is not None and manifest.state == manifests.ManifestState.WRITTEN:
                        watch_locations.append((w.path, manifest.identity))
            comps[f"result:{label}"] = keys.combine(parts)
        listings: dict[str, bytes] = {}
        watch_files: list[tuple] = []
        watch_dirs: list[tuple] = []
        for label, paths in groups.items():
            digests = []
            shown = []
            for path in dict.fromkeys(paths):
                c = self.content(path, skip)
                digests.append(hashing.frame(path.encode("utf-8", "surrogateescape"), c.kind.encode(), c.digest))
                shown.append([path, c.kind, c.digest.hex(), [[rel, d.hex()] for rel, d in c.files]])
                if c.watch is not None:
                    (watch_dirs if c.kind == ContentKind.DIR else watch_files).append(c.watch)
            digest = keys.combine(digests)
            comps[f"content:{label}"] = digest
            listings[digest.hex()] = json.dumps(shown).encode()
        return Prepared(
            comps,
            keys.key(comps),
            listings,
            tuple(watch_files),
            tuple(watch_dirs),
            tuple(dict.fromkeys(watch_locations)),
            skip,
        )

    # facts -----------------------------------------------------------------------------------------------

    def entry_facts(
        self,
        spec: ir.TaskSpec,
        key: bytes,
        locations: list[str],
        keyed: entries.Values,
        phase: Phase = Phase.EXECUTE,
        read: Mapping[str, manifests.Manifest | None] | None = None,
    ) -> tuple[entries.Header | None, tuple[str, ...]]:
        """Looks up the cache entry for a run and checks its output locations against it.

        Args:
            spec: The task.
            key: The run's cache key.
            locations: The run's output locations.
            keyed: The run's keyed parameter values.
            phase: `Phase.PLAN` checks a location by its manifest alone; `Phase.EXECUTE` checks every
                file's stat.
            read: Manifests already read, by location, with None for a location that has none. These aren't
                read again.

        Returns:
            The entry header, or None when there is no entry for this task and these values, and the state of
            each output location against the entry (empty when there is no entry).
        """
        layout = self.inv.layout
        assert layout is not None
        header = facts.lookup(layout, spec.id, spec.full_path, key.hex(), keyed)
        if header is None:
            return None, ()
        name = entries.entry_id(spec.id, key.hex())
        return header, facts.location_states(layout, locations, name, phase != Phase.PLAN, read)

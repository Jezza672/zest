# Implementation plan
This plan turns [architecture.md](architecture.md) into work: the project set-up, the interfaces to fix first, and milestones in the order they depend on each other. §n refers to a section of architecture.md, and Jn to an entry in [architecture-justifications.md](architecture-justifications.md). The tests named here are in `tests/integration/`. Where the architecture leaves a point open, or a test disagrees with the guide, the plan lists it under [Risks and open points](#7-risks-and-open-points) and doesn't decide it.

# 1. Goal and scope
Build the initial implementation of Zest that architecture.md describes: the five processes (§1), loading (§2), values (§3), the graph (§4), the decision function (§5), state under `.zest/`, including claims and the tidy-up (§6), execution on local workers and executors (§7), and the surfaces, including completion and the pytest plugin (§8). It is done when three things hold. `uv run pytest tests/integration` passes on Linux with Python 3.14. The benchmarks in section 6 meet the responsiveness targets in min_reqs.md on Linux: tab completion under 100 ms and never over 250 ms, `zest` and `--help` under 0.5 s, and `--plan` under 2 s for 10,000 runs. And the features in future.md aren't built, but each has the hook that §10 names. macOS and Windows get adapters that stop with a clear error where something isn't implemented yet. The five interfaces of §9 stay in Python; the plan only keeps them replaceable.

# 2. Project setup
## Toolchain
- The development container has Python 3.11 to 3.13 only. `uv python install 3.14` installs 3.14 (3.14.6 at the time of writing), and a `.python-version` file containing `3.14` makes `uv` use it.
- `uv sync` creates `.venv` and installs Zest in editable mode with the dev group. The harness looks for `zest` next to `sys.executable` (`zest_command` in `tests/integration/conftest.py`), so tests run through `uv run pytest`.

## pyproject.toml
```toml
[build-system]
requires = ["hatchling>=1.27"]
build-backend = "hatchling.build"

[project]
name = "zest"
dynamic = ["version"]
requires-python = ">=3.14"
dependencies = []                      # standard library only

[project.scripts]
zest = "zest.surfaces.cli:main"

[project.entry-points.pytest11]
zest = "zest.surfaces.pytest_plugin"

[dependency-groups]
dev = ["pytest>=8.4", "pytest-timeout>=2.3", "pytest-xdist>=3.6"]

[tool.hatch.version]
path = "src/zest/_version.py"

[tool.hatch.build.targets.wheel]
packages = ["src/zest"]

[tool.pytest.ini_options]
testpaths = ["tests"]
timeout = 300
markers = ["bench: timing benchmarks, not run by default", "slow: multi-process tests that wait for timeouts"]
addopts = "-m 'not bench'"
```
- **No runtime dependencies.** Everything needed is in the standard library: `tomllib`, `compression.zstd`, `string.templatelib`, `annotationlib`, `pty`, `hashlib`, `concurrent.futures`. That keeps start-up small and the farm environment simple.
- **The version** lives in `zest/_version.py`, so Zest can read it without importing `importlib.metadata`.
- **pytest** is a dev dependency only. The `pytest11` entry point loads the plugin into every pytest run in the environment, Zest's own included (R16).
- **pytest-timeout** stops a hung invocation from hanging the suite. **pytest-xdist** is for Zest's own suite only: each integration test has its own `tmp_path`. It is never combined with Zestfile items (J47).

## Package layout
Source layout under `src/zest/`. The six layers of §1 are subpackages, with dependencies pointing down only. Platform adapters (Principle 6) are a seventh package below them, which `state` and `exec` use and `core` doesn't. A unit test checks the allowed imports between packages.

| Module | Layer | Responsibility |
|---|---|---|
| `zest/__init__.py` | public API | Re-exports the declaration objects Zestfiles use: `needs`, `each`, `choose`, `source`, `include`, `parameter`, `settings`, `presets`, `pools`, `executor`, `uses`, `runs_on`, `cached`, `always`, `interactive`, `test`, `creates`, `modifies`, `hidden`, `mark`, `Out`, `Scratch`, `Unkeyed`, `Interactive`, `TaskFailed`. `sh` loads on first use, through a module `__getattr__`. |
| `zest/_version.py` | — | The package version. |
| `zest/_worker.py` | entry | Local worker: checks the plain header, then runs work items from its pipe through `exec.runtime`, one at a time. |
| `zest/_job.py` | entry | Job: reads `<spec>`, runs its items through `exec.runtime`, writes the result next to the spec, exits non-zero if an item failed (R7). |
| `zest/_tidy.py` | entry | Tidy-up: calls `state.tidy`, nothing else. |
| `zest/zestfiles/__init__.py` | frontend | Empty package. The import hook serves `zest.zestfiles.<relpath>` below it (§2). |
| `surfaces/cli.py` | surfaces | `main()`: dispatches `__complete` before importing anything else, then parses and runs the invocation; maps errors to exit codes. |
| `surfaces/args.py` | surfaces | Classifies tokens by shape (`--flag`, `key=value`, `prefix.key=value`, `path:task`, `task`, after `--`) and holds the flag table. Pure. |
| `surfaces/console.py` | surfaces | The one writer: status line on a terminal, named tasks' output with prefixes, output held back for interactive runs, restored lines, warnings, failure chains and rerun commands. |
| `surfaces/reports.py` | surfaces | Text for the task list, `--help`, `--plan`, `--why`, `--what` and `--cache`, from plain data. |
| `surfaces/completion.py` | surfaces | `__complete` candidates, and the bash, zsh and fish scripts that `--completions` prints. |
| `surfaces/pytest_plugin.py` | surfaces | pytest hooks: collection of `@test` runs, marks, the replaced run loop, reports. |
| `session/invocation.py` | session | One invocation, lifecycle steps 2–9: wires the layers, writes the usage record and file index at the end, evicts, starts the tidy-up when due. |
| `session/fastpath.py` | session | The task list, `--help`, `--where`, `--what`, `--log` and `--cache`, answered after loading. |
| `session/planning.py` | session | Gathers facts in batches from `state`, and calls `core.decide` for `--plan`, `--why` and the scheduler. |
| `session/pytest_session.py` | session | A session driven by the pytest plugin: selected items become requested runs, one session per project root. |
| `exec/scheduler.py` | exec | The event loop of §7: ready queue, deciding just before a start, claims and restores on the I/O pool, placement, failures, deferred fan-outs, Ctrl-C. |
| `exec/resources.py` | exec | CPU budget, `@uses`, `local-resources`, executor capacities and `max_jobs`, pools per owning or including Zestfile, the "runs alone" rule. |
| `exec/executors/base.py` | exec | The internal executor interface and its end events. |
| `exec/executors/local.py` | exec | The pool of local workers, up to `cpus`; pipes; stopping workers and their process trees. |
| `exec/executors/template.py` | exec | Writes specs, renders the submit command, runs it on a waiting thread, reads the result file. |
| `exec/executors/python.py` | exec | Calls a user executor's `submit`, `submit_interactive`, `cancel` and `close` from one thread, and `wait` from a thread per job (J41). |
| `exec/executors/interactive.py` | exec | Interactive runs: the executor's interactive command, or a fresh local `zest._job` with a pseudo-terminal. |
| `exec/runtime.py` | exec | The job runtime, steps 1–5 of §7, shared by `_worker` and `_job`; heartbeats and claim checks while an item runs. |
| `exec/protocol.py` | exec | Work items, result envelopes, the plain header, pipe framing, spec and result files under `.zest/runs/<invocation>/`. |
| `exec/capture.py` | exec | Points fds 1 and 2 into the run's log; marks `quiet` output; collects warnings; copies a pseudo-terminal into the log. |
| `exec/sh.py` | exec | `sh` and its result; t-string rendering with quoting; the quote warning. |
| `exec/follow.py` | exec | Follows live logs, local or on the shared filesystem, for the console and for waiting on a claim. |
| `exec/procs.py` | exec | Process groups, subreaping, stopping a run's process tree, and knowing when it has stopped (J7). |
| `frontend/locate.py` | frontend | The nearest `Zestfile.py`, `path:task`, `-C`, the project root (§2). |
| `frontend/importhook.py` | frontend | Meta-path finder for `zest.zestfiles.*`; snapshots and bytecode in `.zest/code/` (J10, J48). |
| `frontend/transform.py` | frontend | The syntax-tree transformation that wraps top-level public functions (J9). Imported only when bytecode isn't cached. |
| `frontend/declarations.py` | frontend | Inert declaration objects: tasks, sources, links, includes, executors, pools, settings, presets, marks, and the parameter and output markers. |
| `frontend/ownership.py` | frontend | The owner of an object, and the module that created it: the nearest module-level frames (J8). |
| `frontend/loader.py` | frontend | Executes Zestfiles as modules in their own directory, collects each namespace's tasks and sources, follows includes, reads the root Zestfile for settings only (J11). |
| `frontend/lower.py` | frontend | Lowers declarations to task specs (§2). |
| `frontend/codedigest.py` | frontend | One pass per Zestfile: normalised body digests, helpers followed transitively, the f-string warning; memoised in `.zest/code/`. |
| `frontend/types.py` | frontend | Converters for the supported types, choice lists and their display (`soc\|alu\|fpu\|… (42)`), "did you mean". |
| `frontend/values.py` | frontend | Raw values and their origins, the precedence chain, prefixes, presets, `zest.local.toml`, conversion, canonical encodings. |
| `frontend/callbacks.py` | frontend | Answers expansion's callbacks: `each(lambda ...)`, choice functions, `@uses` amounts from parameters. |
| `frontend/points.py` | frontend | Named-tuple classes for fan-out keys, served by module `__getattr__` so they pickle (§4). |
| `frontend/walk.py` | frontend | The canonical walk of a return value: its digest and the `Path`s in it (J21). |
| `frontend/settings.py` | frontend | Settings from the five places, read lazily; sizes; `ZEST_*` names with TOML inline tables. |
| `core/ir.py` | core | Task specs, parameter slots, links, output declarations, runs, edges. |
| `core/encoding.py` | core | Canonical encoding of raw typed values. |
| `core/locations.py` | core | Output location hashes (12 hex), templates and `{hash}`, `output-dir`. |
| `core/expand.py` | core | Expansion (§4): value flow, runs, edges, deferred fan-outs. |
| `core/pathtrie.py` | core | Path trie for write sets and nesting. |
| `core/check.py` | core | The checks before anything runs (§4). |
| `core/keys.py` | core | Named component maps, key digests, component diffs for `--why`. |
| `core/decide.py` | core | The decision function, including `@modifies` outcomes (§5). |
| `state/layout.py` | state | Paths under `.zest/`; creating it with `.gitignore` and `CACHEDIR.TAG`; digests of task paths. |
| `state/atomic.py` | state | Write-and-rename, exclusive create, hard-link and directory-rename publishing, moves to `trash/`. |
| `state/fsprobe.py` | state | The probe of atomic, non-replacing operations when `.zest/` is created (J27). |
| `state/hashing.py` | state | sha256 of files and trees, in chunks large enough to release the GIL. |
| `state/fileindex.py` | state | The stat-to-digest memo, fingerprint digests, racily clean files, merging by write-and-rename (J33). |
| `state/manifests.py` | state | One manifest per output location, "being written", fresh identities, walking up for `--what` (J25). |
| `state/entries.py` | state | The entry format, storing and publishing, header lookups (J26). |
| `state/restore.py` | state | Restoring with the restore rule, clones or copies, emptying `out` with rescue (J32, J36). |
| `state/modifies.py` | state | `@modifies` before and after records (J29). |
| `state/history.py` | state | Run records, history per assignment, listings (J34). |
| `state/logs.py` | state | The log record format, zstd for finished logs, reading live and stored logs. |
| `state/usage.py` | state | Usage records and per-task totals. |
| `state/evict.py` | state | Eviction by worth down to the low-water mark (J35). |
| `state/claims.py` | state | Claims, ancestor markers, take-over markers, release (J31). |
| `state/live.py` | state | Heartbeats of invocations and runs; liveness on the same machine and from others. |
| `state/facts.py` | state | The facts interface: headers, manifests, claims and history for a batch of runs. |
| `state/tidy.py` | state | The tidy-up, a slice of `.zest/` at a time (J35). |
| `platform/__init__.py` | platform | Picks the adapter for `sys.platform`. |
| `platform/linux.py` | platform | `FICLONE` clones, `PR_SET_CHILD_SUBREAPER`, boot ID, PID namespace and process start time from `/proc`, pseudo-terminals. |
| `platform/macos.py` | platform | `clonefile`, process groups, boot time, Time Machine exclusion; stubs at first. |
| `platform/windows.py` | platform | Job objects, block cloning, pseudo-console; stubs that raise at first. |

## Tests
```
tests/
  integration/   the existing suite, unchanged
  unit/          core/, state/, frontend/, surfaces/: plain-data and single-process tests
  concurrency/   multi-process tests: publishing, the file index, claims, eviction, tidy-up
  fastpath/      the J45 import-discipline test
  bench/         benchmark projects and timings (marked bench)
```
- `uv run pytest tests/unit tests/fastpath` runs in seconds; run it on every change.
- `uv run pytest tests/integration` runs the whole suite; `-n auto` spreads it over CPUs; `-k` or a file path narrows it, e.g. `uv run pytest tests/integration/test_sh.py -k Quoting`.
- `uv run pytest tests/concurrency` is slower, and Linux only at first.
- `uv run pytest -m bench tests/bench` runs the benchmarks.

Unit tests of `core` pass plain data and need no files or processes. Unit tests of `state` work in `tmp_path`.

# 3. Key interfaces to pin down first
These are fixed in M0 to M2, because every later milestone passes them around. The sketches show fields only. The classes themselves must be plain classes with `__slots__`, or `typing.NamedTuple`s, rather than dataclasses, wherever the fast path can reach them: on Python 3.14, `dataclasses` imports `inspect` and `ast` (R18).

## Task spec (the IR)
```python
TaskId = str                       # hex digest of the full path
Digest = bytes                     # sha256

class TaskSpec:
    id: TaskId
    full_path: str                 # absolute Zestfile path + name (§2)
    locator: Locator               # how a worker finds the object again (§2)
    kind: Kind                     # TASK or SOURCE
    flags: Flags                   # cached, always, interactive, test, hidden, required
    params: tuple[ParamSlot, ...]
    links: tuple[Link, ...]
    outputs: Outputs
    uses: tuple[Use, ...]          # resource name and a fixed amount or a callback id
    runs_on: tuple[str, ...]
    version: str | None
    marks: tuple[str, ...]
    code_digest: Digest | None     # filled when a key is first needed

class ParamSlot:
    name: str
    role: Role                     # VALUE, NEEDS, OUT, SCRATCH, ARGS, INTERACTIVE
    type_ref: str                  # names a converter in frontend.types
    default: Encoded | None
    keyed: bool                    # False for Unkeyed
    settable: bool                 # can take a value from the command line

class Link:
    param: str | None              # None for the decorator form of needs
    target: TaskId
    fixed: tuple[tuple[str, Encoded], ...]
    each: Each | None              # swept names; values from a list, callback, source or task
    choose: Choose | None          # parameter name and branches

class Outputs:
    template: str | None           # e.g. ".build/sim/seed_{seed}/"
    creates: tuple[str, ...]
    modifies: tuple[str, ...]
    local: tuple[str, ...]
    fingerprint: CallbackId | None

class Run:
    id: RunId                      # digest of task id and the full assignment
    task: TaskId
    assignment: tuple[tuple[str, Encoded], ...]   # every value, Unkeyed included (§4)
    location_hash: str             # 12 hex over the keyed part
    writes: tuple[Write, ...]      # path and kind: OUT, CREATES, MODIFIES
    reads: ReadSetId
```

## Canonical value encoding
```python
class Encoded:
    tag: str      # "none", "bool", "int", "float", "str", "path", "list", "tuple", "dict", "set",
                  # "enum:<module>.<qualname>", "param:<owner>::<name>"
    data: bytes   # canonical bytes of the raw typed form
    text: str     # display form, for templates, --help, --where and rerun commands
```
The bytes are tagged and length-prefixed. Integers are decimal; floats use `float.hex`; strings are UTF-8; a `Path` is absolute and has its own tag, so `"a"` and `Path("a")` differ; lists and tuples keep their order; dicts and sets are sorted by the encodings of their keys or elements; an `Enum` is its class and member name; a `@parameter` value is the argument its function takes (§3).

## Key component map
```python
ComponentMap = Mapping[str, bytes]    # digested in name order
# One component per item of §5:
#   "task", "key-format", "code", "version",
#   "param:<name>", "args",
#   "location:out", "location:creates:<path>", "location:modifies:<dir>",
#   "content:<param>" -> digest of the per-file digests, kept in state/listings/
#   "result:<param>"  -> result digest of each dependency and source
def key(components: ComponentMap) -> Digest
def diff(old: ComponentMap, new: ComponentMap) -> list[Change]   # for --why
```

## The decision function's facts and outcomes
```python
class Outcome(Enum):
    EVALUATE; UP_TO_DATE; RESTORE; RUN; WAIT; UNKNOWN
    RESTORE_AFTER; SKIP; COMPLETE; STOP          # @modifies only (§6)

class Facts:
    phase: Phase                       # PLAN or EXECUTE
    kind: Kind; flags: Flags
    rerun: bool; force: bool
    downstream_of_interactive: bool
    key: Digest | None                 # None while a dependency hasn't finished
    pending: RunId | None              # the run that makes the key unknown
    entry: EntryHeader | None          # after the task and parameter check
    locations: tuple[LocationState, ...]
        # HOLDS(entry) / BEING_WRITTEN / OTHER / MISSING:
        # from the manifest when planning, from every file's stat when executing
    local_match: bool | None           # local= copies match the entry
    unsafe: tuple[str, ...]            # files a restore would replace without a copy
    claim: ClaimHolder | None
    modifies: ModifiesState | None     # current file states against the records
    last: ComponentMap | None          # last run of this assignment, for the reason

class Decision:
    outcome: Outcome
    reason: Reason                     # a code and plain data, e.g. ("changed", "content:srcs", "rtl/alu.sv")
```

## The five interfaces (§9)
```python
class Expander:
    def __init__(self, specs: Mapping[TaskId, TaskSpec], raw: Mapping[str, str], ask: Callbacks): ...
    def __call__(self, requested: Sequence[TaskId]) -> Graph: ...        # runs, edges, deferred
    def deferred(self, graph: Graph, node: DeferredId,
                 values: Mapping[str, Sequence[Encoded]]) -> GraphDelta: ...   # swept parameter -> its values

def check(graph: Graph, specs: Mapping[TaskId, TaskSpec]) -> list[CheckError]: ...

def decide(facts: Facts) -> Decision: ...

class Hash(Protocol):                                                     # state
    def files(self, paths: Sequence[str]) -> list[FileDigest]: ...
    def tree(self, root: str) -> TreeDigest: ...

class FactsSource(Protocol):                                              # state
    def __call__(self, queries: Sequence[FactQuery]) -> list[StateFacts]: ...
```
`Callbacks` is the one way out of `expand`: `convert(task, name, raw) -> Encoded | Error`, `each(callback, assignment) -> list[Encoded] | Error`. Its arguments are ids and encodings, so a compiled core could call it through a thin shim.

## Work item, result envelope and executor
```python
class Header:                          # plain text, read before anything is unpickled
    protocol: int; zest_version: str; project_root: str

class WorkItem:
    invocation: str; run: RunId
    task: TaskRef                      # full path, locator, Zestfile snapshot digest
    values: BlobRef                    # converted values, pickled once per invocation
    raw_values: tuple[...]             # only values that couldn't be pickled
    inputs: dict[str, ResultRef]       # dependency and source results
    locations: Locations               # out, creates, modifies directories, local=
    scratch_dir: str | None
    key: Digest | None; components: ComponentMap | None; store: bool
    input_sets: tuple[InputSetRef, ...]          # files with the stats they had when hashed
    dep_manifests: tuple[tuple[str, ManifestId], ...]
    claims: tuple[ClaimRef, ...]       # empty until M14
    log: str; interactive: bool

class ResultEnvelope:
    run: RunId
    status: Status                     # OK, FAILED, CANCELLED, NOT_STORED
    value: bytes | None; result_digest: Digest | None
    paths: tuple[str, ...]             # Paths in the return value
    outputs: dict[str, Digest]
    stored: bool
    error: ErrorInfo | None            # type, message, traceback text, TaskFailed or not
    warnings: tuple[str, ...]
    started: float; duration: float

class Executor(Protocol):              # internal (§7)
    name: str
    capacity: Mapping[str, int]        # a resource it doesn't list is unlimited
    max_jobs: int | None
    has_interactive: bool
    def start(self, item: Dispatch, amounts: Mapping[str, int]) -> Handle: ...
    def cancel(self, handle: Handle) -> None: ...
    def close(self) -> None: ...
    # an end reaches the scheduler as an event: (handle, ResultEnvelope or exit status)
```
A spec file holds a header and a list of work items, so a job can take several (§7, §10).

## Which are versioned
| Interface | Crosses | Versioned by |
|---|---|---|
| Task spec | frontend to core, in one process | an `IR_VERSION` constant that a compiled core would check (§9); never stored |
| Canonical encoding | stored inside keys and location hashes | the key format version: changing the encoding changes every key |
| Key component map | stored in entries and history | the key format version, itself a component (§5) |
| Facts, outcomes, the five interfaces | one process | not versioned; `IR_VERSION` covers their data |
| Work item, result envelope, spec files | processes and machines | the plain header: protocol and package versions (§7) |
| Internal executor interface | one process | not versioned; the public Python executor protocol is the guide's |
| Records under `.zest/` | invocations of different Zest versions on one cache | a format version in each header; a record of another version counts as missing |

# 4. Milestones
Each milestone lists its goal, modules, what it implements, the tests it turns green, the unit tests it adds, how to tell it is done, and its risks. "Green" means every test in the named classes passes, unless the entry says otherwise.

## M0. Toolchain and skeleton
- **Goal:** an installable Zest with no behaviour, which the harness can find.
- **Modules:** `pyproject.toml`, `.python-version`, every package of section 2 with empty modules, `_version.py`, `surfaces/cli.py` printing a usage line, the three entry modules as stubs.
- **Implements:** §1 *Layers* and the entry points; J4.
- **Green:** none. The session fixture `_zest_importable` passes, so integration tests fail on behaviour rather than on set-up.
- **Unit tests:** `tests/unit/test_layers.py`, which reads each module's imports and checks that they point down only and that `core` and `state` don't import each other. The J45 test in `tests/fastpath/`, running against the stub.
- **Done when:** `uv sync` then `uv run zest` exits 0; the unit tests pass; the integration suite runs to the end.
- **Risks:** the conftest's hint about hidden `.pth` files with 3.14 on macOS; Linux is unaffected.

## M1. Vertical slice: load, list, run one task
- **Goal:** `zest` lists a Zestfile's tasks, and `zest task` runs one uncached task in a local worker, with `sh` and t-strings, its output streamed and logged, and the right exit code.
- **Modules:** `frontend/locate`, `importhook`, `transform`, `ownership`, `declarations` (tasks, `@hidden`, `TaskFailed`), `loader`, `lower` (names, docstrings, flags); `core/ir`; `session/invocation`, `fastpath` (task list); `exec/executors/local` (one worker), `protocol`, `runtime` (steps 1–3 and 5, no cache), `capture`, `sh`, `procs`, `follow`; `state/layout`, `atomic`, `fsprobe`, `logs` (writing); `platform/linux`; `surfaces/cli`, `args`, `console`, `reports`.
- **Implements:** §1 *Processes* and *Lifecycle*, including the first worker started straight after parsing; §2 *Finding them*, *Modules with stable names*, *A snapshot of the code*, *Tasks are bindable*, *Working directory*, *Declarations and ownership*; `.zest/` creation and the probe (§6); §7 *Job runtime* without the cache, live output from the log, exit codes 0, 1 and 2. J1, J2, J4, J5, J6, J7 (process groups and subreaping), J8, J9, J10, J27, J39, J48, J49.
- **Green:** `test_tasks.py` TestIntro, TestTasksAreFunctions, TestWhatIsATask, TestSeveralTasks, TestFailure, and TestReturnValues except its `--where` tests (M2); `test_hiding.py` TestUnderscoreFunctions, TestHiddenTasks; `test_sh.py` TestResult, TestExitCode, TestOptions, TestTemplateStrings, and TestOutputHandling and TestQuotingWarnings except their `--log` and f-string cases; `test_working_directories.py::test_sh_commands`.
- **Unit tests:** token classification; ownership through nested frames (a plugin function called at a Zestfile's top level, a plugin's own top level); the transformation keeps line numbers and lets `bind` work on the next line; locating the Zestfile and project root (`pyproject.toml`, `.git`, the Zestfile's directory); t-string rendering and quoting; publishing helpers; the probe on the local filesystem and on tmpfs; log framing.
- **Done when:** a task that records `os.getpid()` shows it ran outside the invoker; output appears while the task runs; a failing task exits 1, showing the traceback, or only the message for `TaskFailed`; an unknown task exits 2.
- **Risks and spikes:**
  - Spike: output capture. Either fds 1 and 2 go into a pipe that a thread in the worker frames into the log, or they go straight to the log file and only `sh` writes framed records. The log must mark `quiet` output and carry warnings (R10, R11).
  - Spike: the import hook with cached bytecode, for nested directories and directory names that aren't identifiers.
  - Workers must not hold the invoker's stdout and stderr, or the harness's `communicate()` waits for them (R15).

## M2. Parameters and types
- **Goal:** command-line values reach tasks converted, errors and suggestions come before anything runs, and `--where` prints default output locations.
- **Modules:** `frontend/types`, `values`, `callbacks` (choice functions); `core/encoding`, `locations`; declarations for `@parameter`, `Unkeyed`, `bind` and `*args`; `surfaces/reports` (`--help`, the list's Parameters section); `surfaces/completion` (the `__complete` protocol for parameter names and choices only).
- **Implements:** §3 (raw values, conversion, canonical encoding, values pickled once per invocation); §4 *Runs* (the location hash); §8 *Fast paths* for `--help` and `--where`. J13, J15, J16; the protocol of J43.
- **Green:** `test_tasks.py` (all); `test_parameter_types.py` (all); `test_parameters.py` TestKeyValue, TestParametersThatCantBeSetOnTheCommandLine, TestErrors, TestUnkeyed, TestAliases, TestPassThrough; `test_shared_parameters.py` TestConversion, TestDocstring, TestChoicesFunction, TestConflictingDefinitions.
- **Unit tests:** encoding (equal values give equal bytes; `1`, `1.0`, `True`, `"1"` and `Path("1")` all differ; dict and set order; enums; the same bytes under any `PYTHONHASHSEED`); a converter per type, including `Optional`, `Union`, `list[...]`, `Literal`, `Enum`, the spellings of `bool`, and `Path` against the current directory and against the Zestfile; "did you mean"; the choice display; location hashes ignore `Unkeyed` values.
- **Done when:** a bad value exits 2 before any work starts; `--help` says where each value came from; `zest task --where` prints one absolute path and starts no worker.
- **Risks:** reading parameter types without `inspect` or `annotationlib` on the fast path (R18).

## M3. The graph: needs, each, choose and failures
- **Goal:** tasks link into a graph of runs, values flow down links, fan-outs and choices expand, results reach dependants, and a failure stops what depends on it.
- **Modules:** `core/expand`; `core/decide` (evaluate, run and unknown only); `core/check` (structural errors); `frontend/points`, `callbacks` (`each(lambda ...)`); `exec/scheduler` (the event loop with one worker); `surfaces/console` (failure chains and rerun commands); `surfaces/reports` (`--plan` with `× 3` and `× ?`).
- **Implements:** §3 value flow; §4 *Runs* and *Expansion*, with every fan-out over a task's result deferred, because there is no cache yet; §5 *One decision function* in part; §7 *Failures* and `--keep-going`. J14, J17, J18, J38 (failures).
- **Green:** `test_dependencies.py` all but `TestDeclaredGraph::test_count_is_known_when_values_come_from_a_source` (M4), `TestDeclaredGraph::test_count_is_known_when_values_come_from_a_cached_task` and `TestWhenADependencyFails::test_failed_point_is_not_cached_but_the_others_are` (M6), and `TestNeeds::test_task_from_another_zestfile` and `TestTasksLinkExplicitly::test_task_with_the_same_name_in_another_zestfile_does_not_link`, which use `include` (M10); `test_fanout.py` TestMapping, TestKeysAndLookup, TestCombinations, TestEachArguments, TestResultShape, and TestSweepingOwnParameter all but `test_the_default_sweep_is_cached_per_point` (M6); `test_parameters.py` TestOneSetOfValuesPerInvocation all but `test_value_reaches_tasks_in_included_zestfiles` (M10), and TestCommandLineParametersIncludeDependencies; `test_cli_session.py` TestFailureMessage.
- **Unit tests:** expansion over plain specs: the value order of §3, a shared dependency is one run, runs that differ only in `Unkeyed` values stay two, combinations, a self-sweep with and without a value, `choose`, deferred nodes, mapping keys; the scheduler's failure handling with a fake executor.
- **Done when:** `--plan` shows `prove × 3` for a list and `prove × ?` for a task's result; a failed run's dependants are not run; the invocation exits 1 with the chain and the rerun command.
- **Risks:** named-tuple keys must unpickle in workers and in later invocations; mapping order must be the order of the swept values.

## M4. Sources
- **Goal:** static and dynamic sources, evaluated in local workers once per invocation, feeding parameters, `each` and dependants.
- **Modules:** `frontend/declarations`, `globbing` and `loader` (static and plugin sources, the names a worker finds them by); `frontend/lower` (identities, locators, what a source can't declare); `core/expand` (`each` over a source, a task's own sweep over a source, sources with `needs`); `session/invocation` (lifecycle step 6, `--plan` and `--where` evaluating sources, printing a named source's result); `exec/runtime` (a source's directory, absolute `Path`s in results).
- **Implements:** §2 *Declarations and ownership* for objects made by plugins, including their identities and how a worker finds them; §4 *Expansion* from sources; lifecycle step 6; "Sources always go to local workers" (§7). J3, J8.
- **Green:** `test_hiding.py` (all); `test_sources.py` except the tests that need the cache to find a dependant up to date (M6), the completion tests in TestTopLevelRunsOnEveryInvocation and TestSourceOnlyEvaluatedWhenNeeded (M17), and anything that uses `include` (M10); `test_dependencies.py::TestDeclaredGraph::test_count_is_known_when_values_come_from_a_source`; `test_source_evaluation.py` and `test_static_sources.py`.
- **Unit tests:** a static source's paths are absolute, in argument order and sorted within each argument, with each failure of the evaluation named; locators for unnamed declarations lead a worker to the same object as in the invoker; a source shared by two tasks is one run; a source declaring what a source can't is refused.
- **Done when:** a shared source is evaluated once per invocation, in a worker, in its Zestfile's directory, and isn't listed.
- **Risks:** a worker finding an unnamed source by its link path. Sources are evaluated one at a time until M11 brings the worker pool.

## M5. Outputs and write checks
- **Goal:** tasks get output directories, `Scratch` and `@creates` paths; `out` is emptied safely before a run; conflicting writers are found before anything runs.
- **Modules:** `core/locations` (templates, `{hash}`), `core/pathtrie`, `core/check` (outputs, reads against writes); `state/manifests` (writing, "being written"); `state/restore` (emptying with rescue only); `exec/runtime` (step 1, and the `@creates` and pickling checks of step 4).
- **Implements:** §4 *Checks before anything runs* (outputs, reads against writes); §6 *Output manifests* (the writer's side); §7 *Job runtime* steps 1 and 4 in part. J13, J20, J36 (emptying).
- **Green:** `test_outputs.py` TestOutputDirectory, TestDirectoryIsUnique, TestUnkeyedNotPartOfName, TestOutputsDeclaredUpFront, and the cases of TestParameterisationsSideBySide, TestEmptiedBeforeTheRun, TestTemplates, TestScratch, TestReturnValuesPicklable and TestOneWriterPerFile that don't need the cache (M6) or the `scratch-dir` setting (M10), without the `@modifies` case of TestOneWriterPerFile (M8); `test_creates.py` without the cases that need the cache (M6); `test_working_directories.py::test_creates_paths` and `::test_output_templates`.
- **Also:** the read set includes the paths a source lists. A static source that covers a path a task writes isn't ordered after that task, so it is an error. `**` in a static source doesn't go into its own Zestfile's template directories or `zest-out`, in the walk and in the check alike, and `exclude=` leaves paths out of both. The messages follow §4: they say why the overlap is unsafe, suggest narrowing the read, and suggest `needs` only where it is the fix. A source evaluated during execution is checked when it finishes, against every write in the graph, before its dependants start.
- **Unit tests:** the path trie (same path, nesting, the hash-clash wording); reads against writes with and without a path in the graph; the wording of each read-conflict message; a static source's `**` skipping template directories and `exclude=` in the walk and in the check; template rendering; a manifest gets a new identity on every write.
- **Done when:** two runs writing one path stop the invocation before any worker runs, naming the path; a file someone left in `out` is moved to `.zest/rescued/` with a warning.
- **Risks:** the exit code for check errors (R19).

## M6. The cache core
- **Goal:** cached runs are stored, looked up and restored with the keys of §5; history and logs make `--log` work.
- **Modules:** `frontend/codedigest` (with the f-string warning), `frontend/walk`; `core/keys`, `core/decide` (up to date, restore, reasons); `state/hashing`, `fileindex`, `entries`, `restore` (without the safety rule), `history`, `logs` (zstd), `usage` (records only), `facts`; `exec/runtime` steps 4 and 5 in full; `session/planning`; `platform/linux` clones with a copy fallback.
- **Implements:** §5 *Cache keys*, *Result digests*, *Hashing input content* (including a `Path` that names a directory, and J23's check of its listing); §6 *File index*, *Cache entries*, *History and logs*; the "ran … ago, saved …" line; the list's cached mark from declarations (§8). J19, J21, J22, J23, J24, J26, J28, J32, J33, J34, J37.
- **Green:** `test_caching.py` all but TestModifiedFileContent and the `@modifies` case of TestWhichTasksAreCached (M8), and TestPlanAndWhy (M9); `test_test_tasks.py` (all); `test_sh.py` (all); `test_outputs.py` TestRestoredAsAUnit and the cases of TestParameterisationsSideBySide, TestEmptiedBeforeTheRun, TestTemplates, TestScratch, TestReturnValuesPicklable and TestOneWriterPerFile that need a cached run, a restore or `--rerun`; `test_creates.py` `test_is_cached`, `test_deleted_file_is_restored`, `test_each_parameterisation_cached_separately`, `test_file_is_in_place_when_dependants_run` and `test_unmodified_creates_file_restore_needs_no_force`; `test_cli.py` TestRerunFlag; `test_caching_location.py` TestCacheDirectoryContents, TestClearingAndMoving, and TestProjectRoot except its `include` case (M10).
- **Unit tests:** the file index (a matching stat isn't read; a same-size rewrite within the timestamp granularity is hashed again; two writers merge; a changed inode or device is a miss); the entry format (single file and directory forms; first stored wins; `--rerun` replaces); publishing fails on an existing name; lookups read only the header; restores keep permissions, symlinks and empty directories; component maps and their diffs; the canonical walk (sets, dicts, dataclasses, `Path`s collected); the code digest ignores comments, docstrings and formatting, follows helpers transitively, and covers `@parameter` and fingerprint functions; decide's table for these outcomes.
- **Done when:** a second invocation of a cached task finds it up to date without starting a worker for it; editing a docstring doesn't rerun it, editing a helper does; a result whose input changed while it ran isn't stored, and a warning says so.
- **Risks and spikes:** a spike on the entry format and on clones in the development container (overlayfs and tmpfs don't clone); racily clean files (R14); fingerprint digests after a restore (R12); the code digest of a cached task that no Zestfile owns covers its body, the helpers in its module and the name and version of the plugin distribution it comes from (`importlib.metadata`) when it is installed, else the digest of its module's file. History is keyed by the keyed values only (§6, J34), which `test_cli.py::TestLogFlag` relies on.

## M7. Restore safety and manifests
- **Goal:** restores never destroy what Zest can't give back, planning reads one manifest per location, and `local=` outputs work.
- **Modules:** `state/restore` (the rule and `--force`); `state/manifests` (reading, for up to date and hash clashes); `state/entries` (`local=` digests); `core/decide` (manifests when planning, stats when executing); `exec/scheduler` (restores on the I/O pool).
- **Implements:** §6 *Output manifests* in full, the restore rule and `local=` outputs of *Cache entries*; the "up to date" row of §5. J25, J36, J37.
- **Green:** `test_outputs.py` TestRestoreNeverOverwritesYourWork except its `@modifies` case (M8); `test_cache_size.py` TestLocalOutputs; `test_cli.py` TestForceFlag except the "runs alone" case (M11); `test_caching_location.py` TestSharedByInvocations.
- **Unit tests:** every case of the restore rule; a "being written" manifest is never up to date; hash clashes judged by the values behind a location (R3); an entry that disappears during a restore is a miss.
- **Done when:** after a hand edit to an output and a revert of the inputs, `zest task` stops with an error naming the file, and `--force` replaces it.
- **Risks:** an eviction by another invocation in the middle of a restore.

## M8. `@modifies`
- **Goal:** a `@modifies` task applies its change at most once to any state of its files.
- **Modules:** `state/modifies`; `core/decide` (the `@modifies` outcomes); `core/check` (two `@modifies` runs matching one file); `exec/runtime` (before and after states, stored as an ordinary entry).
- **Implements:** §6 *`@modifies` records*; the `@modifies` outcomes of §5; `@modifies` write sets in §4's checks. J29.
- **Green:** `test_modifies.py` (all); `test_creates.py` (all); `test_caching.py` TestModifiedFileContent and TestWhichTasksAreCached; `test_outputs.py` TestOneWriterPerFile and the `@modifies` case of TestRestoreNeverOverwritesYourWork; `test_working_directories.py::test_modifies_paths`.
- **Unit tests:** decide over recorded states: a *before* state restores its *after* state; an *after* state is skipped, and wins over another record's *before* state; a mix is completed; a mix whose *after* files were evicted, or that could be completed more than one way, stops with an error.
- **Done when:** running `fmt` twice applies the change once; reverting one file applies it to that file only.
- **Risks:** the directory a pattern starts from (R2). This milestone brings the conflict in R1 into view.

## M9. Introspection: `--plan`, `--why`, `--log`, `--where`, `--what`
- **Goal:** the read-only flags answer from the same decision function and records as execution.
- **Modules:** `session/planning` (facts in batches), `session/fastpath`, `surfaces/reports`, `state/facts`, `state/history` (component maps), `state/manifests` (walking up from a path).
- **Implements:** §5 *One decision function* for `--plan` and `--why`, which evaluate sources as lifecycle step 6 does (a failed source without `--keep-going` gives no table, and with it shows the source as failed and what depends on it as not run); `--log` following the manifest (§6); §8 *Fast paths* for `--what` and `--log`. J18, J34, J44.
- **Green:** `test_cli.py` TestPlanFlag, TestWhyFlag, TestLogFlag, TestWhereFlag, TestWhatFlag; `test_caching.py` TestPlanAndWhy (and with it the file); `test_outputs.py` TestWhere.
- **Unit tests:** reasons for each outcome; `--why` names the file, parameter, dependency or "code"; `--where` over a deferred fan-out lists what it can and exits non-zero (J44).
- **Done when:** a test that plans and then runs over a matrix of states finds the same outcome for every run; `--why` and `--log` work after the entry is deleted.
- **Note:** `--cache` moves to M15, which keeps the per-task totals it reads.

## M10. Settings, presets, includes and paths
- **Goal:** settings from five places; presets and `zest.local.toml`; includes, prefixes and `path:task`; paths relative to the right directories.
- **Modules:** `frontend/settings`; `frontend/values` (presets, `zest.local.toml`, prefixes for includes); `frontend/loader` (includes, nested names, each Zestfile's own context, the root Zestfile for settings only); `frontend/locate` (`-C`, `path:task`); `surfaces/args`.
- **Implements:** §2 *Finding them*; §3 *Settings*, presets and prefixed values. J11, J14.
- **Green:** `test_presets.py`, `test_include.py`, `test_working_directories.py`, `test_parameters.py`, `test_shared_parameters.py`, `test_dependencies.py`, `test_caching_location.py`, `test_outputs.py` (all); `test_cli_session.py` all but `TestTaskList::test_marks_the_cached_tasks_only` (R1); `test_outputs.py` TestScratch's `scratch-dir` case; `test_settings.py` TestPrecedence, TestWhereTheyAreRead, TestEnvironmentNames, TestSizes; `test_cli.py` TestHelpFlag, TestListFlag, TestDirectoryFlag, TestWarnings, TestZestDoesntAskQuestions.
- **Also:** the Zestfiles a static source's Zestfile includes, and the `output-dir` setting, add to the output locations its `**` doesn't go into (§2).
- **Unit tests:** precedence across the five places; sizes (`500MB`, `20GB`, plain bytes); `ZEST_LOCAL_RESOURCES='{ mem_gb = 16 }'`; a prefix that names nothing; include names (`cbuild` as an alias, `outer.inner.build`).
- **Done when:** a setting in a Zestfile below the project root is ignored; `zest cores/cpu:build` works from any directory.
- **Risks:** `zest.local.toml` holds parameter defaults at its top level and settings under `[tool.zest]`, and is read next to each Zestfile for the first but only at the root for the second.

## M11. Parallel scheduling, resources and pools
- **Goal:** independent work runs in parallel within the CPU budget, `@uses`, `local-resources` and pools, and the console handles many runs at once.
- **Modules:** `exec/scheduler` (in full), `exec/resources`, `exec/executors/local` (the pool, up to `cpus`), the I/O thread pool; `surfaces/console` (status line, prefixes, held-back output); Ctrl-C for local work.
- **Implements:** §7 *Scheduler*, the local executor, *Output and cancellation* for local runs; the resource checks of §4. J7, J38, J40 (the local part).
- **Green:** `test_parallel.py` all but TestInteractiveTerminal (M13), with TestPoolsPerZestfile relying on M10's includes; `test_fanout.py` (all); `test_cli.py` TestJobsFlag, TestKeepGoingFlag, TestForceFlag; the `cpus` and `local-resources` cases of `test_settings.py` TestEachSetting.
- **Unit tests:** placement over fake executors (the first with room; a run too large for all of them runs alone on the first, which takes nothing new until it has started; `--force` runs alone); pools limited by the owning or including Zestfile; ordering by the typical duration still behind a run; without `--keep-going`, started runs finish and are stored.
- **Done when:** with `-j 2`, two one-CPU tasks overlap and a third waits; Ctrl-C exits 130 and leaves no process of the run alive.
- **Risks:** `--force` for limits other than CPUs (R13); CPUs on test machines (R20); the status line appears only on a terminal.

## M12. Executors and farm jobs
- **Goal:** template and Python executors run work as `zest._job` jobs through the shared filesystem; `--on` and `@runs_on` choose executors; Ctrl-C cancels jobs.
- **Modules:** `exec/executors/template`, `python`; `exec/protocol` (spec and result files); `zest/_job.py`; `exec/follow` (farm logs); `exec/resources` (executor capacities, `max_jobs`, pools across executors); cancel markers.
- **Implements:** §7 *Executors*, the farm side of *Job runtime*, *Output and cancellation*; required executors in §4. J4, J40, J41.
- **Green:** `test_executors.py` all but TestInteractiveOnAFarm (M13); `test_cli.py` TestOnFlag; `test_settings.py` (all).
- **Unit tests:** template rendering (R8); the header check rejects other protocol versions and other project roots; the Python executor's threads (one for `submit`, `cancel` and `close`, one per `wait`).
- **Done when:** `fake-farm` runs a job whose result reaches a local dependant; the submit command's exit code is the task's; Ctrl-C records `fake-farm.cancelled` and exits 130.
- **Risks:** the job's exit status (R7); placeholders for amounts a run doesn't declare (R8); farm output delayed by network filesystems (J39) can't be seen locally.

## M13. Interactive runs
- **Goal:** interactive tasks get the user's terminal through a pseudo-terminal, are never cached, and their dependants aren't either.
- **Modules:** `exec/executors/interactive`; `exec/capture` (the pseudo-terminal copied into the log); `surfaces/console` (holding output back); `core/decide` (interactive runs and their dependants); `core/check` (J42).
- **Implements:** the interactive parts of §5 and §7. J39, J42.
- **Green:** `test_interactive.py` (all); `test_executors.py` TestInteractiveOnAFarm (and with it the file); `test_parallel.py` TestInteractiveTerminal (and with it the file).
- **Unit tests:** decide for interactive runs and their dependants; the J42 error; choosing the interactive route for each kind of executor.
- **Done when:** input typed under `zest_tty` reaches the task; without a terminal, a tool that reads input gets end-of-file.
- **Risks:** input typed before the run starts (R9); window size and Ctrl-C passed through to the task.

## Room left for claims and the tidy-up
Claims and the tidy-up come after the rest is stable, because they change when work happens, not what it produces. Earlier milestones leave room for them:
- `core/decide` has the `WAIT` outcome from M3, and the scheduler can put a run back to waiting and decide it again (M3, M11).
- The worker or job, not the invoker, stores the entry and writes manifests and the result (M6), so it can release its claims straight after. Work items carry a list of claims, empty until M14.
- Knowing when every process of a run has stopped (M1, M11) is what lets the invoker release claims of work it saw stop.
- Claims and restores both go to the I/O thread pool (M7, M11). The event loop never blocks on either.
- `.zest/live/` and the invocation id exist from M1; the runtime's loop around an item has a place for a heartbeat thread and claim checks (M1, M12).
- A `@modifies` run reads its files' state only after the point where claims will be taken (M8).
- A writer touches a listing, log or snapshot it reuses, and every record names what it refers to (M6), so the tidy-up's grace period and reference checks have what they need.
- Usage records are written at the end of every invocation from M6, so totals can be folded later.

## M14. Claims
- **Goal:** concurrent invocations don't write the same place at once, and don't repeat each other's cached work.
- **Modules:** `state/claims`, `state/live`; `exec/scheduler` (claims on the I/O pool, waiting, deciding again on release, following the holder's log); `exec/runtime` (heartbeats, checks before the task starts and at every heartbeat, release after storing); `core/decide` (`WAIT`); `surfaces/reports` (`--plan` names the holder).
- **Implements:** §6 *Claims*; the claim rules of J7 and J40. J30, J31.
- **Green:** no integration test waits on a claim; every file must stay green. New tests in `tests/concurrency/` (section 6).
- **Unit tests:** sorted order and nesting markers; one winner for a take-over marker; liveness with a fake clock and a fake process table (boot ID, PID namespace, start time, a stopped process counts as alive); a run that took over discards its result when the old heartbeat moves.
- **Done when:** two invocations of one 4-point sweep split the points, and both end with all four results; the claim of a holder killed with SIGKILL on the same machine is taken over at once, and from another "machine" after the timeout.
- **Risks:** a pattern directory that contains `zest-out/` (R2); testing the 60-second timeout (R17).

## M15. Eviction, `--cache` and the tidy-up
- **Goal:** the cache stays under `cache-size`, `--cache` shows usage, and housekeeping runs detached.
- **Modules:** `state/usage` (per-task totals), `state/evict`, `state/tidy`, `zest/_tidy.py`; `session/invocation` (eviction at the end, starting the tidy-up); `surfaces/reports` (`--cache`); `--clear`.
- **Implements:** §6 *Usage, eviction and the tidy-up* and the size rule of *Cache entries*. J35.
- **Green:** `test_cache_size.py` (all); `test_cli.py` TestCacheFlag.
- **Unit tests:** worth (time to recreate ÷ size, halved per week since last use); sizes rounded up to blocks, headers included; eviction down to 80%; logs charged and removed in the right order; two tidy-ups racing fold each usage record once; the grace period against live invocations; `--clear` keeps `@modifies` records.
- **Done when:** after a run that takes the cache over its size, `--cache` shows it under the low-water mark, and `--log` and `--why` still answer for the evicted runs.
- **Risks:** eviction must record what it removed (R4); when the first tidy-up is due (R5); detached processes and the harness's pipes (R15).

## M16. pytest plugin
- **Goal:** `pytest` collects `@test` tasks from Zestfiles and runs them through Zest's scheduler.
- **Modules:** `surfaces/pytest_plugin`, `session/pytest_session`, `zest.mark` in the declarations.
- **Implements:** §8 *pytest plugin*. J46, J47.
- **Green:** `test_pytest_plugin.py` (all).
- **Unit tests:** item IDs such as `Zestfile.py::sim_passes[seed=3]`; marks from `zest.mark` and `@pytest.mark`; outcomes (failed; an error naming the dependency, reported in full once).
- **Done when:** `pytest -m nightly` selects by mark; a dependency failure is reported in full once; Zest's own suite runs normally with the plugin installed.
- **Risks:** the plugin is loaded into every pytest run in the environment (R16). The tests use `runpytest_subprocess`, so state doesn't leak between them, but one pytest process can hold sessions for several project roots, one after another, each with its own import-hook state.

## M17. Completion
- **Goal:** tab completion for bash, zsh and fish through `zest __complete`.
- **Modules:** `surfaces/completion`; `surfaces/cli` (dispatch before any other import).
- **Implements:** §8 *Completion*. J43.
- **Green:** `test_cli.py` TestCompletionsFlag, TestTabCompletion (and with them the file); `test_sources.py` TestTopLevelRunsOnEveryInvocation (and with it the file).
- **Unit tests:** candidates for partial task names, parameter names and choices; `Path` values completed relative to the current directory; candidates containing a tab or a newline are left out.
- **Done when:** the bash script completes through the test's `_tab_complete`; each script passes `bash -n`, `zsh -n` and `fish -n` where those shells are installed.
- **Risks:** zsh and fish may be missing on CI machines.

## M18. Fast-path performance
- **Goal:** the responsiveness targets hold on Linux.
- **Modules:** whatever profiling shows; likely `frontend/importhook` (bytecode), `core/expand` and `core/decide` (per-run cost), `state/facts` (batched reads) and `state/fileindex`.
- **Implements:** §8 *Fast paths*; the *Performance budget* in architecture.md's constraints; justifications §7. J45, J48.
- **Green:** no new integration tests; `tests/fastpath` and `tests/bench` pass.
- **Done when:** the benchmarks in section 6 meet the targets.
- **Risks:** Python's cost per run in planning against the 100 µs budget; `--plan` for 10,000 runs depends on batched facts and on hashing each distinct read set once.

# 5. Test-to-milestone map
"First" is where the file's first classes turn green; "all" is where the whole file does.

| File | First | All | Last piece |
|---|---|---|---|
| `test_tasks.py` | M1 | M2 | `--where` |
| `test_hiding.py` | M1 | M4 | sources are hidden |
| `test_sh.py` | M1 | M6 | the f-string warning; quiet output in the log |
| `test_parameter_types.py` | M2 | M2 | |
| `test_parameters.py` | M2 | M10 | prefixes for includes |
| `test_shared_parameters.py` | M2 | M10 | scope per Zestfile |
| `test_dependencies.py` | M3 | M10 | includes; `TestDeclaredGraph::test_count_is_known_when_values_come_from_a_source` is M4, `TestDeclaredGraph::test_count_is_known_when_values_come_from_a_cached_task` and `TestWhenADependencyFails::test_failed_point_is_not_cached_but_the_others_are` are M6 |
| `test_fanout.py` | M3 | M11 | points in parallel; `TestSweepingOwnParameter::test_the_default_sweep_is_cached_per_point` is M6 |
| `test_sources.py` | M4 | M17 | completion runs the top level |
| `test_outputs.py` | M5 | M10 | `output-dir` (after restore safety in M7 and `--what` in M9) |
| `test_creates.py` | M5 | M8 | overlap with `@modifies` |
| `test_caching.py` | M6 | M9 | `--plan` and `--why` |
| `test_test_tasks.py` | M6 | M6 | |
| `test_caching_location.py` | M6 | M10 | includes |
| `test_modifies.py` | M8 | M8 | |
| `test_working_directories.py` | M1 | M10 | `-C` and includes |
| `test_presets.py` | M10 | M10 | |
| `test_include.py` | M10 | M10 | |
| `test_cli_session.py` | M10 | — | `TestTaskList::test_marks_the_cached_tasks_only` conflicts with the guide's rules for outputs (R1) |
| `test_settings.py` | M10 | M12 | `executor` and `--on` |
| `test_parallel.py` | M11 | M13 | an interactive run has the terminal to itself |
| `test_executors.py` | M12 | M13 | interactive runs on a farm |
| `test_interactive.py` | M13 | M13 | |
| `test_cache_size.py` | M7 | M15 | eviction, `--cache`, `--clear` |
| `test_pytest_plugin.py` | M16 | M16 | |
| `test_cli.py` | M2 | M17 | `--completions` and `__complete` |

# 6. Cross-cutting work
## The fast-path import test (J45)
- `tests/fastpath/test_imports.py` runs the installed `zest` with `PYTHONPROFILEIMPORTTIME=1` and reads the imported modules from stderr. It runs each command twice and checks the second, so the Zestfiles' bytecode is cached.
- Commands: `zest`, `zest --list --all`, `zest synth --help`, `zest synth --where`, `zest __complete synth w` and `zest __complete ''`.
- Never imported by these: `pickle`, `_pickle`, `subprocess`, `ast`, `threading`, `pytest`, `_pytest`, `inspect`, `dataclasses`, `annotationlib`, `concurrent.futures`, `multiprocessing`, `zest.exec.*`, and `zest.state.*`.
- `--what`, `--log` and `--cache` have their own list: they may import the `state` modules that read records, but not `pickle`. Entry headers, manifests and history records are therefore in a plain format; only return values are pickled.
- The test project imports only `zest` and the standard library. A second project uses `@pytest.mark` and is expected to import pytest, which documents the cost (J46).
- It also checks that these commands create no `.zest/runs/` directory and no cache entries.

## Benchmarks for min_reqs.md
- `tests/bench/make_project.py` writes a project at the scale of min_reqs.md: 200 source files (and a 10,000-file variant), 50 tasks across a few Zestfiles, one Zestfile of about 1,450 lines, a `top` parameter with 42 choices, a 20-point synthesis sweep feeding a summary, and sweeps of 5,000 and 10,000 points of trivial tasks. Its sources only glob or return values, because the `--plan` target leaves out time spent in external programs.
- `tests/bench/test_responsiveness.py` times the real command 20 times after a warm-up and reports the median and the maximum:
  - `zest __complete synth w`: median under 100 ms, maximum under 250 ms;
  - `zest` and `zest synth --help`: under 0.5 s;
  - `zest sim --plan` over 10,000 runs: under 2 s with everything up to date, and with nothing cached.
- Micro-benchmarks in the same directory track the per-run budget: decide, key and one header lookup plus one manifest read together under 100 µs per run; checking 10,000 files' stats against the file index; hashing 300 MB; clone against copy.
- They run on Linux, on a local disk, with files in the OS cache. They are marked `bench`, so the default test run skips them, and they print a table to compare between commits.

## Concurrency and filesystem tests
All in `tests/concurrency/`, using several real processes.
- **Atomic publishing:** many processes publish the same entry at once; exactly one wins, every reader sees either nothing or a complete entry, and nothing is left in `tmp/` once the writers have finished. The same for manifests, history files and the file index (a lost update only costs a rehash).
- **Claims:** processes that want overlapping, nested and disjoint paths, in random sets, never hold overlapping claims at once and never deadlock; a holder killed with SIGKILL is taken over by exactly one waiter; a holder stopped with SIGSTOP past the timeout and then resumed makes the run that took over discard its result.
- **Eviction and restore:** an entry evicted during a restore counts as a miss and corrupts nothing; two evictions at once remove a little more than needed at worst.
- **Tidy-up:** two tidy-ups fold each usage record once; nothing that a live invocation may reuse is removed.
- **Behaving like NFS, locally:**
  - `state` makes its filesystem calls through a small object, `os` by default, which tests replace with one that injects faults: stale `stat` results for a while (attribute caching), an exclusive create that reports `EEXIST` after it succeeded (a retransmitted request), delayed visibility of a rename, and `ESTALE` on a file that was replaced.
  - A second "machine" is a process given a different boot ID and PID namespace through the same object, so the cross-machine liveness path runs.
  - An optional job, on a Linux machine where mounting is allowed, runs the concurrency tests and a slice of the integration suite with the project on a loopback NFSv3 mount with long attribute caching.
- **The probe (J27):** it passes on ext4, tmpfs and overlayfs, and fails against an injected filesystem whose rename or hard link replaces an existing name.

## Platform adapters
- **Linux, first and complete:** clones with the `FICLONE` ioctl and a plain copy when it fails; `prctl(PR_SET_CHILD_SUBREAPER)` through `ctypes`, in workers and in the invoker only, never on the fast path; process groups and `os.pidfd_open` for stopping and waiting; boot ID from `/proc/sys/kernel/random/boot_id`; the PID namespace from `/proc/self/ns/pid`; process start time from `/proc/<pid>/stat`; pseudo-terminals with `pty.openpty` and `os.login_tty`.
- **macOS, stubbed:** `clonefile` through `ctypes` with a copy fallback; process groups without subreaping (an accepted risk, J7); boot time from `sysctl`; the Time Machine exclusion. Anything not yet written raises an error that names the platform and the operation.
- **Windows, stubbed:** one module whose functions raise, so `zest` stops at start with a clear message. The adapter's operations are the ones Windows will need: job objects, a non-replacing rename, block cloning on ReFS, and the pseudo-console.
- The adapter's operations: `clone_file`, `become_subreaper`, `start_in_group`, `stop_tree`, `wait_stopped`, `boot_id`, `pid_namespace`, `process_start_time`, `is_alive`, `open_pty`, `exclude_from_backup`.

## Errors and exit codes
- Exit codes are those of §7 and J49: 0 on success; 1 when a task or source fails; 2 for a usage error; 130 after Ctrl-C. Lower layers raise typed errors carrying plain data (`UsageError`, `CheckError`, `RunFailed`), `surfaces/cli` maps each to one exit code, and a unit test checks that every error class has a code.
- Errors go to stderr, starting with `error:`, the first line saying what is wrong and the next what to do: "did you mean" suggestions, `--force`, or a rerun command. Warnings start with `warning:` and don't change the exit status. Zest never reads the terminal to ask a question.
- Failure chains follow the guide's example: `check_timing → synth (top=alu width=16) failed`, then `rerun with: zest synth top=alu width=16`.
- `NO_COLOR` turns colour off and `COLUMNS` sets the width, as the harness expects.

# 7. Risks and open points
## A test that contradicts the guide
- **R1. `test_cli_session.py::TestTaskList::test_marks_the_cached_tasks_only`** against §4 *Checks before anything runs* ("Reads against writes"), and against the guide itself. The test runs `zest synth fmt cmodel.build` and expects success. `synth` reads `rtl/soc.sv` through `design_files`, and `fmt` is `@modifies("rtl/**/*.sv")`, with no path between them in the graph. Zestfiles.md's *Rules for outputs* makes that an error ("a task reads files that another task writes, and neither depends on the other"). The fix belongs in the test, which only needs each task to have run once: run `fmt` in an invocation of its own that finishes before the next starts. Two invocations at once would not be a fix, because they aren't checked against each other.

## Open points
- **R2. The directory a `@modifies` pattern starts from** (§6 *Output manifests* and *Claims*). §6 gives `rtl/` for `rtl/**/*.sv`, but not the rule for `VERSION`, `data.txt` or `*.sv`. The longest prefix without wildcards, and the file itself for a pattern without any, would fit the examples. If it is the Zestfile's directory, the claim contains `zest-out/` and so nests with every output claim in the project. Whether an invocation's own claims exclude each other isn't said either; §4's checks already stop its own runs writing the same place.
- **R3. The values behind a location's hash** (§6). For hash clashes to be real, the values recorded must be those the location depends on: the values a template names, plus those its `{hash}` covers. Otherwise runs that share a template directory would report a clash that isn't one.
- **R4. Eviction and the size check** (§6, J35). The size is the totals plus the bytes stored since. Unless eviction also records what it removed, for example in its usage record, every later invocation sees the cache as over its size and ranks every entry again.
- **R5. The first tidy-up** (J35). "A day since the last one" has no start when there was no last one. Counting from when `.zest/` was created would keep a detached tidy-up out of tests that delete, copy or move `.zest/` right after creating it.
- **R7. The job's exit status** (§7). `test_executors.py::TestTemplate::test_the_submit_command_waits_and_its_exit_code_is_the_tasks` needs `zest._job` to exit non-zero when its task fails. §7 only says the job writes its result. How the invoker reports a submit command that fails without writing a result (the job never ran) is open too.
- **R8. Template rendering** (§7). The plan renders through `/bin/sh -c`, with `{command}` as `shlex.join` of the job command and other values quoted, and `{cpus}` defaulting to 1. A placeholder for an amount the run doesn't declare, such as `{mem_gb}` for a task without `@uses(mem_gb=...)`, isn't covered; an error before anything runs is suggested.
- **R9. Interactive input** (§7). Without a terminal, the run gets `/dev/null` as stdin and no pseudo-terminal (`test_interactive.py::TestWithoutATerminal::test_a_tool_that_reads_input_gets_none`). With one, the tests type straight after starting `zest`, so the invoker must not read or discard terminal input before the interactive run starts: no `TCSAFLUSH` when it changes terminal modes.
- **R10. Warnings from workers** (§7 step 2 sends stderr to the log). The quote warning from `sh` and the run's other warnings have to reach the invoker's stderr as `warning:` lines: as framed log records the console prints, or in the result envelope.
- **R11. The log format.** `sh(quiet=True)` output is in the log but isn't displayed, so a log is framed records (stream, quiet flag, warnings, time), not raw bytes. Spike in M1: a pipe read by a thread in the worker, or direct writes with framing only from `sh`.
- **R12. Fingerprints after a restore** (§5, §6). The file index records fingerprint digests for files "written by a task with a fingerprint function". `test_caching.py::TestFingerprint::test_called_once_for_each_output_file_with_its_path` expects exactly two calls, so a restore must record the entry's fingerprint digests against the restored files' stats, without calling the function.
- **R13. `--force` over a limit other than CPUs** (§7 *Placement*). §7 describes only a run with too many CPUs running alone. `test_parallel.py::TestTasksThatDontFit::test_force_runs_it_on_its_own` uses a pool, so the same rule is needed for any resource.
- **R14. Racily clean files** (J33). Tests rewrite same-size files straight after an invocation (`v1` to `v2`), often in place, so the inode doesn't change. Use nanosecond timestamps and the stamp file in `.zest/`; Linux updates timestamps at clock-tick granularity, so this case is common, not rare.
- **R15. Detached processes and pipes.** The harness waits for end-of-file on `zest`'s stdout and stderr. Workers, jobs started locally and the tidy-up must not keep them open: their own pipes or `/dev/null`, a new session for the tidy-up, and `close_fds`.
- **R16. The plugin in every pytest run.** It must do nothing unless it collects a `Zestfile.py`, and must leave pytest's own loop in place when there are no Zest items. Under pytester there is no `pyproject.toml` or `.git`, so each Zestfile's own directory is its project root.
- **R17. Testing claim timeouts** (J31). Take-over between machines waits 60 seconds, and J31 rejects a timeout setting. Unit tests use a fake clock; multi-process tests either wait the real 60 seconds under the `slow` mark, or use a private test hook. Choosing between them is open.
- **R18. Fast-path imports on Python 3.14.** Measured on 3.14.6: `dataclasses` imports `inspect`, `dis`, `tokenize` and `ast`, and `annotationlib` imports `ast`. Steps 1–4 must not (§1). So declaration objects and everything the fast path reaches are `__slots__` classes or `NamedTuple`s; parameters come from code objects, `__defaults__` and `__kwdefaults__` rather than `inspect.signature`; and types come from `__annotations__`, with `annotationlib` only when a name isn't defined yet. Loading a Zestfile whose bytecode isn't cached needs the transformation, and so `ast`; whether the first command after an edit counts against the rule is open.
- **R19. The exit code for errors found before anything runs** (J49): output conflicts, resources, required executors, `@modifies` mixes, and a restore stopped by the restore rule. "Usage error" may or may not cover them. The tests only require non-zero. Suggested: 2 for anything found before a run starts, 1 once execution has started.
- **R20. Toolchain and machines.** Python 3.14 isn't in the container by default; `uv python install 3.14` works, and CI must do the same. The tests assume at least two CPUs; `os.process_cpu_count()` gives 4 here.
- **R21. Processes left behind by a task** (§7, J7). A run has ended only when all its processes have stopped. A task that starts a daemon and returns would never end, unless the worker stops what is left once the body returns. The architecture says the worker "can find and stop" them, not whether it does so after a successful return. Stopping them, with a warning, is suggested.
- **R22. The code digest's reach** (§2). "Helpers and classes it refers to, followed transitively" needs a rule for names reached through closures, default arguments, decorators and class bodies. A spike in M6 should settle it against the tests in `test_caching.py` TestCodeChanges.

# 8. Effort
| Milestone | Effort |
|---|---|
| M0 Toolchain and skeleton | S |
| M1 Vertical slice | L |
| M2 Parameters and types | L |
| M3 The graph | L |
| M4 Sources | M |
| M5 Outputs and write checks | M |
| M6 The cache core | L |
| M7 Restore safety and manifests | M |
| M8 `@modifies` | M |
| M9 Introspection | M |
| M10 Settings, presets, includes and paths | M |
| M11 Parallel scheduling, resources and pools | L |
| M12 Executors and farm jobs | L |
| M13 Interactive runs | M |
| M14 Claims | L |
| M15 Eviction, `--cache` and the tidy-up | M |
| M16 pytest plugin | M |
| M17 Completion | S |
| M18 Fast-path performance | M |

**Critical path:** M0 → M1 → M2 → M3 → M4 and M5 → M6 → M7 → M11 → M12 → M14 → M15 → M18. M6 needs both M4 (source results are key components) and M5 (outputs). Claims need farm jobs (M12), because a job releases its own claims, and the tidy-up needs claims (M14), because only one runs at a time and it removes claims whose holders have stopped.

**Off the critical path:** M8, M9 and M10 can proceed beside M11 once M7 is done (M10 only needs M3). M13 follows M12. M16 needs M11 and M12. M17 needs M4 and M10, and can be done at any point after them. The J45 test exists from M0, so M18 is tuning, not rescue.

# Architecture
This is how Zest is built. What Zest does is in [Zestfiles.md](Zestfiles.md) and [details.md](details.md), why it does it in [decisions.md](decisions.md), and the requirements and responsiveness targets in [min_reqs.md](min_reqs.md). The constraints the implementation has to meet are at the end of this file, under [Constraints](#constraints). The reasons for the choices below, and the alternatives that were rejected, are in [architecture-justifications.md](architecture-justifications.md), which also lists the [choices the other docs leave open](architecture-justifications.md#9-choices-where-the-docs-are-silent).

# Principles
1. **A task runs the same way everywhere.** One job runtime runs every task and source, from plain data plus pickled values, and leaves its outputs, result, log and cache entry on the filesystem. Local runs and farm jobs differ only in how the runtime is reached and how it reports back.
2. **The invoker decides; workers run task code.** The `zest` process resolves parameters, builds the graph, computes keys, looks entries up, restores and schedules. Task and source bodies never run in it. It runs only the small callables that resolution needs.
3. **The cache is correct on its own.** Everything under `.zest/` is published by an atomic rename or exclusive create, so a reader sees all of a record or none of it, and anything incomplete counts as a miss. A result is stored only if what it read stayed the same while it ran. Concurrent invocations, farm jobs and eviction can cost a rerun, but can't produce a wrong result.
4. **Plain data at the core.** The graph, planning and hashing take and return ids, strings, bytes and numbers, never Python objects from Zestfiles, so they can move to a faster language later.
5. **Each command pays only for what it uses.** Listing, `--help` and tab completion load Zestfiles and nothing more: no hashing, cache, sources or worker processes. `--where` evaluates only the sources that a requested task sweeps one of its own parameters over, and only when the command line leaves those values open.
6. **Platform differences sit behind small adapters:** cloning files, atomic publishing, starting and stopping process trees, terminals and pseudo-terminals. Linux comes first, then macOS, then Windows.

# 1. Shape
## Processes
Zest is one Python package that runs as five kinds of process.

| Process | Started by | What it does |
|---|---|---|
| **Invoker** | the user (`zest ...`), or pytest through the plugin | Parses the command line, loads Zestfiles, resolves parameters, builds the graph, plans, schedules, looks up and restores cache entries, and owns the terminal. It never runs a task or source body. |
| **Local worker** | the invoker: `<python> -m zest._worker` | Runs tasks and sources on the local machine, one at a time, many per worker, for the length of one invocation. |
| **Job** | an executor: `<python> -m zest._job <spec>` | Runs the work in a spec file on another machine, or an interactive run locally. Stores results straight into the project's cache. |
| **Tidy-up** | the invoker, when one is due: `<python> -m zest._tidy` | Runs detached after the invocation has finished, and does the cache's housekeeping (§6). |
| **Completion** | the shell: `zest __complete WORD...` | The fast path only: loads Zestfiles and prints candidates. |

`<python>` is the invoker's own interpreter, and `<spec>` an absolute path. Workers, jobs and the tidy-up start through private modules, so the `zest` command line carries no internal words. Completion is the one exception: it goes through `zest`, because the shell has to reach the same Zest the user runs, and `__complete` can't clash with a task, because task names can't start with `_`.

## Layers
Dependencies point down only; `core` and `state` don't depend on each other. Each layer is a subpackage.

```
 surfaces   cli · console · completion · pytest_plugin
 session    one invocation: wires the layers below together
 exec       scheduler · resources · executors · job runtime
 frontend   loader · declarations · values · settings           Python objects live here
 core       IR · expansion · checks · decide · keys             plain data in, plain data out
 state      hashing · file index · manifests · cache · history · claims    paths and bytes
```

- **frontend** turns Zestfiles into a plain-data description of tasks (the IR), and answers callbacks that need Python: converting a value, calling an `each(lambda ...)`, evaluating `@uses` amounts.
- **core** never sees a Python object from a Zestfile, only task specs, canonical value encodings and digests.
- **state** owns everything under `.zest/` and the output locations' bookkeeping. It hashes files, and answers in batches the facts the core needs about runs.
- **exec** moves work to where it runs and results back.
- The entry points are thin. The `zest` console script reaches `cli`. `zest._worker` and `zest._job` reach the job runtime, which uses the loader, values and `state`, but never the CLI, console, session or scheduler. `zest._tidy` reaches `state` only.
- `zest/__init__.py` is the public API that Zestfiles import. It holds inert declaration objects and imports nothing heavy; `sh` and the runtime load on first use.

## Lifecycle of an invocation
1. **Parse** the command line. Tokens are classified by shape: `--flag`, `key=value`, `prefix.key=value`, `path:task`, `task`, and everything after `--`.
2. **Locate** the Zestfile (the nearest one at or above the current directory, or the one named by `path:task`) and the project root.
3. **Load** the Zestfiles: execute them as modules and collect their declarations.
4. **Answer fast-path commands** and stop: the task list, `--help`, `--where`, `--what`, `--log`, `--cache`, `__complete`. These work on the *task* graph (which tasks link to which, and which parameters are free), not on runs, so they need no sources. The exception is `--where`, which expands the requested runs and evaluates the sources a task sweeps its own parameter over, because the locations depend on their results.
5. **Expand** the requested tasks into a graph of runs, resolving and converting parameter values.
6. **Evaluate sources**: every source that needs no task, on local workers and before any task runs, and then expand the fan-outs whose values come from sources or cached tasks, including a task's own sweep over a source. A source that needs a task is evaluated during execution, once that task is done. `--plan` and `--why` do this step too. A source that fails stops the invocation before any task runs, unless `--keep-going` is given, which carries on with what doesn't depend on it.
7. **Check** before anything runs: parameters, output conflicts, resources, required executors.
8. **Plan** (`--plan`, `--why`): print and stop. Otherwise **execute**: the scheduler decides each run just before it would start, and restores it, finds it up to date, waits for it, or dispatches it.
9. **Finish**: write the usage record and the file index; evict if the cache is over its size (§6); close executors; start a tidy-up if one is due; exit 0 on success and non-zero on any failure or usage error.

Steps 1–4 hash no files, evaluate no sources, start no processes, don't import `pickle`, `subprocess`, `ast`, `threading` or `pytest`, and don't open the cache, apart from the commands whose job is to read it (`--what`, `--log`, `--cache`). The one other exception is `--where` for a task that sweeps one of its own parameters over a source: it evaluates the source, so it starts a worker and loads what the worker protocol needs. When the command will go past step 4, the invoker starts its first local worker straight after step 1, so the worker's start-up overlaps steps 2–5.

# 2. Loading Zestfiles
## Finding them
- The Zestfile is the nearest `Zestfile.py` at or above the current directory (after `-C`). Only its tasks, and those of whatever it includes, are loaded. `zest dir:task` loads `dir/Zestfile.py`, relative to the current directory, instead.
- The project root is found from that Zestfile's directory, as the guide describes: the nearest `pyproject.toml`, else the directory containing `.git`, else the Zestfile's own directory.
- Settings and executors declared in the project root's Zestfile apply to the whole project. When the loaded Zestfiles don't include it and a command needs a setting or an executor, the root Zestfile's top level is executed for its declarations only; its tasks aren't loaded.

## Modules with stable names
Each Zestfile is executed as a module named from its path relative to the project root, under a virtual package in Zest's own namespace that Zest's import hook serves (for example `zest.zestfiles.cores.cpu`). The hook maps those names back to files, so a pickled value whose class a Zestfile defines unpickles in any process whose project is at the same path: a worker, a farm job, or a later invocation reading the cache.

## A snapshot of the code
The invoker records the exact source of every Zestfile it executed, by digest, in `.zest/code/`. Workers and jobs execute that snapshot, not whatever is on disk when they start, so a farm job that starts an hour later, after the user has edited the Zestfile, still runs the code its cache key was computed from. Bytecode is cached there too, validated like Python's own, so Zestfiles aren't recompiled on every invocation and no `__pycache__` appears next to them.

## Tasks are bindable from the line they're defined on
The loader compiles each Zestfile with a small transformation that wraps every top-level function whose name doesn't start with `_` in an implicit decorator. So `small_synth = synth.bind(width=8)` works on the next line, even when `synth` has no decorator. Line numbers don't change, no names are injected, and the code digest is computed from the original source.

## Working directory
Code from a Zestfile always runs with the Zestfile's own directory as its working directory: the top level while it loads, `@parameter` functions and choice functions, `each(lambda ...)`, and task and source bodies. The invoker sets the directory around each call it makes; workers set it per task. A source that no Zestfile owns runs in the project root. Zest's own code uses absolute paths only.

## Declarations and ownership
- Decorators and calls such as `source(...)`, `include(...)`, `pools(...)` and `executor(...)` only record what they were given. Nothing is analysed while a Zestfile loads.
- Every declaration object records its **owner**: the Zestfile whose module body is the nearest module-level frame on the stack when the object is created. So `rtl = sv_sources(top="soc")` at a Zestfile's top level belongs to that Zestfile, even though a plugin's function made the object, while a source created at a plugin module's top level belongs to no Zestfile, even when a Zestfile's import triggered it.
- After a Zestfile executes, its tasks and sources are the names in its namespace (not starting with `_`) bound to functions it defines, task and source objects it owns, and tasks handed out by an `include` object it owns. Anything else, such as an imported function or source, or a source bound to a name that starts with `_` or to no name, can be used in `needs(...)` but isn't listed and can't be run by name.
- A task's **full path** is the absolute path of its owner Zestfile plus its own name there. It identifies the task in the cache. A name that re-exports a task from an include, such as `cbuild`, is an alias of the same task.
- A source gets its full path the same way when its Zestfile binds it to a name at its top level, even a name that starts with `_`. A source that no Zestfile owns and that its module binds to a name at the module's top level has the path of that module's file plus the name, whichever Zestfile needs it, so it is one source for every Zestfile in an invocation. Any other task or source, such as one in a list or made inside a function, takes the full path of the first task or source whose link reaches it, in the order its owner Zestfile declares them, followed by the link: `lint.cfg` for the parameter `cfg` of `lint`, `build.needs[0]` for the first decorator `needs`, `flow.impl.fpga` for a branch of a `choose`, `regress.runs.seed` for a parameter that a link sweeps. A worker follows the same links from the named task, so it finds the object the invoker lowered.
- A source takes its parameter types from its own Zestfile's `@parameter` definitions and its own type hints. A source that no Zestfile owns uses its own type hints only.
- A static source records its patterns, `allow_empty` and `exclude`. The places its `**` doesn't go into are directories named `zest-out`, and the output locations of its owner Zestfile and of the Zestfiles that one includes: the `output-dir` location next to each, and the `Out` template of each task those Zestfiles bind to a name, with its fields standing for part of one name. They come from those Zestfiles' declarations only, which are loaded whenever the owner is, so the invoker and a worker list the same files. A source that no Zestfile owns skips `zest-out` and the `output-dir` location at the project root.
- `bind` makes a new, listed task that is the original task with some parameter values fixed. Its runs are runs of the original task, so they share its cache entries and output directories.

## Lowering to the IR
When a command needs more than names and docstrings, each task is lowered into a **task spec**: plain data holding its identity, kind and flags, its parameter slots (name, type, default, keyed or not, and role: value, `needs`, `Out`, `Scratch`, `*args` or `Interactive`), its links (target, fixed values, `each`, `choose`), its declared outputs (template, `@creates`, `@modifies`, `local=`), `@uses`, `@runs_on`, `version` and its code digest.

The **code digest** is a hash of the function body's syntax tree, without comments, docstrings, formatting or positions, plus the digests of the Zestfile helpers and classes it refers to, followed transitively. A task's `@parameter` functions and its fingerprint function count as helpers it refers to. Digests come from one pass over each Zestfile's syntax tree, memoized in `.zest/code/` by the Zestfile's digest, and are computed only when a task runs or a key is needed. The same pass finds f-strings with values passed directly to `sh`, and the warning is shown for every task that runs one. `sh` itself warns about quotes around t-string values when it renders them.

# 3. Values
- **Raw values** come from the command line (`key=value`, `prefix.key=value`), the chosen preset, the `zest.local.toml` next to each Zestfile, and defaults in the code. A `Path` from the command line is made absolute against the directory `zest` was run from; a `Path` default against its Zestfile's directory.
- **Values flow down links.** For each parameter of a run, the value is the first of: a value fixed by the link or by `bind`; a prefixed command-line value for that task or its Zestfile; the value the dependant resolved for a parameter of the same name; then the task's own chain (command line, preset, `zest.local.toml`, default). So `top=alu` reaches the whole chain, a sweep point reaches the dependency it selects, and a dependant's own `seed` gives it a single result.
- **Conversion** to each parameter's type happens once, in the invoker, before anything runs, with the type hints and `@parameter` definitions of the Zestfile that owns the task. Errors (unknown names, bad values, missing values, unused prefixes, a value for a parameter that can't take one) are reported then, with "did you mean" suggestions from the same choice lists that `--help` and completion use. Each origin is recorded for `--help`.
- **Canonical encoding.** The core receives each value as a canonical encoding of its raw, typed form (for a `@parameter`, the argument the function takes). Output-directory hashes, run identities and cache keys are built from these encodings. The keys also carry the code digest of each `@parameter` function involved, and the `Path`s inside converted values count as inputs like any others.
- **Tasks receive the converted value.** Work items carry converted values, pickled once per invocation and shared between the items that use them. Only a value that can't be pickled is carried raw and converted again where the task runs.

## Settings
Settings are read lazily, only when a command needs one, from the five places in the guide's order: flags, `ZEST_*` environment variables (table values written as TOML inline tables), `[tool.zest]` in the project root's `zest.local.toml`, `settings(...)` in the project root's Zestfile, and `[tool.zest]` in its `pyproject.toml`. Executors and pools are declarations, collected while Zestfiles load.

# 4. The graph
## Runs
A **run** is a task with one parameter assignment: every value the run receives, including `Unkeyed` ones, plus the values of every parameter in its dependencies that isn't fixed by code inside that closure. Two requests for the same run are one run, so a shared dependency runs once and a shared source is evaluated once. Two runs that differ only in `Unkeyed` values stay two runs, and so conflict over their output directory rather than being silently merged.

The output directory of a run is `zest-out/<task>/<hash>/` next to its Zestfile (or under `output-dir`, or its template). `<hash>` is 12 hex characters of a hash over the keyed part of its parameter assignment, which includes the free parameters of its dependencies, with a `Path` counted by its path; a template's `{hash}` covers the values the template doesn't name. It depends on parameter values only, so it is known before anything runs, without sources or the cache.

## Expansion
Starting from the requested tasks, expansion follows links and creates runs:
- `needs` links create a run of the target with the values that flow down to it.
- `choose` picks its branch from its parameter's value.
- `each` creates one run per value, or per combination. A task that sweeps its own parameter by default expands the same way unless a value is given.
- The dependant receives a single result if it fixes the swept parameter, and a mapping otherwise, as the guide describes. The mapping's keys are named tuples whose class Zest makes from the swept parameters' names and serves from a module of its own, so they pickle like any other value.

`each` values come from a list, from a function of parameters (called in the invoker), from a source (once it is evaluated), or from a task. The result of a source or task has to be a list, a tuple or a range; any other result fails the fan-out with a message naming both ends. A value that appears twice is one point. A task that sweeps one of its own parameters over a source gets its points when step 6 has evaluated the source, which has to need no task. For a task whose result is in the cache, the values come from the cache entry, and the expansion is tied to that entry's result digest: if the task's result at execution differs, the fan-out is expanded again and its new points are checked. A task that will run anyway, or has no entry, leaves the fan-out as a **deferred node**: `--plan` shows it as `× ?`, and it expands when the producing run finishes. That is the only way the graph changes during execution, and only in the points of a fan-out declared up front.

## Checks before anything runs
- **Outputs.** Every run's write set (output directory, `@creates` paths, files matched by `@modifies`) goes into a path trie. Two runs writing the same path, or one inside the other, is an error naming the path, and says so when it is a hash clash. Two `@modifies` runs that match the same files are an error too.
- **Reads against writes.** Each distinct read set (`Path` values, including defaults, and paths in the results of source functions) is checked against the trie once. A `Path` that names a directory reads everything below it. A run that reads what another run writes, without a path between them in the graph, is an error.
- **Static sources against writes.** A static source isn't ordered after any task, so one whose patterns cover a path a task writes is an error. This check also stands for the files a static source lists once evaluated, which its patterns cover, so a conflict gives one error. A pattern **covers** a path when it could match that file, or a file inside a directory that is written whole, judged on names alone so that the answer is the same before and after the files exist. The skipped output locations (§2) and `exclude` patterns take part, so `**/*.sv` doesn't cover a template directory of its own Zestfile, or `build/x/` with `exclude=["build/**"]`.
- **The messages** say why the overlap is unsafe and suggest narrowing the read first. For a run given a directory that contains a write: Zest can't tell which files a tool reads inside a directory, so give the run only what it reads (a narrower directory or a list of files from a source), or add `needs` if it should read those outputs. For a file read or a read inside another run's output: add `needs`. For a static source: the pattern could list files that the task writes; narrow the pattern or add `exclude=` (not for files a task modifies, which are usually the files the source is meant to list), and, for a file the task creates or modifies, write a `@source` that takes the task with `needs` if the source should list it.
- A source that depends on a task is evaluated during execution, and is checked when it finishes, against every write in the graph, before its dependants start: a conflict fails the source.
- These checks cover one invocation. Runs in two invocations at once aren't checked against each other; claims order writers only (J30), and J23 finds some of what a reader saw change after it ran.
- **Resources.** Each run's `@uses` amounts are checked against the executors in use and the pools that apply to it. A run that no executor or pool could ever take is an error naming the run and the resource, unless `--force`. A `required=True` run with none of its executors in use is an error, and so is an interactive one whose executors have no interactive command when `local` isn't among them.
- Points of a deferred fan-out go through the same checks, against everything already in the graph, before any of them starts.

# 5. Deciding what happens to a run
## One decision function
A single function in the core decides what happens to a run, from facts about it. `--plan` and `--why` call it before anything runs, when some facts are still unknown. The scheduler calls it again for each run just before the run would start, when the facts are complete. Because both use the same function, `--plan` shows what execution does, and says where it can't know yet.

| Outcome | When |
|---|---|
| evaluate | sources, every invocation |
| up to date | the entry for this key exists, and the run's output locations hold it: by their manifests when planning; by every file's stat, and no extra files, when executing |
| restore | there is an entry for this key, and its outputs can be put back safely |
| run | not cached, no entry for this key, `--rerun`, `@always`, interactive, or downstream of an interactive run; with the reason |
| wait | another invocation holds a claim on what the run would write (§6); `--plan` names it |
| unknown | the key depends on a run that hasn't finished; `--plan` says which |

Every run in the graph gets an outcome, including runs upstream of a cached result, so after an invocation every output location in its graph matches the current inputs. `@modifies` runs have their own outcomes (restore the *after* state, skip, complete a mixed state, run, or stop with an error), decided the same way from the recorded states (§6).

## Cache keys
A cache key is a digest of a **named component map**:
- the task's full path, and the version of Zest's key format;
- the code digest (which covers the task's helpers, `@parameter` functions and fingerprint function) and `@cached(version=...)`;
- the keyed parameter values, including pass-through `*args`;
- the absolute output locations;
- for every input value (parameters, sources, dependency results), the content digest of each `Path` in it;
- the result digest of each dependency and source.

A `@modifies` run's key leaves out the state of its files; the records under that key say which states it has seen (§6). The map is kept in the run's record, so `--why` compares the current map with the map of the last run with the same keyed values, and names the file, parameter, dependency or code that differs.

## Result digests
A run's **result digest** is what its dependants' keys see. It combines a digest of the return value, the digests of its output files (or what its fingerprint function returns for each), and its `@modifies` *after* state.

The return value's digest is a canonical walk of the value, done by the worker or job that produced it: containers in order, sets in an order independent of hashing, other objects through the pickle reduce protocol. The same walk collects every `Path` the value contains, so a dependant's key can include their contents.

## Hashing input content
Input content is hashed in the invoker when a run is about to start, not when sources are evaluated, because another run in the invocation may change those files first. Hashing goes through the file index (§6), so unchanged files aren't read again. A `Path` inside a dependency's output location takes its digest from that dependency's result, so a large output is hashed once, by the job that made it. A file written by a task with a fingerprint function gets its fingerprint digest by whatever route it is read, such as a source's glob, because the file index records it (§6). Within an invocation, the content digest of a value is memoized, and the memo is dropped when a run that declares writes to one of the value's paths finishes.

A `Path` that names a directory is hashed as the sorted list of every file below it, with each file's relative name and content digest, so adding or removing a file changes it. The walk includes names that start with `.`, follows links to directories without going around a loop, and includes other runs' output locations, because the tool reading the directory is opaque. It leaves out the project's `.zest/` directory and the run's own declared writes, which aren't its inputs (J23).

# 6. State and storage
## `.zest/`
```
.zest/
  .gitignore  CACHEDIR.TAG              (and a Time Machine exclusion on macOS)
  cache/<task>/<key>                    one entry: a file, or a directory if it has large outputs
  modifies/<task>/<key>/                the states each @modifies run has seen; never evicted
  logs/<run>                            run logs, compressed
  history/<task>/<assignment>           the latest run of each keyed parameter assignment
  claims/                               what is being written right now, and by whom
  live/                                 heartbeats of running invocations and runs
  state/files                           file index: stat → content digest (and fingerprint digest)
  state/outputs/<location>              one manifest per output location
  state/listings/<digest>               large key components, such as a source's file list
  state/tasks/<task>                    per-task totals: size, time saved, typical duration
  code/                                 Zestfile snapshots, bytecode, code digests and warnings
  usage/                                one record per invocation, until the tidy-up folds it in
  rescued/                              files Zest didn't write that it found in an `out` it emptied
  tmp/  trash/                          things being written or deleted
  runs/<invocation>/                    work items, results, live logs and the cancel marker
```
`<task>` is a digest of the task's full path; the full path itself is in each record. Every file is written under a temporary name and moved into place, by a rename or, where the name must not already exist, by an exclusive create or hard link. Nothing is written in place, and no operating-system file locks are used. When `.zest/` is created, Zest checks that its filesystem gives these operations the atomic, non-replacing behaviour the cache relies on, and stops with an error if it doesn't.

## File index
Like git's index, the file index maps a path's size, modification and change times, inode and device to its content digest (sha256). A file whose stat matches is not read again. A file modified within the timestamp granularity of when it was hashed is hashed again next time, judged by a timestamp from the same filesystem, not the local clock. For files written by a task with a fingerprint function, the record also holds the fingerprint digest, which keys use instead of the raw one. The index is a memo, so concurrent invocations merge into it with write-and-rename, and a lost update only costs a rehash.

## Output manifests
For each place a run writes (an output directory, an `@creates` path, or the directory a `@modifies` pattern starts from), Zest keeps a manifest in `.zest/`: the run and entry it holds, the parameter values behind its location's hash, and the stat and digest of each file Zest put there.
- Manifests let planning check a run's outputs with one read, let restores tell files Zest wrote from files someone edited, and answer `--what`, which walks up from a path to the nearest location with a manifest.
- **A writer replaces the manifest before it writes**, with one that says the location is being written, and writes the real one when it has finished. Every manifest has a fresh identity, so a location whose run failed or stored nothing never looks up to date, and a reader can tell that a location changed by reading one file.
- A manifest names an entry only if the run that wrote the location stored it. A run that finds different values behind its location's hash reports a hash clash.

## Cache entries
- An entry holds a header (full task path, parameter values, result digest, size, time to recreate, and references to its log and listings), then the pickled return value, digests of `local=` files, the run's key components, and the outputs: files, symlinks, empty directories and permissions. Lookups and planning read only the header. Small output files are kept inside the entry, so an entry is a single file when all its outputs are small, and a directory when it has large files, which are kept separately so they can be cloned.
- **Storing:** the entry is written under `tmp/`, with large outputs cloned there (copy-on-write where the filesystem supports it, a plain copy otherwise), and then published at `cache/<task>/<key>`: a file by a hard link, a directory by a rename. Both fail if the name exists, and then the new entry is discarded: the first one stored wins. `--rerun` replaces the existing entry instead.
- **Published entries are never rewritten.** Only their modification time changes, which is their last use. Restoring an entry and finding a run up to date both count as uses.
- **Looking up** reads the header of `cache/<task>/<key>`, if it exists, and checks that its task and parameter values match; a mismatch is a hash clash and counts as a miss.
- **Restoring** writes the small files, clones the large ones into place (never hard links), and writes the manifest. A file at the destination is replaced or removed only if its manifest shows Zest wrote it and it is unchanged, or it matches the `@modifies` *before* state being restored over and that state's files are stored. Otherwise the restore stops with an error naming the file, unless `--force`. An entry that disappears during a restore, because another invocation evicted it, is a miss.
- **`local=` outputs** aren't stored. A hit needs the local copies to match the digests in the entry.
- **Size:** an entry is charged its size on disk, including its header and the rounding of each file up to whole blocks, so `cache-size` limits what the cache really uses.

## `@modifies` records
A `@modifies` run's key leaves out the state of its files. Under that key, each run that changed the files records its *before* and *after* states (the digests of every matching file, as one set), one record per *before* state, first one stored wins. The records are tiny and are never evicted, not even by `zest --cache --clear`, so a change is never applied twice, however old it is. The *before* and *after* files themselves are stored as an ordinary entry, which can be evicted.

The decision compares the current files with these records, as the guide describes:
- a *before* state is restored to its *after* state, or the task runs if those files were evicted;
- an *after* state is skipped, and wins when the same state is also another record's *before* state;
- a mix of one run's states is completed. A mix whose *after* files were evicted, or that could be completed in more than one way, stops with an error naming the files, because running the task would apply the change twice to some of them;
- anything else runs.

## History and logs
Each run, cached or not, failed or not, makes a **run record**: its key components, outcome, start time and duration, and a reference to its log. Large key components, such as the per-file digests behind a source's result, are stored once in `state/listings/` and referred to by digest.
- **Logs** are compressed with zstd and stored once, in `logs/`. The entry and the history record of a run both refer to the same log.
- A stored run's record goes inside its cache entry, and is what the "ran … ago, saved …" line reads.
- **History** keeps one small file per parameter assignment, leaving out `Unkeyed` values as the output location does, and each run replaces it with its own record. `--why` reads it, so it works for failed runs and after eviction. The tidy-up removes assignments that haven't been used for several weeks.
- **`--log`** shows the log of the run whose entry is in the output location now, found through the location's manifest, and otherwise the latest run of that assignment from history.

## Usage, eviction and the tidy-up
- Each invocation writes one usage record at the end: the entries it used, the time each saved, and the bytes it stored. Per-task totals (size, number of entries, time saved, typical duration) are kept in `state/tasks/`, so `zest --cache`, the scheduler and the size check don't read every entry.
- **Eviction** runs at the end of an invocation when the cache's size (the totals plus the bytes stored since) is over `cache-size`. It ranks entries by worth (time to recreate ÷ size, halved per week since last use) and moves the least worthy to `trash/` until the cache is under a low-water mark, so it is rare. Logs count towards `cache-size` too: a log goes when nothing refers to it, and if the cache is still over its size, the oldest logs that only history refers to go next.
- A **tidy-up** is started at the end of an invocation when usage records have piled up past a set number, or a day has passed since the last one. It runs detached, one at a time across invocations, a slice of `.zest/` at a time. It folds usage records into the per-task totals, empties `trash/`, and removes manifests of locations that no longer exist, history unused for several weeks, rescued files older than a week, and listings, logs and code snapshots that nothing refers to and that are older than every live invocation. It removes heartbeats, run directories and claims only when their processes are known to have stopped.
- Several invocations evicting at once is safe, because each step is a rename; they may only remove a little more than needed.

## Claims
Claims stop two invocations writing the same place at once, and stop them repeating each other's cached work. A claim is a lease with these rules; the mechanics are in [J31](architecture-justifications.md#j31-claims-are-leases-made-of-files-and-heartbeats).

- **What is claimed.** Everything a run or restore will write, by absolute path, in one namespace for the project: each output location; for a `@modifies` run, the directory each pattern starts from (`rtl/` for `rtl/**/*.sv`), claimed before the files' state is read; for a cached run that writes nothing, its key. Sources, and uncached runs that write nothing, claim nothing.
- **Exclusive, including nesting.** A claim on a path excludes claims on the same path and on any path inside it or containing it.
- **All or nothing, in a fixed order.** A run takes all its claims or none. If one is held, it gives back those it took and waits, so invocations can't deadlock.
- **A claim names its holder:** the invocation, the run, the machine and process, the run's parameter values, and its live log.
- **Waiting** holds none of the waiting invocation's CPUs, pools or job slots, so its scheduler carries on with other runs, and two invocations of one sweep split its points between them. A named task follows the holder's log, so its output appears as if it were running here, with a note when the holder's `Unkeyed` values differ. When the claim is released, the run is decided again: if the result can be restored, it is; otherwise the run claims the work and runs it.
- **Released only when the work has stopped.** The worker or job that ran the work stores its entry and then releases the claims, so waiters can restore at once, even if the invoker that started it has gone. If a run ends any other way, the invoker releases its claims once every process the run started is known to have stopped. A claim whose work may still be running is never released; it is left to expire.
- **Liveness.** A claim is alive while its run's heartbeat keeps changing, or, before the run has started, while its invocation's does. On the holder's own machine, the process is asked directly. From another machine, a claim is dead when its heartbeat hasn't changed for a fixed timeout, measured on the waiting process's own clock.
- **Taking over and fencing.** One waiter takes over a dead claim. A run checks that it still holds its claims before its task starts and at every heartbeat, and stops if it doesn't. A run that took over a claim discards its result if the previous run's heartbeat moves, because that run may have written into the same place.
- **The guarantee.** Two invocations don't write the same place at once, and don't both run the same cached work, unless a holder is cut off from the waiters for longer than the timeout and then resumes; the run that took over then stores nothing. [J31](architecture-justifications.md#j31-claims-are-leases-made-of-files-and-heartbeats) lists the rarer cases that aren't covered.
- `--plan` shows a claimed run as waiting, names the invocation that holds the claim, and takes no claims itself.

# 7. Execution
## Scheduler
The scheduler is an event loop on the invoker's main thread. Its events are: a run became ready, a run finished (on a worker pipe or from an executor's waiting thread), a restore or claim finished on the I/O pool, a deferred fan-out expanded, and Ctrl-C.

- **Ready queue.** A run is ready when its dependencies have finished. Ready runs are ordered by the typical duration of the work still behind them, from the per-task totals, so long chains start first.
- **Just before starting** a run, the scheduler hashes its inputs and calls the decision function. If the run would write anything, it takes the run's claims on the invoker's I/O thread pool and decides again once it has them, because another invocation may have stored the result in between. If a claim is held, the run waits and the scheduler moves on. Restores run on the same pool, so a restore never waits for a CPU slot behind a two-hour synthesis.
- **Placement.** A run's executor list is its `@runs_on` (or `local`), replaced by the `executor` setting (`--on`) unless the run is `required=True`. The run goes to the first executor in that list with room for its `@uses` amounts and under its `max_jobs`. A run that asks for more CPUs than every executor in its list has runs alone on the first, which takes no new runs until the large run has started.
- **Pools** are counted across the invocation. A run may start only if the pool's usage after starting stays within the limit of the Zestfile that owns the run, or the limit it inherits from the Zestfile that includes it.
- **Failures.** A run that fails marks everything that depends on it as not run. Without `--keep-going` nothing new starts, and runs already started finish and are stored. Successful points of a fan-out are stored either way.
- **Interactive runs and what depends on them** are always run, never looked up or stored.

## Executors
All executors implement one internal interface: start a work item with some resources, report when it ends, cancel it.

- **Local**: a pool of local workers, spawned as needed, never more than the `cpus` setting. Its capacity is `cpus` plus `local-resources`.
- **Template**: writes a spec, renders the submit command with `{command}` and the run's `@uses` amounts (`{cpus}` defaults to 1), runs it on a waiting thread, and reads the result file when it exits.
- **Python**: calls the user's object's `submit` with the job command and resources, and its `wait` on a waiting thread of its own. `submit`, `submit_interactive`, `cancel` and `close` are called from one thread, so the only overlap an executor sees is `cancel` while that job's `wait` is blocked. `close` is called at the end of the invocation.
- **Interactive** runs use the executor's `interactive` template or `submit_interactive`, or else a fresh local job process with a pseudo-terminal on the user's terminal, unless the task is `required=True` without `local` (§4).

Sources always go to local workers, even when `--on` doesn't include `local`.

## Job runtime
Local workers and farm jobs share one runtime. A **work item** is plain data plus pickled values: the task's identity and Zestfile snapshot, the parameter values, the dependency and source results, the output locations, the cache key and its components, and references to the input sets it was given (lists of files with the stats they had when hashed, each stored once per invocation). For each item, the runtime:

1. sets the working directory to the task's Zestfile directory; replaces the manifests of the run's output locations with "being written"; empties `out`, moving any file the old manifest doesn't account for to `.zest/rescued/` with a warning; and creates `Scratch` in `scratch-dir` (or `TMPDIR`);
2. points its own stdout and stderr, at the file-descriptor level, into the run's log, so output from `sh`, `print` and any child process is captured as it happens (output from `sh(quiet=True)` is marked as not for display). An interactive run gets a pseudo-terminal instead, which passes the user's typing through and copies everything shown into the log;
3. calls the task;
4. on success, pickles the return value (a failure to pickle fails the run, naming the task, whether or not it is cached), hashes the outputs (recording fingerprint digests in the file index), and fails the run if one of its `@creates` paths doesn't exist. It then checks that nothing the run read changed while it ran: the input files it was given, other than those it declared it would write, still have their stats, and its direct dependencies' output locations still have the manifests and files they had when it started. A cached run then stores its entry, unless something changed: then it warns and stores nothing;
5. writes the manifests, the result (status, return value, result digest, the paths it contains, the output digests, error and traceback) and the run record, releases the run's claims, removes `Scratch` on success (keeping it, and naming it, on failure), and restores the environment and working directory before the next item.

While an item runs, the runtime keeps its heartbeat fresh and checks its claims. A worker leads its own process group and, on Linux, is a subreaper, so it can find and stop every process a task started, including ones that detach; the invoker is a subreaper for its workers. A run counts as ended only when all of its processes have stopped.

A local worker receives items and returns results over pipes. A farm job reads its spec from `.zest/runs/<invocation>/` and writes its result next to it. The spec format allows several items per job, but this implementation submits one per job, as the guide describes. Workers and jobs check a plain header (Zest's protocol and package versions, and the project root) before unpickling anything, which catches a job started on the wrong file, or after Zest was upgraded while it waited in a queue.

## Output and cancellation
- The **console** is one writer in the invoker. It draws the status line (only on a terminal), streams the named tasks' output (prefixed when more than one is running), prints the output of other tasks when they fail, and prints restored lines, warnings, and failure chains with their rerun commands. While an interactive run has the terminal, it holds everything back.
- **Live output is read from the logs** as they are written, whether the run is in a local worker or on a farm machine over the shared filesystem. The log is the same file `--log` shows later, so what was shown and what was logged can't differ.
- **Ctrl-C** cancels every running job (`cancel` for Python executors, terminating the submit command's process group for templates, and a cancel marker in the run directory that jobs watch), stops the workers and every process their tasks started, stores nothing partial, and exits non-zero. It releases the claims of the work it has seen stop; a farm job releases its own once it has stopped. A job treats a missing run directory as a cancellation.
- **Exit codes** are 0 on success, 1 when a task fails, 2 for a usage error and 130 after Ctrl-C.

# 8. Surfaces
## Fast paths
`zest`, `--list`, `--help`, `--where` and `__complete` stop after loading (lifecycle step 4). They read declarations, docstrings, signatures and choice functions, and compute output locations from parameter values. Only `--where` evaluates a source, and only one that a requested task sweeps its own parameter over. The task list's cached mark comes from declarations (`Out`, `@creates`, `@modifies`, `@cached`, `@test`, and not `@always` or `@interactive`), not from the cache. When a location depends on a task's result, `--where` says it can't be known until that task has run, rather than running anything. `--what`, `--log` and `--cache` also stop after loading, and read only manifests, history, per-task totals or entry headers.

A project test checks which modules each fast-path command imports, pytest among them, so the import discipline doesn't erode.

## Completion
`zest --completions <shell>` prints a script for bash, zsh or fish that calls `zest __complete WORD...`. `__complete` is dispatched before anything else is imported, loads the Zestfiles, and prints one candidate per line, optionally followed by a tab and a description: task names, parameter names, choices, and for `Path` parameters, files relative to the current directory. A candidate containing a newline or a tab is left out.

## pytest plugin
The plugin registers through a `pytest11` entry point and imports nothing until it finds a `Zestfile.py`.
- **Marks.** `zest.mark` records marks on a task without importing pytest; the plugin turns them into pytest marks on the task's items, so `pytest -m nightly` works. `@pytest.mark` on a task works too.
- **Collection** loads each Zestfile with the same loader and yields one item per run of each `@test` task it owns: one per point of a test that sweeps its own parameter over a list, a function or a source (sources are evaluated for this), and one item for a test that depends on a fan-out or sweeps over a task's result, whose points aren't known until the task has run. IDs are relative to pytest's root directory.
- **Running** replaces pytest's run loop. Ordinary test items run first, through pytest's own protocol. The selected Zest items then become the requested runs of one Zest session per project root, which schedules them with its own parallelism and executors, and pytest's per-item protocol is called for each item as it finishes, with the outcome already known. Zest draws no status line under pytest.
- **Failures** don't stop other tests unless `-x` or `--maxfail` says so.
- **Outcomes:** a raising test is failed; a test whose dependency failed is an error naming the dependency, with the full report on the first such test only. Reports include the end of the log, the chain and the rerun command. A cached pass is passed and marked cached. `--zest-rerun` is `--rerun`.

# 9. Room for a faster core
Planning is reached through five interfaces, each taking and returning plain data (task specs, canonical value encodings, digests, paths). Three are in the core and two in `state`:

| Interface | In | Out |
|---|---|---|
| expand | task specs, requested tasks, raw values | runs, edges, deferred fan-outs; callbacks for values only Python can compute |
| check | runs with their write and read sets, resources | errors |
| decide | a run, its key components, facts from the state | an outcome and its reason |
| hash (`state`) | paths, the file index | content digests, tree digests |
| facts (`state`) | a batch of runs' keys and output locations | entry headers, manifests, claims and history records |

Python-only work (executing Zestfiles, converting values, running tasks, walking return values) stays outside these interfaces. Any of them can be replaced by a compiled module with the same data in and out, which covers the per-run work that dominates `--plan`.

# 10. Room for later features
| Feature in [future.md](future.md) | Where it goes |
|---|---|
| Checks that don't need tracing | The code-digest pass (syntax checks at load, including a warning when a task uses a module-level value that isn't part of its key), the job runtime (audit hooks, a `@modifies` check after a run; the `@creates` check is already there), the file index (before/after scans for undeclared writes) |
| `--check` tracing | The job runtime runs a traced item in a fresh child process instead of in the worker |
| `--strict` | The same fresh child, started in a private mount namespace or sandbox |
| Artifacts | A new kind of input node in the IR; the cache doesn't change |
| Incremental runs | A new output role that is excluded from the key and not emptied |
| A host-reserving executor | A job that reads a queue of work items from its run directory; the spec format already allows several items per job |

# Constraints
These are the constraints the implementation has to meet. [architecture-justifications.md](architecture-justifications.md#7-responsiveness-targets) shows how the design meets the responsiveness targets with them.

## Performance budget
Ball-park costs, measured on an Apple M2 with a local SSD and the files already in the OS cache:

| Work | Cost |
|---|---|
| Start Python and import the standard-library modules Zest is likely to need | 33 ms |
| Parse a 1,450-line Zestfile and hash 50 task bodies | 41 ms |
| Check 10,000 files for changes by size and timestamps | 24 ms |
| Hash 10 MB of source files | 9 ms |
| Hash a 300 MB output with sha256 (blake2b is 2.5 times slower) | 125 ms |
| Copy a 300 MB output: plain copy / copy-on-write clone | 130 ms / 8 ms |
| Compute a cache key and look it up among 500,000 entries | 8 µs |
| Check 10 output files of one task run | 22 µs |

For the example project in min_reqs.md, that gives about 50 ms for tab completion, 0.1 s for `zest` and `--help`, and 0.3–0.8 s for `--plan` over a 5,000-point sweep. Those numbers depend on the following:

- **Fast path:** listing tasks, `--help` and tab completion don't hash code, evaluate sources or open the cache, and Zest's own imports stay small.
- **No rehashing:** Zest records each file's size and timestamps, as git's index does, and only hashes files that have changed.
- **Planning budget:** `--plan` spends at most about 100 µs per task run. It relies on a manifest per output directory rather than checking every output file.
- **Hashing:** sha256, which is hardware-accelerated.
- **Copying:** outputs are stored and restored as copy-on-write clones where the filesystem supports them. The cache is in the project, so it is on the same filesystem as default output directories. Templates and an absolute `output-dir` can put outputs elsewhere, and then plain copies are used.
- **Sources:** evaluated in parallel. A source that runs a slow tool, for example to print its version, can take seconds, and it runs on every invocation.
- **Room for a faster core:** building the graph, planning and hashing sit behind narrow interfaces that pass plain data in and out, so they can later be moved into something faster, such as Rust, without major changes around them.

## Cache
- **Writes are atomic without file locking.** The cache often lives on a network filesystem shared with a compute farm, where many machines may write at once and locking is unreliable; SQLite, for one, warns against it. Writing each entry under a temporary name and renaming it into place works.
- **Entries are identified by the task's full path and its cache key.** An entry also records the parameter values behind its output directory's hash, for `zest --what` and to catch hash clashes.
- **A task is looked up when it is about to run,** as well as when planning, because its cache key depends on what its dependencies produced.
- **Input content is hashed when a task is about to run,** not when sources are evaluated. A source can list files that another task in the same invocation modifies first.

## Zestfiles
- Zestfiles are loaded as modules with stable names, so values of classes a Zestfile defines, such as a dataclass returned by a task, can be pickled and unpickled in another process or on another machine.

## Compute farms
- The implementation can assume that a user who can install Zest can manage the environment on the farm.
- Jobs are given absolute, resolved paths: the `zest` and Python executables, the project, and anything else the job needs to find.
- Farm jobs store their results straight into the project's cache, over the shared filesystem.

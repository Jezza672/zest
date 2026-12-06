# Architecture justifications
[architecture.md](architecture.md) says how Zest is built. This file says why, which alternatives were rejected, and which risks are accepted, so each decision can be challenged on its merits. Section numbers (§) refer to architecture.md.

Each entry has the decision, **Why**, **Rejected**, and where relevant **Risks**.

# 0. Ground rules
- **The implementation does what [Zestfiles.md](Zestfiles.md) and [decisions.md](decisions.md) say.** Every command, flag, setting, output format and rule in them holds. Where the docs leave a choice open, the choice is listed in [section 9](#9-choices-where-the-docs-are-silent).
- **Every detail in [details.md](details.md) holds as written**, including `zest __complete WORD...` for completion. [Section 8](#8-details-the-design-has-to-provide-for) shows which part of the design makes each of the less obvious ones true.
- **Correctness of the cache comes first**, then the responsiveness targets, then simplicity. Several decisions below (J5, J6, J16, J23, J24, J25, J29) cost a little to close a hole that would otherwise let the cache store a result under a key that didn't produce it, which decisions.md rules out ("The cache has to be correct on its own").

# 1. Processes
## J1. The invoker never runs task or source bodies
Tasks and sources run in local workers or jobs (§1). The invoker runs only Zestfile top levels, `@parameter` functions, choice functions, `each(lambda ...)` and `@uses` amounts, all of which it needs to build the graph.

**Why:**
- A task can do anything (Zestfiles.md: "Zest puts no limits on what it may do"): `os.chdir`, change `os.environ`, install signal handlers, call `sys.exit`, segfault in a C extension, or hang. In the invoker, any of those breaks the scheduler, the console and Ctrl-C handling for every other run.
- Capturing a task's output, including from child processes and C code, needs its file descriptors 1 and 2 redirected. That is per process, not per thread.
- Python code in tasks runs in parallel only across processes. Free-threaded Python isn't the default build, and tasks that parse reports or compute summaries in Python are common.
- Return values must be picklable whether or not the task is cached (decisions.md). Running every task out of process makes that rule hold by construction, and the error is the same for a local run as for a farm run (`test_uncached_task_return_value_must_be_picklable_too` is true because of this).

**Rejected:**
- Threads in the invoker: all of the above.
- In-process for local tasks and out of process for farm tasks: two behaviours for the same task, depending on `--on`, which is exactly what the picklability rule exists to prevent.

## J2. Persistent local workers, not a process per task
A local worker lives for one invocation and runs many items, one at a time (§7).

**Why:** a new process costs about 33 ms of Python start-up (architecture.md) plus importing Zest's runtime and executing the Zestfile: roughly 60–100 ms. For a 5,000-point sweep that is 300–500 CPU-seconds of overhead, about a minute on 8 CPUs. Persistent workers pay it at most `cpus` times, in parallel, and the first one starts while the invoker is still loading (§1).

**Rejected:**
- A fresh process per task: the cost above.
- A fork server that has imported the Zestfiles, forking a fresh process per task for isolation. It is cheap, and it is the model of Python's own `forkserver` start method. But the server would execute the Zestfiles' imports, and a library that starts a thread when it is imported makes forking that server unsafe. Forking without `exec` is unsafe on macOS anyway. Windows can't fork at all, so it would have needed reused workers, and Linux would behave differently from the other platforms. The job runtime can still start a fresh child for one item, which is where tracing and `--strict` plug in (§10).
- A long-lived daemon shared across invocations: workers would hold stale Zestfiles and modules, and need lifecycle management, per-checkout isolation and a socket. Sources have to be re-evaluated every invocation anyway.

**Risks:** module-level state that one task mutates is visible to the next task in the same worker. The runtime restores the working directory and environment between items, but not module globals. A task that depends on such state is already wrong, because a farm job or another worker won't share it.

## J3. Sources run in local workers too
**Why:**
- A source is a task (`@always` plus `@hidden`), so it gets the same isolation, output capture and working directory as a task (J6). Sources call `sh` and run tools: `tool_version` runs `synth-tool --version`.
- "Sources are evaluated in parallel" (architecture.md). Workers give real parallelism, including for sources that walk large trees in Python.
- Their results already have to be picklable, because dependants may run on a farm.

**Cost:** a source waits for the first worker. The worker is started straight after the command line is parsed (§1), so its start-up overlaps loading and expansion. Listing, `--help` and completion need no sources and start no worker; `--plan` and `--where` start one when a fan-out or a sweep takes its values from a source.

**Rejected:** a thread pool in the invoker, the obvious alternative. It can't give each source its own working directory, since the working directory is per process, so a dynamic source doing `Path("rtl").rglob(...)` would see the directory `zest` was run from. Its output can't be captured at the file-descriptor level per source either.

## J4. One job runtime, reached through private modules
A job runs `<python> -m zest._job <spec>`, and a local worker `<python> -m zest._worker`. `<python>` is the invoker's own interpreter by absolute path, and `<spec>` is the absolute path of a spec file in `.zest/runs/<invocation>/`. The job writes its result next to the spec and stores entries straight into the cache.

**Why:**
- **Files over a network connection back to the invoker.** Farm machines often can't open connections to the submitting machine (firewalls, NAT, separate networks), but they always share its filesystem, which the guide already requires. The executor's `wait` (or the template's waiting submit command) says when the job has ended; the invoker then reads the result file. NFS's close-to-open consistency guarantees it sees what the job wrote. No server runs in the invoker.
- **The interpreter, not the `zest` script.** The console script is only a shim around that same interpreter. Calling the interpreter directly avoids `PATH` differences on farm machines, and shebang-length limits that very deep virtual-environment paths on network filesystems can hit.
- **Absolute, but deliberately not symlink-resolved.** architecture.md asks for "absolute, resolved paths". The spec path and the project are resolved. The interpreter isn't: a virtual environment's `python` is a symlink to the base interpreter, and resolving it would start Python without the environment's packages, Zest included.
- **Same runtime as local workers.** A task behaves the same locally and on a farm, apart from the machine. Only the transport differs: pipes locally, spec files remotely.
- **Several items per job.** The spec format allows a list of items, so a future executor that reserves a host can run a queue of work through one job (future.md) without changing the runtime.
- **Private modules, not subcommands of `zest`.** Nobody types these commands; Zest builds them on every invocation. Giving them their own underscore modules keeps them off the user's command line: the only internal word `zest` accepts is `__complete`, which completion needs (J43). An underscore module is Python's usual sign for "internal, don't depend on it", and a job listed in a farm scheduler reads as internal. The protocol between the invoker and its workers can change between versions without touching the documented command-line grammar. And a worker never imports the command-line parser, the console or the planner. The tidy-up (J35) starts the same way.

**What it doesn't buy:** protection. Anyone can still run `python -m zest._job`, and a spec holds pickled data. The guard against mistakes is the check every worker and job makes before trusting its input (§7): a plain header with a marker, Zest's protocol and package versions, and the project root, checked before anything is unpickled, and a spec path inside that project's `.zest/runs/`. The version check also catches a realistic mistake: upgrading Zest in a shared environment while jobs wait in a farm queue. It isn't a defence against an attacker, and doesn't need to be: anyone who can write into `.zest/` can already change cache entries.

**Rejected:**
- Internal subcommands of `zest` (`zest __worker`, `zest __job`). The user-facing command line would carry words nobody should type, its parser would have to know the internal protocol, and every worker would import it.
- A job command that recomputes what to run from a task name and `key=value`s: the job would need to re-expand the graph, re-evaluate sources and re-hash inputs on another machine, which could reach a different answer from the invoker's. The invoker has already decided; the spec carries the decision.

## J5. Workers and jobs run a snapshot of the Zestfiles
The invoker keeps the exact source of each Zestfile it executed, and workers and jobs execute that, not what is on disk when they start (§2).

**Why:** a farm job can wait in a queue for an hour while the user keeps editing. If it executed the Zestfile from disk, it would run edited code and store the result under a key computed from the old code. Every later invocation with the old code would then restore a result that the old code never produced. Executing the snapshot closes that hole completely for Zestfiles, at the cost of a few kilobytes per Zestfile in `.zest/code/`.

**Risks:** ordinary Python modules that a Zestfile imports aren't snapshotted. They aren't part of the code digest either (Zestfiles.md: "Zest can't track every piece of Python a task might reach"), and `@cached(version=...)` is the documented remedy.

## J6. Zestfile code always runs in its Zestfile's directory
**Why:** the working directory isn't part of any cache key, so anything that depends on it would make a restored result differ from a fresh run, depending only on where `zest` was started, whether `-C` or `dir:task` was used, or which directory a farm scheduler chose. The guide already makes `source(...)`, `@creates`, `@modifies`, `Path` defaults, templates and `sh` relative to the Zestfile's directory "wherever `zest` was run from". Extending that to all Zestfile code makes it true for a task's own `open("x")` as well, without changing anything the guide says. `Path` values from the command line are still relative to where `zest` was run, because the invoker makes them absolute first.

**Rejected:** leaving the working directory as whatever the process happened to have.

## J7. A run has stopped only when every process it started has stopped
Each worker leads its own process group and, on Linux, is a child subreaper, so processes that a task's commands start and then detach (`setsid`, double forks, daemons) are reparented to the worker, which can find and stop them. The invoker is a subreaper for its workers, so a worker that dies doesn't leave its task's processes behind. When a run is cancelled, loses a claim, or its worker dies, all of its processes are stopped before the run counts as ended (§7).

**Why:** claims are handed to another invocation when a run ends (J31). If a cancelled synthesis's tool kept writing after its claims were released, the next holder would empty `out`, run, and hash the stray files into its entry. Ctrl-C's promise to cancel work needs the same thing. Killing the worker alone isn't enough: tools that `setsid` or ignore SIGTERM outlive it.

**Rejected:** cgroups. They contain everything, but need delegation from systemd or the container runtime, which many farm nodes and containers don't give an unprivileged process. They can be added later where available.

**Risks:**
- macOS has no subreaper, so there a process that detaches from the worker's process group can outlive a cancelled run.
- After a task *returns*, processes it deliberately left running are its own business, as with any build tool; Zest doesn't stop them, because an interactive task may start a viewer in the background on purpose.

# 2. Loading
## J8. Ownership is the nearest module-level frame when an object is created
decisions.md: sources and tasks belong to the Zestfile that creates them, including objects that a plugin's function creates (`rtl = sv_sources(top="soc")`), but not imported ones.

**Why:** the stack at creation time says who created the object, in every case the docs name:
- `rtl = sv_sources(top="soc")` at a Zestfile's top level: the nearest module frame is the Zestfile's, so it is owned.
- `from plugin import rtl_files`, where the plugin's own top level creates `rtl_files`: the nearest module frame is the plugin's, so it isn't owned, even though the Zestfile caused the import.
- Nested includes: the included Zestfile's own module frame is nearer, so its objects are its own.

A worker has to find an object again in a fresh process. A source bound to a name is found by that name, in its Zestfile or in the module that created it. One bound to no name is found by the links that lead to it from a named task, which the invoker and the worker read from the same declarations, so no counter has to agree between processes.

**Rejected:**
- "Created while the Zestfile was loading": a plugin imported for the first time by a Zestfile would have its module-level sources attributed to that Zestfile.
- `__module__` only: works for functions, not for objects such as sources and includes.
- Explicit registration: boilerplate, against "minimal boilerplate to do common things" (min_reqs.md).

## J9. The loader makes every top-level function a task object as it is defined
When the loader compiles a Zestfile, it wraps each top-level function whose name doesn't start with `_` in an implicit decorator. The function is then a task object from the line after its `def`. Line numbers don't change, and the code digest is computed from the original source, not the transformed one.

**Why:** the guide writes `small_synth = synth.bind(width=8)` for an undecorated `synth`, on the next line of the Zestfile. A plain function has no `bind`, and nothing can attach one between the two lines except the compiler. pytest rewrites test modules as it imports them in the same way, to rewrite `assert`. The transformation inserts no names into the Zestfile's namespace, so Zest's names are still imported explicitly (decisions.md).

**Rejected:** collecting tasks only after the whole Zestfile has run, which is too late for `bind` at the top level.

**Risks:** type checkers see a plain function, so they flag `.bind` on an undecorated task. A free function, `bind(synth, width=8)`, would avoid both the transformation and this, but the guide writes `synth.bind(width=8)`.

## J10. Module names inside Zest's own namespace, from the project-relative path
**Why:** architecture.md requires stable module names so that Zestfile classes unpickle in other processes and on other machines. A name from the project-relative path is the same on every machine that has the project at the same path, which farm use requires anyway. Putting it under `zest.` guarantees it can't collide with a real package, and pickles only need Zest's import hook, which every process that reads a cache entry or a work item has. Path segments that aren't identifiers, such as `../shared`, are escaped.

**Rejected:** names from absolute paths (long, and they need escaping of every directory); `__main__`-style or random names (not stable, so pickles break).

## J11. The project root's Zestfile is read for its settings and executors
When the Zestfiles a command loads don't include the project root's Zestfile, and the command needs a setting or an executor, the root Zestfile's top level is executed for its declarations only (§2).

**Why:** the guide reads settings from "the `zest.local.toml` and Zestfile there", at the project root. Without this, `zest` run in `cores/cpu/` would never see the root's `settings(cache_size="20GB")`, and its eviction would shrink the shared cache to the default 5 GB for everyone. An executor declared once at the root would be unknown to `--on=farm` in subdirectories. Its tasks aren't loaded, because only the nearest Zestfile's tasks are available (details.md).

**Cost:** one more Zestfile top level, from cached bytecode, for commands that need settings. Completion needs none, so it doesn't pay it.

## J12. Plain data behind five interfaces
§9: expand, check and decide in the core; hash and facts in `state`.

**Why:** min_reqs.md requires that graph building, planning and hashing can move to something faster "without major changes to the code around them". The line is drawn where Python objects stop being needed. Everything that executes or inspects Zestfile code stays in Python; everything that is arithmetic on graphs, digests and paths gets plain data. Hashing is file I/O over the file index, so it belongs in `state`. So does gathering the per-run facts that dominate `--plan` (entry headers, manifests, claims, history); the facts interface takes them in batches so that a compiled version can do them in parallel. The boundary also makes the core testable without Zestfiles.

**Rejected:**
- A core that holds Python objects, such as the decorated functions: it couldn't move without dragging Python with it.
- Hashing inside the core: hashing needs the file index, which is part of `state`, and the core and `state` are independent.

# 3. Values and the graph
## J13. A run's output hash leaves out values fixed by code inside its closure
§4: the hash covers every value the run receives (whatever its origin) plus the free parameters of its dependencies, but not values fixed by `needs(x, p=...)` or `each(...)` inside its closure.

**Why:**
- Those values are code, not parameter values. They are still in the cache key, through the dependencies' results.
- Including them would make `--help` and `--where` evaluate sources whenever a link does `each(some_source)`. architecture.md says the fast paths "don't evaluate sources", and details.md says `--where` works before the first run and runs nothing.
- It keeps each parameterisation's directory fixed, which is the point of hashing parameters (decisions.md). Otherwise `regress`'s directory would move whenever its sweep's list changed.

A task that sweeps its own parameter still gets one directory per point, because the point is a value that run receives.

## J14. How values flow down links
§3: link or `bind` value, then a prefixed command-line value, then the dependant's value, then the task's own chain (command line, preset, `zest.local.toml`, default).

**Why:** each step comes from a documented rule:
- `needs` "can also fix some of the dependency's parameters for that one link", and a `bind` value can't be overridden from the command line (details.md).
- "When `width=8` and `synth.width=16` are both given, the prefixed value wins for that task" (details.md).
- A dependant that has `seed` itself gets a single result, and `sim_passes` with `seed=3` uses the `sim` run with `seed=3` (Zestfiles.md). That needs the dependant's own value, including a sweep point or a default, to reach the dependency.
- The rest is the documented order: command line, preset, `zest.local.toml`, default.

**Risks:** a dependant's *default* reaches its dependencies too, overriding their own defaults. That is what makes sweeps and fixed parameters work, and it is shown by `--help`'s "(via ...)" origins.

## J15. Runs that differ only in `Unkeyed` values are different runs
A run's identity in the graph includes its `Unkeyed` values; its output directory's hash, its cache key and its history leave them out (§4, J34).

**Why:** if one invocation reaches `synth` with `jobs=4` through one link and `jobs=8` through another, merging them into one run would silently give one of the two dependants a value it didn't ask for. As two runs, they write the same output directory, so the conflict check reports it before anything runs, naming the directory, which is what the guide says happens to "two runs of one task" that "would write the same file or directory".

**Rejected:** merging them, choosing either value.

## J16. Values are converted once, in the invoker, and the conversion's code is in the key
The invoker converts every value (§3). Work items carry the converted values, pickled once per invocation. Only a value that can't be pickled is converted again where the task runs. Each `@parameter` function's code digest is part of the keys of the runs whose values it converts (J22).

**Why:**
- **The key has to describe what the task received.** The guide says "whatever the function returns is the value that tasks receive", so a task's result depends on the function's code, not only on its argument. Changing `Board(clock_mhz=100)` to `125` in a `@parameter` function must rerun `synth`, but the raw value `"small"` hasn't changed and neither has `synth`'s body.
- **Converting on every machine would make results depend on the machine.** The guide's own `board` example checks that the board "isn't available on this machine". Run again on a farm node, the same function could fail there, or return a different object, while the key claimed the result was the same. Converting once means every run of one invocation receives the same object, wherever it runs.
- The invoker converts everything anyway, so that errors are reported before anything runs (details.md).

**Cost:** pickling the converted values, once per distinct value per invocation. Items refer to them rather than copying them, so a large object isn't written into every spec.

**Rejected:**
- Converting again in every worker: the problems above.
- Requiring `@parameter` results to be picklable, and failing before anything runs when one isn't. The docs don't require it, so an unpicklable one is converted again where the task runs, with the risk above for that value only.
- Keying on a digest of the converted value: a canonical walk of an arbitrary object can fail or be unstable, and tasks are already keyed by their code, not by their behaviour.

## J17. A fan-out over a task that has to run first is a deferred node
**Why:** Zestfiles.md says the count shows as `× ?` and is worked out when the values are known. A deferred node is the minimal way to do that: the graph's shape is declared up front, and only the number of points is filled in later. The new runs go through the same checks (conflicts, resources) when they appear.

**A fan-out expanded early from a cached entry is checked again** when its producer's result is known, because the producer can still run (its inputs changed after planning, or another invocation's entry was evicted). Its points are tied to the entry's result digest; a different digest at execution expands it again. A producer that will run anyway (`--rerun`, `@always`) leaves the fan-out deferred from the start, so `--plan` doesn't show points that are about to change.

**Risks:** a conflict among those points can only be reported once the producer has finished.

## J18. One decision function for `--plan`, `--why` and execution
**Why:** if planning and execution decided separately, `--plan` would eventually disagree with what happens. With one function, `--plan` differs from execution only where a fact was unknown or has changed since planning: a run another invocation finished or claimed in between, or an output edited by hand, which execution checks file by file (J25).

# 4. Caching
## J19. Cache keys are named component maps
**Why:** `--why` has to name "the file, parameter, dependency or code that changed". A bare digest can't do that. Keeping the map in each run's record makes `--why` a comparison of two maps, and keeps it working after eviction (details.md: `test_why_still_works_after_eviction`). Large components, such as the per-file digests behind a source's result, are stored once per distinct result and referred to.

Pass-through arguments (`*args`) are among the keyed values, in order: they reach the tool's command line, so they change what it does.

## J20. Absolute output locations are part of the key
**Why:** outputs often contain their own absolute path (decisions.md). Moving them, through the `output-dir` setting or a changed template, must not restore an entry made at the old place, which a fresh run wouldn't reproduce. The code digest covers only the function body and its helpers (J22), so a template change would otherwise be invisible.

## J21. A return value's digest is a canonical walk, not its pickle
**Why:**
- Pickle bytes for the same value differ between processes: a `set` of strings is pickled in iteration order, and string hashing is randomized per process. Downstream tasks would rerun for no reason.
- The walk has to happen anyway, to find the `Path`s inside a value, whose content is an input to dependants (Zestfiles.md: "The content of any `Path` it receives, whether from a parameter, a source or a dependency").

**Rejected:** fixing `PYTHONHASHSEED` in every worker and job. It means controlling the environment of every farm job, and changes the environment of user code.

## J22. The code digest covers the body and the Zestfile helpers it refers to
This includes classes defined in the Zestfile, the task's `@parameter` functions (J16) and its fingerprint function.

**Why:**
- This is the documented rule ("the function's body ... and the Zestfile helpers it calls"). A task that builds a `SimResult` depends on its definition.
- A `@parameter` function is a helper whose result the task receives.
- A fingerprint function decides the producer's result digest, which is what its dependants' keys see. If fixing a fingerprint that stripped too much changed no key, entries would keep digests computed by the old function, and the dependants the fix was meant to rerun would keep being restored. With the function in the producer's key, the producer runs once more after the edit and records digests made by the new function. Producers that need fingerprints are generators, which are usually cheap.

**Rejected:**
- **Including decorators and the signature:** every part of them that affects results is already a key component: defaults through values, templates through output locations (J20), `needs` through results, `version` directly. Including them would rerun a two-hour synthesis because `@uses(cpus=16)` changed.
- **Including module-level constants**, and following names into the project's other Python files. It would catch more edits, but the guide says a task reruns *only* for the listed reasons, and `@cached(version=...)` is the documented remedy for code Zest doesn't track. Widening the rule would rerun expensive tasks in cases the guide says it won't. A warning when a task refers to a module-level value that isn't part of its key fits the load-time checks in future.md (§10), without changing what reruns.
- **Mixing the fingerprint's code into the producer's result digest instead of its key:** it avoids rerunning the producer, but two entries whose stored fingerprints the old function made equal would still look equal after the fix.

## J23. What a run read is checked again after it runs
After a run, the job runtime checks that the input files it was given, other than those it declared it would write, still have the stats they had when they were hashed, that each directory it was given as a `Path` still lists the same files, and that its direct dependencies' output locations still have the manifests and files they had when it started. If anything changed, it warns and stores nothing, and its own location's manifest names no entry (§7).

**Why:**
- architecture.md hashes inputs just before a run starts. A long run (or one waiting in a farm queue) can read a file the user edits meanwhile, and its result would then be stored under a key for content it didn't see.
- **Dependencies' outputs need the same check.** Claims stop two writers, not a writer and a reader (J30). In the guide's decorator form, `@needs(generate_headers) def build()` reads `src/generated/*.svh` without receiving a `Path` to them. If the user edits the generator and runs `zest generate_headers` in a second terminal while `build` compiles, the headers change under `build`, and `build`'s key holds the *old* headers' digest. Storing it would poison the cache: after a revert, a build of mixed headers would be restored. The same happens when two parameterisations share a template directory and another invocation restores the other one into it.
- **Any Zest writer replaces a location's manifest before writing** (J25), and a manifest is read by opening it, which NFS revalidates with the server. So one read per location catches a writer on any machine. Comparing the listed files' stats as well catches hand edits.
- **A directory is compared by its listing too.** A file added below a directory that a run was given, such as an output another invocation writes into `zest-out/`, changes no stat of a file the run was given, so only the listing shows it.
- **Declared writes are left out.** A `@modifies` run changes its before-state files by design, and a run's own outputs aren't its inputs.
- **Detecting is enough for the cache.** The run that read mixed content still finishes, and its output directory holds what it made, as it would without Zest; nothing wrong is stored, and the next invocation runs it again.

**Cost:** proportional to what the run was given, which a run normally reads anyway: one `stat` per input file and per file in its dependencies' locations, plus one read per location. A run given 10,000 files pays about 25 ms locally. Work items refer to input sets, each stored once per invocation, so specs stay small however many runs share a set.

**Within an invocation**, a value's content digest is memoized and dropped when a run that declares writes to one of its paths finishes. Re-checking every path for every run before it starts would be about 200 paths × 10,000 runs × 2.4 µs ≈ 5 s, more than the whole `--plan` budget. Dropping the memo on declared writes is sound because a task that reads another's outputs must depend on it, which is checked before anything runs. A `Path` inside a dependency's output location takes its digest from that dependency's result (§5), so a 500 MB netlist is hashed once, by the job that made it, not again by the invoker.

**`@creates` paths are checked after the run.** One that doesn't exist fails the run, as future.md suggests pulling forward. One that the run left untouched is hashed as it is, because generators that rewrite a file only when its content changes rely on that.

**Rejected:**
- **Readers registering on the locations they read, with writers waiting for them.** A regeneration the user asked for would wait hours behind a long build that is reading the old files, and every run would pay for registering. It changes when the user's own work happens; detecting only decides what is stored.
- **Checking only `Path`s:** it misses the implicit reads above.
- **Checking the whole upstream closure:** the cost grows with the depth of the graph for every run, for a case (reading an indirect dependency's outputs without being given a `Path` to them) that the guide's patterns don't produce.

**Risks:**
- An edit that keeps a file's size, timestamps and inode isn't seen (J33). That is the same assumption git's index makes.
- A run that reads an indirect dependency's outputs without receiving a `Path` to them isn't checked against them.

## J24. A fingerprint follows the file, through the file index
When a run whose task has a fingerprint function stores its result, the file index records each output file's fingerprint digest next to its raw digest, for the stat the file had then. Whenever a key later needs that file's content, by any route, it gets the fingerprint digest while the file's stat still matches. Restore safety and manifests always use the raw digest.

**Why:** the guide's example is a register generator that stamps the time into headers under `src/generated/`, followed by a two-hour synthesis that mustn't rerun just because the stamp changed. The synthesis usually sees those headers through a source, such as a `@source` that needs the generator and globs `src/`, and often through a chain of tasks rather than as a direct dependency of the generator. Taking the fingerprint only from the generator's result digest, or only for `Path`s inside a direct dependency's location, would hash the headers raw on those routes, and the synthesis would rerun every time, which is what fingerprints exist to stop. The file index is the one place every route to a file's content passes through.

**Rejected:** using the raw content whenever a file reaches a run by a route other than its producer's result. That defeats the guide's own example.

**Risks:** a hand edit to a generated file changes its stat, so it is hashed raw and reruns what depends on it, which is correct. The fingerprint is the author's promise, as the guide says.

## J25. Output manifests live in `.zest/`, and writers replace them first
**Why:**
- **In `.zest/`:** an output directory has to hold exactly what the task wrote, because it is cached and restored "exactly" (decisions.md); a manifest inside it would be one more output. `@creates` paths are in the source tree, where a manifest can't go at all. One store serves both, and answers `--what` by walking up from a path. architecture.md's "a manifest per output directory" planning budget is met with one read per location.
- **Replaced before writing:** otherwise a run that failed or was stopped after emptying `out` would leave the old manifest, and the next invocation would call an empty directory up to date. A fresh identity per manifest also gives readers the one-read check of J23. A manifest names an entry only when the run that wrote the location stored it, so a result that wasn't stored (J23) never looks up to date.
- **Execution checks every file, planning trusts the manifest.** A user can edit `timing.rpt` by hand; if `synth` were then "up to date" by its manifest alone, `check_timing` would be stored under `synth`'s real result digest with content it never had. At execution, comparing each file's stat costs about 2 µs per file and listing the directory finds extra files. `--plan` keeps the one read per location.
- **"Up to date" is a use.** Otherwise an entry whose outputs stay in place, which is the one used most, would never look used, and eviction would remove it; the next restore of anything else into that location would then mean a rerun.
- **Hash clashes.** architecture.md asks for the values behind an output directory's hash to be recorded "to catch hash clashes". The manifest is where a location and its values meet, so a run that finds different values behind its own hash says so. Two runs in one invocation with a clash are already a conflict error, which names the clash.

## J26. An entry is one file, or one directory if it has large outputs, published whole and never rewritten
**Why:**
- architecture.md requires atomic writes without locks on a filesystem shared with a farm. A finished entry is published in one step: a directory by a rename, which fails onto an existing non-empty directory, and a file by a hard link, which fails if the name exists. Both are atomic locally and on NFS servers, and both give exactly "the first entry stored wins, and storing one that already exists does nothing".
- Eviction is a rename into `trash/`, so a reader sees an entry or doesn't. A restore that loses its entry halfway counts as a miss.
- A lookup is one path lookup and a read of a fixed-size header, so its cost doesn't grow with the cache (tens of GB "with no slowdown", min_reqs.md) or with the size of the run's outputs or return value.
- **One file for small results.** Every file and directory costs at least one block (usually 4 KB) and an inode. An entry made of four or five files would take about 20 KB on disk however small the result. For a 5,000-point sweep of small simulations that is more than the results themselves, and the 500,000 entries architecture.md benchmarks against would need about 12 GB and 3 million inodes. Small files gain nothing from copy-on-write clones, so they go inside the entry, and only large files stay separate.
- **Never rewritten.** A single-file entry holds its outputs, so writing statistics into it would mean rewriting the whole entry, which races with `--rerun` replacing it (J28) and with eviction, and could bring back an old result or an evicted entry. Appending instead isn't safe from several NFS clients. Only the modification time changes, as the entry's last use; statistics go into per-task totals (J35).
- Empty directories, symlinks and permissions are stored, because restoring has to give back exactly what the task wrote.

**Rejected:**
- **A content-addressed object store** shared between entries. Deduplication gains little, because copy-on-write clones already share blocks between the cache and the output directories, where the large files are, and every shared object needs reference tracking and collection. Listings and logs are shared by reference, but they are few per run and are collected only after a grace period longer than any live invocation (J35).
- **SQLite or another database**: unreliable locking on network filesystems, which architecture.md points out.
- **One archive file per entry, large outputs included**: large files couldn't be restored with copy-on-write clones.
- **Packing many entries into shared files**: it would cut the overhead further, but needs compaction, and gives up publishing and evicting each entry with one rename and no lock. Charging entries their real size (J35) keeps the overhead within `cache-size` instead.

## J27. Zest checks that the cache's filesystem has the atomic operations it relies on
When Zest creates `.zest/`, it checks that exclusive create, a hard link that fails onto an existing name, and a rename that fails onto a non-empty directory all behave as expected there, and records that it has checked. On a filesystem where one of them doesn't, it stops with an error that names the filesystem and the operation.

**Why:** "the first entry stored wins" and claims (J31) are only as good as these operations. Some network and FUSE filesystems emulate them, or quietly replace instead of failing. Without the check, two invocations could both "win" a publish or a claim, and nothing would say so. A one-off probe costs a few milliseconds.

**Rejected:** assuming every filesystem behaves like a local one or a standard NFS server.

## J28. `--rerun` replaces the existing entry
**Why:** the guide says `--rerun` ignores the cache and "results are still stored". With first-wins storing, the new result would be silently discarded for exactly the runs `--rerun` targets, and the next plain invocation would restore the old result over the new one. Replacing is what someone asking for a rerun means. A file entry is replaced by renaming over it. A directory entry, or an entry that changes between a file and a directory, is moved to `trash/` first, because a rename can't replace one kind with the other.

**Rejected:** keeping the first entry and using the forced result only in the current invocation, to keep "the first entry stored wins" without exception. The next invocation would then restore the result the user had just asked to replace, often one from a flaky tool, and "results are still stored" would be true only in name.

## J29. `@modifies` records are kept outside eviction
Each `@modifies` run records its *before* and *after* states, as digests, under a key that leaves out the files' state: one record per *before* state, first one stored wins, indexed by both states. The records are never evicted. The *before* and *after* files are stored as an ordinary entry, which can be evicted (§6).

**Why:**
- **At most once has to outlast eviction.** min_reqs.md: "Don't re-apply if it's in a post-modification state that we did before." If the record lived in an evictable entry, a banner inserted in January and committed would be inserted again once the entry had aged out, which is the very thing "insert this block" relies on not happening. History can't help, because it keeps only the latest run of each assignment.
- **The records are tiny:** a digest of each state, and a listing of its per-file digests, shared when states repeat. A formatter run on every commit for years adds megabytes, not gigabytes.
- **The *before* files are stored too.** decisions.md lets a restore replace a file only if Zest "has a copy of the file's current content ... recorded it as a `@modifies` *before* state". A digest isn't a copy.
- **A mixed state whose *after* files were evicted is an error, not a run.** Completing it needs those files, and running would apply the change a second time to the files that already have it. The error names the files and says to revert them or use `--rerun`, as Zest's errors do ("Zest doesn't ask questions").
- **When records overlap, an *after* state wins.** After a forced rerun, one state can be the *after* state of one record and the *before* state of another. Zest then skips rather than restoring the later change, because applying a non-idempotent change twice is the worse mistake. A mix that could be completed to more than one *after* state is an error naming the files, for the same reason.
- **`zest --cache --clear` keeps them.** It empties the cache, and these records aren't cached results; they are what stops a change being applied twice. Deleting `.zest/` clears them, as the guide says it clears everything.

**Rejected:** recording one key per *before* state, with the state in the key: the skip check needs to find a run by its *after* state, which a key computed from the *before* state can't do.

**Risks:** the records grow with the number of distinct file states a task has been applied to, without bound. They are small enough that this is accepted.

## J30. Invocations claim what they are about to write, and wait for each other
A run or restore claims what it will write, by absolute path, before writing it (a `@modifies` run the directory each pattern starts from, a cached run that writes nothing its key). A run whose claim is held waits, then is decided again (§6).

**Why:**
- It removes the most expensive waste: two people, or a person and CI, running the same sweep would each run all of it. It also stops a tool being run twice into the same directory at once, which can fail or leave mixed outputs.
- Waiting gives the result the second invocation would have got had it started a moment after the first finished: deciding again then restores it. So claims change when work happens, not what the results are.
- Waiting holds none of the waiting invocation's resources, so its scheduler carries on, and two invocations of one sweep split its points between them: each claims the next unclaimed point.
- The waiting invocation follows the holder's log, which is already how farm output is shown (J39), so a named task's output appears as if it ran here.

**Claims are by path, in one namespace, including nesting.** Claims per task would miss three real cases: two different tasks with the same `@creates` path run in two terminals; an edited template (`seed_{seed}/` to `seed_{seed}/{hash}/`) whose old and new runs nest, so the old one empties the new one's directory; and two `@modifies` tasks whose patterns overlap (`rtl/**/*.sv` and `rtl/core/*.sv`). Each invocation passes its own conflict check in all three. With paths, the first two exclude each other directly. For `@modifies`, claiming the directory each pattern starts from makes overlapping patterns nest. That is coarser than the files themselves, so two `@modifies` tasks whose patterns share a directory but no files wait for each other; it is safe, and decisions.md already says their records "assume one task changes the files at a time".

**Claims are on what a run writes, not on its key plus its `Unkeyed` values.** Identifying the same work by its key and `Unkeyed` values would go wrong:
- Two runs with the same key write the same output location, because the location is part of the key (J20). If different `Unkeyed` values made them different claims, both would run into the same directory at once, which is the collision claims exist to stop.
- `Unkeyed` means the outputs don't depend on the value. An invocation started after the first had finished would restore its result whatever its `Unkeyed` values; waiting is the concurrent version of that. When the holder's `Unkeyed` values differ, the waiting invocation says so, so the output it shows isn't mistaken for its own settings.
- Claiming locations also covers runs with *different* keys that share a location: an invocation started before an edit and one started after it, or parameterisations that share a template directory. They must not overlap either, and after waiting, the second one runs its own work.
- A cached run that writes nothing has no location, so it claims its key, and still isn't run twice.

**Which runs claim:** everything that writes, including restores and `@always` and interactive runs. Those last two are serialised, not shared: after waiting, they run anyway. Sources and uncached runs that write nothing claim nothing, because there is nothing to protect and they are meant to run every time.

**A failure isn't handed on.** When the holder fails, is stopped, or doesn't store its result, waiters decide again and one of them runs the work. Failures aren't cached (decisions.md), because they can come from the machine, the executor or the settings of the run that failed.

**Claims don't cover readers.** A run reading a location while another invocation rewrites it is caught after the run instead, and not stored (J23).

**Rejected:**
- Leaving it to the user, who can't see what other invocations are doing.
- A coordinator process that hands out work: some invocation would have to host it, farm machines may not be able to reach it (J4), and it would have to outlive the invocation that started it.

**Cost:** see J31.

## J31. Claims are leases made of files and heartbeats
§6 gives the rules. This is how they are kept.

**Files.**
- A claim is a file in `claims/`, named by a digest of its path (or key), created with `O_CREAT|O_EXCL`. Exclusive create is checked by the server on NFSv3 and later (open(2)), and NFSv3's exclusive create carries a verifier, so a retransmitted request after a lost reply doesn't fail against itself. It works on local filesystems, macOS and Windows too. The holder's details are written into the claim after it is created; a claim that is still empty counts as held and alive.
- **Nesting.** Next to its own claim, a run creates a marker under each ancestor of the path, saying "something below is claimed". After creating both, it checks each ancestor for a claim and its own path for markers. Because each side creates before it checks, two runs whose paths nest can't both miss each other; at worst both give back and retry, which the random back-off settles.
- **Order.** A run takes its claims in sorted order, and a run that gives back waits a random time before retrying, so two runs that want overlapping sets can't keep colliding in step.
- All of this is done on the invoker's I/O thread pool, in parallel with other work. A claim costs a handful of metadata operations to take and release, which is small next to the restore or run it protects.

**Heartbeats.**
- One file per invocation and one per running run, each holding a counter rewritten every 10 seconds; an invocation holding 500 claims touches one file, not 500. A waiter reads a heartbeat by opening it, which makes NFS revalidate it with the server (close-to-open consistency), so attribute caching can't make a live heartbeat look stopped. A heartbeat that hasn't changed for 60 seconds, measured on the waiter's own monotonic clock, is dead. No two machines' clocks are compared, and the waiter's clock doesn't advance while its own machine sleeps.
- **Which heartbeat counts.** The run's, once it exists; before the run has started, the invocation's. A farm job keeps its claims alive with its own heartbeat if the user's laptop disconnects, because its result is still worth having. And a worker that died doesn't have its claims kept alive by its invoker's heartbeat; its invoker releases them anyway once its processes have stopped (J7).
- **The same machine.** A claim names the holder's boot ID, PID namespace, process ID and process start time. A waiter in the same boot and namespace asks the operating system whether that process is alive, which answers at once and counts a process stopped with Ctrl-Z as alive. A hostname isn't used, because containers and cloned virtual machines share them.
- **After a sleep.** A process's heartbeat thread notices when its machine has been suspended for longer than the timeout, and checks the claims of its runs before anything else, stopping those that were taken over.

**Taking over.** A waiter that finds a claim dead first creates a marker named after that claim's unique identity, which only one waiter can do and which is never reused, and then replaces the claim. A run checks that its claims still name it before its task starts and at every heartbeat. A job that was still queued when its invoker died starts, finds its claim taken over, and exits. A run whose claim was taken over stops its processes and stores nothing; its invoker, if alive, puts it back to waiting. A run that took over a claim reads the previous run's heartbeat when it ends: if that heartbeat moved, the previous run may have written into the same place, so the result is discarded and the run is decided again once the previous run has stopped. Only the previous *run's* heartbeat counts, because an invocation's heartbeat moving says nothing about writes.

**Waiting** reads the claim at a falling rate, from a tenth of a second up to a few seconds, and follows the holder's log meanwhile.

**Why:**
- architecture.md rules out operating-system file locks on network filesystems. Exclusive create and rename are the two atomic operations NFS servers check.
- **Liveness without comparing clocks.** Machines on a farm disagree about the time; only change, timed locally, is trusted.
- **Release only when the work has stopped** (§6, J7). A claim handed over while a cancelled job is still writing would let the next holder hash the stray files into its entry.
- **Taking over in two steps.** Replacing a dead claim directly races with another waiter doing the same, or with a fresh claim made just after the dead one was released. The marker settles the race.
- **All or nothing.** No invocation holds one claim while waiting for another, so invocations can't deadlock.

**Rejected:**
- Hard-linked claims: they need a temporary file, a link and an unlink, and a lost reply makes the link fail even though it succeeded.
- A log of numbered generations per claim, where each change of hands creates the next number. It is correct only while old numbers are kept, which means one file per change of hands and garbage collection with a time bound, and it still leaves a residual risk.
- Judging heartbeats by a `stat`ed modification time: NFS attribute caching (nfs(5)'s `acregmax` defaults to 60 s, and sites often raise it) can make a live heartbeat look frozen for the whole timeout.
- A timeout setting: once heartbeats are read by opening them, the timeout depends on the heartbeat interval, not on the filesystem, and a setting would only be one more value to get wrong.
- Leaving dead claims to be removed by hand: one crashed farm job would block every later invocation.

**Risks:** the cases where two runs can still write one place at once. In the first two, nothing wrong is stored; in the others, a stored entry can include files the old holder wrote.
- A holder that is cut off for longer than the timeout and then resumes (a stopped process, a suspended machine, a network partition) writes alongside the run that took over until its next check, a few seconds at most. The run that took over sees its heartbeat move and discards its result.
- Runs in flight on a laptop suspended past the timeout are stopped on wake, and the runs that took them over may be discarded, so that work is done a third time.
- Writes that an NFS client held back while it was cut off from the server, and flushes later, can land after the run that took over has checked.
- A job whose main process hangs, for example on an unresponsive filesystem, while its children keep writing, stops heartbeating but isn't stopped. The run that takes over sees no heartbeat move, so it can store files those children wrote.
- On macOS, a process that detaches from a cancelled task's process group (J7) can keep writing after the claims are released, with the same consequence.

## J32. Copy-on-write clones, never hard links
**Why:** architecture.md asks for clones where supported and plain copies otherwise. Hard links were considered because they are free everywhere, and rejected: the cache and the output directory would share one inode, so editing an output in place, or a tool appending to one, would change the cached copy, and permissions and timestamps would be shared too. Hard links are used only to publish a newly written entry under its final name (J26), never to share a file between the cache and an output directory.

## J33. The file index is a memo file merged with write-and-rename
**Why:**
- It is like git's index (architecture.md, "No rehashing"). Because it is only a memo, concurrent invocations can merge into it, and a lost update costs one rehash, never a wrong answer. Records include device and inode, so a farm machine's different view of a file is a miss, not a mistake.
- **What counts as unchanged:** size, modification time, change time, inode and device, as git uses. The change time can't be set by tools: copying with preserved timestamps (`cp -p`, `rsync -t`, unpacking an archive) still changes it. So matching stats are good evidence that content is unchanged, as the "No rehashing" constraint needs. Hashing every input on every run would exceed the `--plan` budget, and hashing outputs again would cost 125 ms per 300 MB.
- **Racily clean files.** A file changed within the timestamp granularity of when it was hashed is rehashed next time, as git does. "When it was hashed" is the modification time of a file Zest touches in `.zest/` just before hashing, so both timestamps come from the same filesystem's clock. On NFS, a file's modification time comes from the server's clock, and comparing it with the client's clock would miss a same-size edit just after hashing whenever the clocks disagree. For a file on a different filesystem from `.zest/`, the local clock is used with a margin of a few seconds.

## J34. History keeps the latest run of each parameter assignment; logs are stored once
**Why:**
- The guide requires `--why` and `--log` to work after eviction, and `--log` to work for failed runs, which have no entry. One history file per parameter assignment, replaced by each run, makes history grow with the number of parameter assignments rather than the number of runs. The tidy-up removes assignments unused for eight weeks, so history doesn't keep every value ever tried.
- **`Unkeyed` values don't count.** They don't change what a run computes or where it writes, so a run with `label=second` replaces the record of one with `label=first`, and `zest ping --log` shows it whatever `label` it is given, as `test_cli.py::TestLogFlag` expects. Keying history by the whole run identity (J15) would leave the default assignment with no history.
- **Logs are separate files.** A 5,000-point sweep with 20 MB logs is about 10 GB of logs even compressed. Kept inside history records, they would be read whenever a record is, would be stored twice while the run's entry exists, and wouldn't count towards `cache-size`. As separate files, records stay small, the entry and the history record of a run share one log, and logs count towards `cache-size` (J35). Zestfiles.md says deleting `.zest/` clears "the cache, including the run history", so history is part of what `cache-size` limits.
- **`--log` follows the manifest.** The guide says `--log` "shows the full log of the original run" of a restored task. After a revert, the run that was restored isn't the latest run of its assignment, so `--log` reads the entry that is in the location now, and falls back to history when there is none.
- zstd is in the standard library from Python 3.14 (`compression.zstd`) and compresses text logs well and fast.

**Accepted cost:** while the latest run's entry exists, its small record is stored twice, in the entry and in history. The alternative, copying a record into history only when its entry is evicted, would race with newer runs replacing the same history file.

## J35. Usage records, per-task totals, eviction by real size, and a detached tidy-up
**Why:**
- **No shared counters.** A shared size counter or "last used" table would need a lock. Instead each invocation writes one immutable usage record (what it used, time saved, bytes stored), and an entry's last use is its modification time, touched on a use. The tidy-up folds usage records into per-task totals (size, number of entries, time saved, typical duration), claiming each record by renaming it, so two tidy-ups can't count one twice. Only one tidy-up runs at a time, because it holds a claim (J31) on a fixed name. `zest --cache`, the scheduler's ordering and the size check read the totals plus any usage records not yet folded, never every entry.
- **Eviction stays in the invocation**, as the guide says ("at the end of an invocation"). It needs no scan to know the size, and it evicts down to 80% of `cache-size`, so it happens once per fifth of the cache stored. Only then does it read every entry's header to rank them.
- **Everything else is detached.** Folding usage records, removing stale manifests, listings, logs, history and the leftovers of crashed invocations, and emptying `trash/` happen in a background process that works through `.zest/` a slice at a time. On a network filesystem with hundreds of thousands of entries, a full scan takes minutes, which an invocation shouldn't wait for.
- **The tidy-up isn't tied to eviction.** A cache that never filled would otherwise collect one usage record per invocation forever, and manifests of deleted output directories, listings nothing refers to, and leftovers of crashed invocations would have nothing to remove them. It runs when usage records pass a set number (1,000) or daily.
- **Collected only after a grace period.** Removing a listing, log or Zestfile snapshot that nothing refers to races with a writer that has just decided to reuse it and hasn't yet published the record that refers to it. A writer touches what it reuses, and the tidy-up removes only things older than the start of every live invocation, so that writer's invocation protects them. Run directories, heartbeats and claims are removed only when their processes are known to have stopped, by the same rules as claims (J31): a farm job that outlived its invoker keeps its run directory and its claims while its heartbeat moves.
- **Entries are charged their real size**, header and block rounding included, and logs count too. Otherwise a cache of many small entries would use several times its `cache-size`. Charged honestly, eviction also limits the number of entries by itself. When the cache is still over its size after evicting entries, the oldest logs that only history refers to go next, so `--log` keeps working after eviction for as long as there is room. History records, manifests, listings and the file index aren't charged; they are small, grow with parameter assignments and files rather than runs, and the tidy-up removes what is stale.

**Risks:** two invocations evicting at the same time may remove a little more than needed; nothing is ever corrupted, because every step is a rename.

## J36. Restore safety applies to restores; emptying `out` moves unknown files aside
decisions.md states the rule for restoring ("Restoring doesn't destroy anything Zest can't give back") and separately that "Zest empties `out` before a run". Manifests make the restore rule exact: a file may be replaced if its manifest shows Zest put it there and it is unchanged, or if it is the `@modifies` *before* state being restored over and that state's files are stored (J29). There is no other content index to ask whether a file's "content is in the cache".

When a run empties `out`, files that its manifest doesn't account for, such as a report edited by hand or a file someone copied in, are moved to `.zest/rescued/` rather than deleted, and a warning says where they went. The tidy-up removes rescued files after a week.

**Why:**
- The guide's rule for emptying stands: `out` is empty when the task starts, and nothing from an earlier run is left in it.
- Emptying is the one place where Zest would otherwise delete something nobody can give back. The check costs a `stat` per file, against the manifest that the run reads anyway, and a rename on the same filesystem is free.

**Rejected:**
- Refusing to run until the user deletes the files, which extends the restore rule to emptying: it changes documented behaviour, and it blocks a long flow over a scratch file.
- Deleting them silently: nobody could give them back.

## J37. Every run in the graph is either run or restored, including runs upstream of a cached result
**Why:** `--plan` gives every task in the graph a status of restored, run or evaluated (Zestfiles.md), and after an invocation every output location in its graph matches the current inputs, so `--where` and `--what` give answers that hold. The cost is usually one manifest read per run, because the outputs are normally already in place ("up to date").

**Rejected:** skipping the restore of runs that nothing in this invocation reads, which saves copying but leaves output directories that don't match the sources the user just built from.

**Risks:** an upstream run with `@cached(local=...)` outputs whose local copy was deleted reruns, even if nothing downstream needs it.

# 5. Execution
## J38. A single-threaded scheduler, with threads only for waiting and I/O
**Why:** all scheduling state is owned by one thread, so the core needs no locks. Threads are used only for blocking calls: executors' `wait` (the guide promises Zest calls `wait` from its own threads), template submit commands, restores, claims and hashing (sha256 releases the GIL on large buffers). Restores happen in the invoker, not in workers, so a restore never waits for a CPU slot behind a two-hour synthesis; claims happen on the same pool, so a sweep's thousands of claims don't hold up the event loop.

**Ordering** by the typical duration of the work still behind a run starts long chains first, which shortens the total time of a mixed run. The durations come from per-task totals (J35), one read per task rather than one per run. It is a heuristic, not a promise; pools in particular serve waiting runs in no particular order, as decisions.md allows.

**A run too large for every executor** runs alone on the first one, as the guide says. That executor stops taking new runs until the large run has started; otherwise a steady stream of small runs would keep it busy and the large run would never start. A run that fits some executor in its list goes to the first that has room, so `--on=local,farm` spills a 32-CPU run to the farm rather than waiting for a 16-CPU machine to drain.

**Without `--keep-going`**, runs already started finish and are stored, and nothing new starts. Killing a running synthesis because an unrelated lint failed would throw away work the cache could keep. This is what `make` and `ninja` do. Ctrl-C is there to stop immediately.

## J39. The log is the live stream
**Why:** one mechanism for local and farm runs. Farm jobs can only reach the user's machine through the shared filesystem (J4), so the log on that filesystem has to be followable anyway. Using it locally too means what was shown live and what `--log` shows can't differ, and `sh(quiet=True)` output is in the log, marked, as details.md requires.

**Interactive runs get a pseudo-terminal.** details.md says interactive commands inherit the terminal and can read typed input. A pseudo-terminal gives the task a real terminal, so tools that check whether they are on one behave as they would without Zest, while everything shown is still copied into the log, which `--log` then shows. Windows has the same thing in its pseudo-console.

**Risks:** on network filesystems, attribute caching delays farm output by a few seconds (nfs(5)'s `acregmin` defaults to 3 s).

## J40. Cancelling through the executor and through the run directory
**Why:**
- The guide promises Ctrl-C cancels running jobs. Python executors get `cancel()`. For templates, terminating the waiting submit command cancels the job with most schedulers, but not all, so jobs also watch a cancel marker in their run directory and stop themselves. Two independent paths make orphaned two-hour jobs unlikely.
- **Claims are released only for work seen to stop** (J31). The invoker stops its workers and their processes (J7) and releases their claims. It can't see a farm job stop, so a farm job releases its own claims once it has stopped, and a job that never starts is left to the liveness rules. Ctrl-C still returns at once.
- **The run directory stays while a job may still be running**, because it holds the cancel marker, the specs of queued jobs and the live logs that running jobs write into. A job treats a missing run directory as a cancellation, so a directory removed by mistake stops its jobs rather than letting them run unwatched.

## J41. How Zest calls a Python executor
`submit`, `submit_interactive`, `close` and `cancel` are called from one thread. `wait` is called from a thread of its own for each job, as the guide promises. So the one call that can overlap another is `cancel` on a job whose `wait` is blocked.

**Why:** Ctrl-C has to cancel a job while Zest is waiting for it, and a blocked `wait` can't be interrupted from its own thread. Serialising every other call keeps the guide's promise that "a simple executor doesn't have to deal with concurrency" as nearly as it can be kept. A `cancel` that runs the scheduler's cancel command, or signals a process, is already safe beside a `wait` on that process.

**Risks:** an executor whose `cancel` and `wait` share unprotected state can misbehave on Ctrl-C. The guide says so.

## J42. An interactive run that can't fall back to local is an error
The guide says an interactive run on an executor without an `interactive` command or `submit_interactive` runs locally. When the task is `@runs_on(..., required=True)` and `local` isn't one of its executors, it is an error before anything runs, naming the task and the executors.

**Why:** both rules can't hold at once, and `required=True` exists for tasks that "only work on certain executors", such as a tool installed only on the farm. Running locally would just fail, after the user had waited for its dependencies.

**Rejected:** letting the local fallback override `required=True`.

# 6. Surfaces
## J43. Completion is `zest __complete`, dispatched before anything else
**Why:**
- The completion scripts need one protocol for every shell, and this one is simple: one candidate per line ([details.md](details.md)).
- The cost is Python's start-up (33 ms), Zest's small public module, and executing the Zestfiles from cached bytecode. architecture.md estimates about 50 ms, inside the 100 ms target, with room below the 250 ms ceiling.

**Why completion doesn't get a private module like workers and jobs (J4):** the shell has to reach the same Zest that the user runs. `zest __complete` finds `zest` exactly as pressing Enter does, so completion follows the user when they switch virtual environments or projects, or use a tool-installed Zest. A private module needs an interpreter, and every way of choosing one fails somewhere:
- a bare `python3` is often a Python without Zest, and completion would stop working with no error;
- an interpreter path fixed when `--completions` printed the script goes stale when the user changes environments, and completes against a different Zest version from the one they run;
- reading the interpreter from the `zest` script's first line breaks with pipx, uv's tool shims, conda and Windows launchers.

Workers and jobs don't have this problem, because the invoker passes them its own interpreter. Completion through `zest` is no slower, and `zest __complete synth wi` typed in a terminal shows what completion sees, which helps when it misbehaves.

**Rejected:**
- **A private module, `python -m zest._complete`:** above.
- **Triggering completion with an environment variable**, as some CLI frameworks do (`_ZEST_COMPLETE=1 zest synth wi`): the shell still finds the right `zest`, and the command line loses its one internal word. But `__complete` can't clash with a task, because task names can't start with `_`, so there is little to gain.
- **A separate, lighter console script:** it would start the same interpreter, so it can't be faster than early dispatch, and it is one more entry point to install and keep in step.
- **A daemon or server:** stale Zestfiles, lifecycle and per-checkout problems, for a target already met.
- **A cache of completion candidates, keyed by Zestfiles' timestamps:** unsound. A Zestfile's top level and its choice functions can depend on any file, and the guide says choice functions run "whenever the choices are shown".
- **NUL-separated candidates**, which would allow a filename or a value that contains a newline or a tab. Every shell's script would have to handle them, for a case that hardly happens in practice. Instead, a candidate that contains a newline or a tab is left out.

## J44. `--where` says so when it can't know a location yet
`--where` prints the output locations of the runs it names, computed from parameter values alone (J13), without running any task. When a requested task sweeps one of its own parameters over a source that needs no task, `--where` evaluates that source, because the points depend on its result; it doesn't when the command line gives the values. When a run's points come from a task that hasn't run, or from a source that needs one, such as `zest sim --where` for a task that sweeps its own parameter over another task's result, it prints the locations it can work out and says which can't be known until that task has run, and exits non-zero.

**Why:** details.md says `--where` runs nothing and prints an absolute path containing the task name. That holds for every location that depends only on parameter values, which is every default location. For the rest, running a producer would break "runs nothing", and guessing would print a path that may never exist.

**Rejected:** dropping the promise that the path contains the task name, because a template can leave the name out. A template is the author's choice of name; the promise is about default locations.

## J45. Fast-path import discipline is tested
**Why:** the fast paths depend on not importing heavy modules, and an innocent import in the wrong place would quietly break the completion target. A project test that runs fast-path commands and inspects which modules were loaded makes that visible in review. pytest is on its list (J46).

The one allowance is `--where` for a task that sweeps over a source, which evaluates the source and so starts a worker.

## J46. Test marks come from `zest.mark`
`from zest import mark` and `@mark.nightly` record a mark on a task. The pytest plugin turns recorded marks into real pytest marks, so `pytest -m nightly` works as before. `@pytest.mark.nightly` on a task still works.

**Why:** a Zestfile's top level runs on every `zest` command, including every tab completion. With `@pytest.mark`, it has to `import pytest`, which takes about 130 ms: completion would go from about 50 ms to about 180 ms, past the 100 ms target, and a cold or network-hosted environment could pass the 250 ms ceiling. `zest.mark` is a few lines in Zest's own public module.

**Rejected:** serving `import pytest` from a stand-in module while Zest runs Zestfiles, which would keep `@pytest.mark` fast. Any Zestfile that touches more of pytest than `mark` would then import the real pytest from inside a stand-in, and the stand-in would have to track pytest's API. Zest's own `mark` is easier to keep right.

**Risks:** a Zestfile that still uses `@pytest.mark` pays pytest's import on every command. The fast-path import test (J45) makes that cost visible for Zest's own examples.

## J47. The pytest plugin replaces pytest's run loop
**Why:**
- The guide says Zest runs the selected tests "with its own scheduling, parallelism and executors, and pytest reports each test as it finishes". pytest's default loop runs one item at a time. Replacing the loop, after pytest has applied `-k`, `-m` and test IDs, and then calling pytest's per-item protocol in finishing order, gives both. A dependency failure is attached in full to the first test it affects only, as details.md requires.
- **Ordinary test items** run first, through pytest's own protocol, so a directory that mixes Python tests and Zestfiles works.
- **Sweeps over a task's result are one item.** A test that sweeps its own parameter appears as one item per point (Zestfiles.md), but when the points come from a task that has to run first, they can't be known at collection. Its item IDs must not depend on whether that task happens to be cached, so it is always one item. A sweep over a source evaluates the source during collection, since sources run every invocation anyway.
- **Failures don't stop the run.** pytest users expect every selected test to run, so the session keeps going by default; `-x` and `--maxfail` stop it as they do in pytest.
- **One session per project root.** `pytest` at the top of a monorepo can collect Zestfiles under several project roots, each with its own cache, settings and executors. Each root gets its own session; they run one after another.
- **pytest owns the terminal.** Zest's status line would draw over pytest's reporter, so it is off.

**Rejected:** running the producing task during collection so that a sweep over its result is one item per point. `pytest --collect-only`, and runs that deselect the test, would then start tasks that may take hours, and the item IDs would change with the task's result.

**Risks:**
- pytest-xdist also replaces the run loop. Combining the two isn't supported in the initial implementation; Zest's own scheduling already runs tests in parallel.
- Several project roots run one after another, not together.

## J48. Bytecode for Zestfiles is cached in `.zest/code/`
**Why:** compiling a 1,450-line Zestfile takes a noticeable part of the completion budget. Caching its bytecode, validated by size and timestamp like Python's own `.pyc` files, keeps `__pycache__` directories out of the source tree, because Zestfiles are loaded through Zest's hook (J10) rather than imported normally.

## J49. Exit codes
0 on success, 1 when a task fails, 2 for usage errors, 130 after Ctrl-C. details.md only requires non-zero for any failure; distinct codes help scripts and CI.

# 7. Responsiveness targets
How the design meets each target in min_reqs.md, using the costs in architecture.md.

| Target | What the design does |
|---|---|
| Tab completion under 100 ms, never over 250 ms | `__complete` is dispatched first; Python start-up (33 ms), Zest's public module and the Zestfiles' top levels from cached bytecode. No settings, cache, hashing, sources, processes or pytest (J46). About 50 ms. |
| `zest` and `--help` under 0.5 s | The same, plus choice functions, the task graph's parameter closure, and hashing parameter values for output directories. About 0.1 s. |
| `--plan` under 2 s for 10,000 runs | Sources in parallel workers (their external programs don't count). Expansion is linear in runs; read sets are checked once per distinct set (§4). Per run: a key from memoized value digests (J23), one entry header lookup and one manifest read (J25, J26): within the 100 µs per run that architecture.md budgets. Unchanged files are never rehashed (J33). |
| Outputs up to 500 MB | Hashed once, with sha256, by the worker that produced them, in parallel with other work; dependants reuse that digest (J23). Stored and restored as clones (8 ms) or copies (130 ms). |
| Caches of tens of GB with no slowdown | A lookup is one path lookup and a header read whatever the cache's size (J26). The size check reads per-task totals; eviction is rare; housekeeping is detached (J35). |
| Several invocations at once | Claims cost a handful of metadata operations per run or restore that writes, on the I/O pool (J31). Waiting invocations read one claim at a falling rate. |

# 8. Details the design has to provide for
These are the details in [details.md](details.md) that the design has to do something specific for.

| Detail | What makes it true |
|---|---|
| Imported functions and `_helpers` can't be run by name | Ownership (J8) |
| A shared source is evaluated once per invocation | Identical runs are one run (§4) |
| `--where` prints an absolute path before the first run, running nothing | Output directories depend on parameter values only (J13); a location that depends on a task's result is reported as not yet known (J44) |
| A cached return value can be a dataclass defined in the Zestfile | Stable module names (J10) |
| An unpicklable return value fails the task, cached or not | Every task runs out of process and is pickled (J1) |
| `Scratch` honours `TMPDIR` | The job runtime makes it on the machine running the task, in `scratch-dir` or the temp directory |
| `@modifies` "same run" means the same other inputs | Its records sit under a key computed without the files' state (J29) |
| Environment variables aren't inputs; docstrings don't rerun | Neither is a key component (J19, J22) |
| `--why` names code changes with "code" and works after eviction | Component maps in history (J19, J34) |
| An edited or deleted `local=` copy reruns the task | The entry records the local files' digests (§6) |
| The task list marks cached tasks with a legend | Cacheability comes from declarations, without opening the cache (§8) |
| Interactive commands inherit the terminal | A fresh local job with a pseudo-terminal on the user's terminal (J39) |
| The pytest plugin uses an entry point, collects each test once, reports a dependency failure once | §8, ownership (J8), J47 |
| Two tests run in parallel by default | Zest's scheduler runs the tests (J47), with `cpus` defaulting to the machine's CPUs |
| A farm task's result reaches local dependants | Result file and cache on the shared filesystem (J4) |
| Ctrl-C cancels the job and exits non-zero | J40, J49 |
| `cbuild = include("cmodel").build` is only `cbuild`; nested includes are `outer.inner.build` | Names come from the including Zestfile's namespace (§2) |
| `zest cores/cpu:build` works from anywhere; only the nearest Zestfile is used | §2; the root Zestfile is read for its settings and executors only (J11) |
| Prefixed values win; a prefix naming nothing is an error; `bind` values can't be overridden | J14, checked when values are resolved (§3) |
| A `@parameter` exception fails the invocation before any task runs | The invoker converts every value first (J16) |
| `--help` labels where each value came from | Resolution records each value's origin (§3) |
| Table settings in environment variables are TOML inline tables | §3 |
| Completion is `zest __complete WORD...` | J43 |

# 9. Choices where the docs are silent
These are visible only in edge cases, and each follows from a documented rule.

- **Zestfile code runs in its Zestfile's directory** (J6), so results don't depend on where `zest` was started.
- **A dependant's value, including its default, reaches its dependencies** (J14).
- **`@parameter` functions run once, in the invoker**, and their code is part of the key (J16, J22).
- **A fingerprint function's code is part of its task's key** (J22).
- **`bind` shares the original task's output directories**, because its runs are runs of the original task (§2): `zest small_synth --where` prints a directory under `zest-out/synth/`.
- **`--rerun` replaces the cached entry** (J28).
- **Without `--keep-going`, runs already started finish and are stored** (J38).
- **A result whose inputs, or whose dependencies' outputs, changed while it ran is not stored**, with a warning (J23).
- **A `@creates` path that a run doesn't produce fails it** (J23), as future.md suggests pulling forward.
- **A `@modifies` mix whose *after* files were evicted is an error** (J29), because both alternatives break a documented rule. When records overlap, an *after* state wins, and `zest --cache --clear` keeps the records (J29).
- **Runs that differ only in `Unkeyed` values are two runs**, so they conflict over their directory rather than being merged (J15).
- **Pass-through arguments are keyed** (J19).
- **Every run in the graph is run or restored**, including those upstream of a cached result (J37).
- **Emptying `out` moves files Zest didn't write to `.zest/rescued/`**, with a warning, instead of deleting them (J36).
- **A fingerprint applies wherever its file is read**, through the file index (J24).
- **A filesystem without the atomic operations the cache needs is an error** when `.zest/` is created (J27).
- **An interactive run that can't fall back to local because of `required=True` is an error** (J42).
- **`cancel` can be called while `wait` is running**; every other executor call is made from one thread (J41).
- **`--where` says which locations can't be known yet** rather than running anything (J44).
- **History keeps the latest run of each parameter assignment** and forgets assignments unused for eight weeks (J34). The guide's "a small record of every run" holds for every run that `--why` and `--log` can be asked about.
- **Interactive runs on an executor without an interactive command run locally** in a fresh process with a pseudo-terminal, as the guide says, and never in a pooled worker (J39).
- **Under pytest, failures don't stop other tests**, and Zest draws no status line (J47).
- **Completion lists files itself** for `Path` values, relative to the current directory, so the `__complete` protocol stays one candidate per line for every shell.
- **Exit codes** 0, 1, 2 and 130 (J49).

# 10. Accepted risks
- Modules a Zestfile imports aren't snapshotted or digested (J5); `@cached(version=...)` is the documented remedy.
- Module-level state can leak between items in one local worker (J2).
- An input edit that keeps size, timestamps and inode isn't noticed (J33), as with git.
- Type checkers flag `.bind` on an undecorated task (J9).
- The f-string warning covers f-strings written directly in a call to `sh`; a string built elsewhere and passed in isn't recognised (§2).
- An executor whose `cancel` isn't safe beside a blocked `wait` can misbehave on Ctrl-C (J41).
- The cache and work items hold pickles, so `.zest/` is trusted project data: anyone who can write to it can run code as the next user of the cache (J4).
- A run that reads an indirect dependency's outputs without receiving a `Path` to them isn't checked against concurrent rewrites of them (J23).
- A run reading a location while another invocation rewrites it still finishes with what it read; its result just isn't stored (J23).
- On macOS, a process that detaches from a cancelled task's process group can outlive it, and write into a location that the next holder then stores (J7, J31).
- Conflicts among the points of a deferred fan-out are found only when it expands (J17).
- `@modifies` records grow with the number of distinct file states, without bound, but are small (J29).
- Concurrent evictions can remove slightly more than needed (J35).
- Farm output can appear a few seconds late on network filesystems (J39).
- pytest-xdist and Zest's own scheduling aren't combined; several project roots under one `pytest` run one after another (J47).
- A Zestfile that keeps using `@pytest.mark` imports pytest on every command (J46).
- A holder cut off past the claim timeout can briefly write alongside the run that took over; that run discards its result and runs again (J31).
- Work in flight on a machine suspended past the claim timeout may be done three times (J31).
- In rarer cases (writes an NFS client held back and flushed late, a hung job whose children keep writing), an entry can be stored with files an old holder wrote (J31).
- The latest run's small record is stored twice while its entry exists (J34).
- Windows comes last (min_reqs.md). Nothing in the design is Linux-only: directory renames, process spawning, descriptor redirection, pseudo-consoles and block cloning (ReFS) all exist there. Subreapers don't, so Windows relies on job objects to stop a task's processes.

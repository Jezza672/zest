# Design decisions
[Zestfiles.md](Zestfiles.md) describes what Zest does. This file records why, including alternatives that were considered and rejected, so they aren't brought back by accident. Requirements are in [min_reqs.md](min_reqs.md), how Zest is built in [architecture.md](architecture.md), deferred features in [future.md](future.md), and details the guide doesn't state in [details.md](details.md).

Most decisions follow from two goals:

- Zest is the only thing anyone on a project needs to run, and `zest` on its own shows what is available.
- A result restored from the cache is identical to what a real run would have produced, so slow steps don't rerun when their inputs are in a state seen before.

# Zestfiles
## Zestfiles import Zest's names explicitly
A Zestfile starts with `from zest import needs, sh, Out, ...`, like any Python module.

**Why:** editors and type checkers can then see the names, so autocompletion, go-to-definition and type checking work in Zestfiles. That matters for discoverability.

**Rejected:** injecting the names before the Zestfile runs, as Starlark-style build files do.

## Sources and tasks belong to the Zestfile that creates them
They belong under the name they're assigned to. That includes functions it defines, and objects made by calls such as `source(...)`, `include(...)` or a plugin's source function. An imported source or task can be used in `needs(...)`, but isn't listed and can't be run by name. A source that no Zestfile owns, such as one a plugin defines at its top level, is one source for every Zestfile in an invocation and runs in the project root.

**Why:** it lets plugins provide sources without every import becoming a task, and it names things the same way `include` already does.

# Tasks and the graph
## Dependencies are explicit; tasks don't link by name
A task depends on another through a parameter whose default is `needs(...)`, or with `@needs(...)` when it doesn't use the value.

**Why:** linking by name, as pytest fixtures do, puts every task, source and parameter into one namespace. Adding or importing a task could silently re-link any task with a parameter of the same name, and two included Zestfiles that define the same name would collide. `needs` takes any expression, so tasks from other Zestfiles are used the same way as local ones.

**Rejected:**
- pytest-style linking by parameter name;
- `@needs` only as a way to rename names that aren't valid Python.

## Parameters link by name, with one set of values per invocation
A `key=value` on the command line reaches every task in the invocation that has that parameter, including dependencies.

**Why:** parameters are command-line names. Typing `top=alu` once should configure the whole chain.
- A prefix such as `synth.width=16` limits a value to one task or one included Zestfile.
- An `@parameter` definition applies to the Zestfile that defines it.
- Zest warns when two Zestfiles' definitions of a parameter disagree on its type.

## Choices come from types
`Literal` and `Enum` hints give a parameter's choices. `@parameter(choices=...)` covers choices that depend on the project's contents, and they are shown in listings and help like any others.

**Why:** the type hint already says how to read the value, and the same choices then drive tab completion, `--help` and "did you mean" errors.

## The graph is declared before anything runs
A task doesn't call another task while it runs.
- Fanning out (`each`) and picking a dependency from a parameter (`choose`) are declared in `needs`.
- A fan-out whose values come from a task that hasn't run yet shows as an unknown count in `--plan`.

**Why:** `--plan`, `--help`, tab completion and scheduling all need the shape of the graph up front. Discoverability is lost if dependencies only appear at run time.

**Accepted cost:** no "keep trying until one works" patterns. Instead, sweep the candidates and pick the best, or loop inside a single task.

**Rejected:** calling dependencies from inside a task body, e.g. mapping a task over values at run time.

## Fan-out results are a mapping
Keys are named tuples of the swept parameters, and `.values()` gives the results in sweep order.

**Why:** the results have to keep which values produced them. A list would be more convenient when one parameter is swept, but positional indexing is ambiguous when several are. `.values()` covers the list case.

**Shape rule:** a dependant that fixes the swept parameter gets a single result, and any other dependant gets a mapping. The mapping stays a mapping, with one entry, when the command line narrows the sweep to one value, so task code only has to handle one shape.

## An exception stops everything that depends on the task
A task that raises has no result, so nothing that depends on it runs. `--keep-going` continues with independent work.

**Why:** the code after the raise didn't run, and there is no way to go back to it, so there is no result to pass on.

To summarise a partly failing fan-out, separate the work from the judgement. The task that does the work succeeds whenever its tool ran, and a cheap task reads the reports and makes the pass/fail decision.

**Rejected:** letting dependants opt in to receiving failed results.

## Sources are re-evaluated on every invocation
Sources aren't cached. `@source` behaves like `@always` plus `@hidden`. The tasks that depend on a source rerun only if its result changes. A static source gives a list of absolute paths: each argument's files in turn, sorted within the argument.

**Why:** sources are how Zest learns about the world: file lists, tool versions and configuration. They have to be fresh, and they have to be cheap. For the same reason, a Zestfile's top level should be cheap, because it runs on every invocation, including tab completion. Each argument's files are sorted because directory order differs between filesystems, and an order that changed between machines would cause reruns and command lines that differ. The arguments keep the order the author wrote them in, so a file that has to come first, such as a top-level package, can be listed first.

A name that doesn't exist, and a glob that matches nothing, are errors. A typo in a file list would otherwise drop a file with no sign of it, and the task would run without it. `allow_empty=True` is for a glob that may match nothing. Wildcards are `*`, `?` and `**` only, and names are compared exactly on every platform, so a list means the same on every machine.

**Rejected:** `[...]` wildcards, which are rare in file lists and make a name with brackets hard to write; one sort of the whole result, which would move a file that has to come first.

`**` doesn't go into the places tasks put their outputs: `zest-out`, the `output-dir` location and the directories of `Out` templates, taken from the source's own Zestfile and the Zestfiles it includes. `exclude=` leaves out anything else.

**Why:** a static source isn't ordered after any task, so a file it lists from another task's output location could be read before or while that task writes it. Every such match is either a conflict error or a race between invocations, and the author of `**/*.sv` doesn't mean the files in `build/`. The locations come from the source's own Zestfile and its includes, not from whatever else an invocation loaded, so the same source lists the same files wherever `zest` is run from. A template in some other Zestfile that points into the tree isn't known there, and `exclude=` is the answer for it.

**Rejected:** following `.gitignore` in `**`. Generated inputs, such as the register headers in the guide, are usually ignored by version control, so real inputs would be dropped without a sign, and the result would depend on a file that isn't part of any key.

# Outputs
## Outputs are declared, not discovered
The declarations are:
- `Out` and `Scratch` parameters, including output templates;
- `@creates` and `@modifies`.

None of them are calls made at run time.

**Why:** Zest knows what a task produces without running it, which `--help`, `--plan`, restoring and the conflict checks all need.

## Output directories are named by a hash of the parameter values
The default is `zest-out/<task>/<hash>/`, with a 12-character hash of every parameter value that reaches the task, including those passed on to its dependencies. `Unkeyed` parameters are left out, and a `Path` counts by its path. The values themselves are kept in the cache, and `zest --what <path>` shows them.

**Why:**
- Tasks can have many parameters, and a name listing all of them gets too long.
- Hashing only the parameter values, not code or file contents, gives each parameterisation a fixed directory. A rerun after an edit replaces it in place, instead of leaving old directories of up to hundreds of MB behind, and paths people have bookmarked or left open in a viewer stay valid. A restored output that contains its own absolute path is still identical to a fresh run.
- With 12 characters, the chance of two parameterisations clashing is negligible even for sweeps of thousands of points. With 8, a 5,000-point sweep has about a 0.3% chance.

**Rejected:**
- listing every `name=value` in the directory name;
- hashing everything that goes into the cache key;
- writing a file of values next to each directory.

## Tasks can choose their own output directory
`out: Out = ".build/sim/seed_{seed}/{hash}/"` uses a template. `{hash}` covers the values the template doesn't name. The `output-dir` setting moves the default location.

**Why:** authors know how they want their outputs laid out. A template that leaves values out lets parameterisations share a directory, which is the author's choice. Two runs in one invocation that would share one are still an error.

## Zest empties `out` before a run and restores it exactly
**Why:** files left over from an earlier run would otherwise end up in the new outputs and in the cache, and the outputs wouldn't be what the task produced.

## Restoring doesn't destroy anything Zest can't give back
Zest only replaces or removes an existing file if it has a copy of the file's current content: because Zest wrote it, or recorded it as a `@modifies` *before* state. Otherwise it stops with an error, and `--force` overrides it.

**Why:** an earlier wording, "only overwrite files Zest wrote", made restoring a `@modifies` *after* state over a reverted file an exception. Zest has the reverted content recorded, so nothing is lost, and one rule now covers both cases. Edits Zest hasn't seen are still protected.

## Both `@creates` and `@modifies` are kept
`@creates` is for the few outputs that must live at a fixed place in the source tree. `@modifies` is for editing files in place, such as formatting or rewriting part of a checked-in file.

## `@modifies` applies each change at most once per file state
Zest records the matching files before and after each run, as one set. It restores the *after* state when the files match a recorded *before* state, skips the task when they match the *after* state, and completes a mix of one run's *before* and *after* states to that run's *after* state. Otherwise the task runs. A task that should apply every time, such as bumping a version, is `@always`. A forced rerun that changes the files again gets a warning.

**Why:** Zest can't check that a task is idempotent, so it can't promise idempotency. Applying each change at most once is a guarantee it can give.
- The state is the whole set, because a per-file record would assume the change to one file doesn't depend on the others.
- The mixed case is completed rather than rerun, because a rerun would apply the change a second time to the files that already have it.

**Rejected:** requiring `@modifies` tasks to be idempotent.

## Conflicting tasks are an error, not something to schedule around
In one invocation, it is an error if two tasks or runs would write the same file or directory, if two `@modifies` tasks would change the same files, or if a task reads files another task writes without a dependency between them.

**Why:**
- Running two writers one after the other doesn't help: the second destroys the first one's outputs, which a dependant may still need.
- Two `@modifies` tasks give a result that depends on their order, and their at-most-once records assume one task changes the files at a time. The author states the order once with `needs`.
- A task reading files that another task writes, with no order between them, would see them before or after the change depending on timing, and its cache key could be worked out from content that then changes.
- A task given a directory reads all of it, because Zest can't see which files a tool reads inside a directory. Leaving other tasks' outputs out of its content would let a restored result differ from a fresh run, so they stay in, and a writer inside the directory is a conflict. The remedy is a narrower input, and the error says so before it suggests `needs`.
- The check covers one invocation. Two invocations running a reader and a writer at once aren't checked against each other, because readers would have to register what they read and writers wait for them, which would hold up a regeneration behind a long build that reads the old files. A result whose inputs changed while it ran isn't stored.

**Rejected:**
- Putting the reader after the writer automatically. A lint would wait hours for synthesis in `zest ci` but not in `zest lint`, and its key would come from different content depending on what else was asked for.
- Leaving declared outputs out of a directory's content, for the reason above.

# Caching
## What decides whether a task reruns
- the task's code (its syntax tree, ignoring comments, docstrings and formatting) and the Zestfile helpers it calls;
- its keyed parameter values;
- the content of every `Path` it receives;
- the results of its sources and dependencies;
- the content of the files it `@modifies`;
- `@cached(version=...)`.

**Why `Path` and not `str`:** the type marks "this file's content is an input" without a separate declaration. A string is just a string.

**Why dependencies count by what they produced, not by what they were given:** an edit that doesn't change a dependency's output, such as a comment, stops there.

**Why tool versions come from sources, not the environment:** environment variables such as `PATH` differ between machines.

## Fingerprint functions handle timestamps
`@cached(fingerprint=f)` calls `f(path) -> bytes` once per output file, and Zest compares what it returns instead of the file.

**Why:** generators that stamp the date into files are common in hardware flows. Without this, each of their reruns would look like a change and rerun expensive tasks after them. The function gets a path rather than the content, because outputs can be hundreds of MB. Like `Unkeyed`, it relies on the author: Zest can't check that the stripped parts don't matter.

## Which tasks are cached by default
- Tasks that produce files are cached.
- Tasks that produce nothing run every time, unless they are marked `@cached`.
- `@always` tasks aren't cached.

## A nondeterministic tool gives the same cached result every time
The cache keeps one valid result. To get a different result, make whatever varies, such as a seed, a parameter.

**Why:** reproducibility.

## Return values must be picklable, whether or not the task is cached
**Why:** a result may be cached, or passed to a dependant in another process or on another machine, and a task's code can't know which executor will run it.

## Each project has its own cache, in `.zest/`
Entries belong to the task's full path, so moved projects and other checkouts start with an empty cache.

**Why:**
- Entries were going to be identified by full path anyway, so a cache shared by all of a user's projects would never have shared anything between them.
- A cache in the project is on the same filesystem as the outputs, so storing and restoring can use copy-on-write clones.
- Deleting a checkout deletes its cache, rather than leaving gigabytes behind in the user's home directory.
- The size limit becomes an ordinary project setting.
- Farm jobs can write to it over the shared filesystem.
- Full paths are used because outputs can contain absolute paths, and a result made at another path might not be what a run at this one would produce.

**Accepted costs:** `git clean -fdx` deletes it, nothing limits the total across a user's projects, and a project in a synced folder uploads its cache.

**Rejected:**
- one cache per user in their cache directory;
- a cache in a temporary directory, which many systems clear on reboot.

## Invocations share the cache and don't repeat each other's work
The first entry stored wins, and storing one that already exists does nothing. A task is looked up just before it runs, so one that another invocation has just finished is restored. A task that another invocation is already running, or that would write the same outputs, waits for that run. When the run ends, the waiting invocation restores the result if it can, and otherwise runs the task itself: the run may have failed or been stopped, or been different work that writes the same place. A named task shows the other run's output while it waits.

**Why:** deterministic tasks produce the same entry anyway, and for a nondeterministic tool keeping the first matches "the cache keeps one valid result". The lookup has to happen just before a task runs in any case, because its cache key depends on what its dependencies produced.
- Without waiting, two invocations that need the same expensive results, such as two regressions over the same sweep, would each run all of it, and a tool run twice into the same directory at once can fail or leave mixed outputs.
- Waiting gives what the second invocation would have got had it started a moment after the first finished, so it changes when work happens, not what results are.
- Waiting uses none of the waiting invocation's CPUs or pools, so it carries on with other work, and two invocations of one sweep share its points.
- A failure isn't handed on, because failures aren't cached: it may come from the other invocation's machine or settings.

**Rejected:**
- Leaving it to the user: running one synthesis twice in the same place fails with or without Zest, but Zest is in a position to prevent it.
- Telling apart runs that differ only in `Unkeyed` values. They write the same outputs, so they must not run at once, and a restore ignores those values anyway.
- Operating-system file locks, which are unreliable on network filesystems (see [architecture.md](architecture.md#cache)).

## Eviction removes the entries least worth keeping
An entry's worth is the time it would take to recreate, divided by its size, and halved for each week since it was last used. Eviction happens at the end of an invocation. A small record of each run is kept after its entry goes, so `--why` and `--log` still work.

**Why:** removing the cheapest entries first, on its own, would keep expensive results from months-old commits until the cache filled with them. Size matters too: one large entry frees more space than many small ones.

## The cache has to be correct on its own
The design doesn't rely on rerunning things without the cache to catch the cache's mistakes.

## Catching undeclared inputs and outputs is deferred
Tracing the files a task's processes read and write, and enforcing declarations, is a lot of work for a marginal gain. It is described in [future.md](future.md), and the design should leave room for it.

## Incremental runs are deferred
A task receiving its own previous output as a starting point, outside its cache key, is described in [future.md](future.md).

**Why:** the result would be equivalent to a fresh run but not identical to one, which conflicts with the second goal. A design for it has to deal with that first.

## No general sharing of task outputs between people
**Why:** outputs often contain absolute paths and other details of the machine that made them. A result restored on someone else's machine wouldn't match what their own run would produce, which breaks the second goal. Explicit, versioned artifacts are planned instead (see [future.md](future.md)).

# Interactive runs
## Interactive runs aren't cached, and nor is anything downstream of them
An interactive run:
- is marked with `@interactive` or chosen through an `Interactive` parameter;
- isn't cached or restored, and has the terminal to itself;
- stops caching for everything downstream of it in that invocation.

Its own dependencies are restored as usual. Work done in a session gets back into the cached flow through the source tree.

**Why:** people often run the expensive step itself inside a tool's UI, so they can watch it, interfere with it or change it as it goes. A UI isn't just a viewer of a batch result. What the person did can't be part of a cache key, and Zest can't know which downstream results depend on it.

**Why `Interactive` and not `bool`:** it tells Zest not to restore that run. With a `bool`, the second `gui=true` would restore the first session's result. Like any parameter value, it also gives the run its own output directory.

**Rejected:** treating the UI as a viewer that is downstream of a cached batch job.

## Other tasks keep running during an interactive run
Their output and the status line are held back until it finishes. An interactive run also works without a terminal.

**Why:** a person can be in a tool's UI for hours, and pausing everything else would leave CPUs and farm jobs idle. UIs open their own windows, so refusing to run without a terminal would stop people starting them from an editor.

# Running commands
## `sh` takes t-strings and quotes values itself
Each value in a t-string is quoted, and an iterable expands into separate arguments. Zest warns about f-strings with values in them, and about quotes written around values. `env=` adds to the inherited environment.

**Why:** a t-string keeps values separate from the command text until `sh` renders it, so the quoting is done in one place. It requires Python 3.14. `env=` adds rather than replaces because that is what people want nearly every time.

**Rejected:** passing tasks list subclasses whose string form is space-separated. That breaks on values that need quoting, and it depends on how the user happens to format the list.

## Zest doesn't print return values
Return values are for the tasks that depend on a task. A task that wants to show something prints it. A source named on the command line is the exception: its result is what it is for, so `zest design_files` prints it, one line for each item of a list.

**Why:** opting in is a single `print`, while opting out would need a decorator. A source has no output to look at instead.

## Named tasks show their output live
The tasks named on the command line stream their output as it happens, with each line prefixed by its task when more than one is running. Other tasks stay quiet unless they fail.

**Why:** with every CPU in use by default, tasks usually run in parallel. Printing a named task's output only when it finished would leave someone looking at a status line for the length of a synthesis run.

**Rejected:** printing each named task's output as one block when it finishes.

## Zest doesn't ask questions
When it needs a decision, such as before overwriting a file you edited, it stops with an error that says what to do. That includes `zest --cache --clear`. Warnings go to stderr, start with `warning:`, and don't change the exit status.

**Why:** a question in the middle of a parallel run is awkward, and it hangs scripts and CI. Zest then behaves the same in a terminal, in CI and in an editor.

# Tests
## Tests run through pytest
- `@test` marks a task as a test and implies `@cached`.
- A plugin collects `Zestfile.py` files.
- A test that sweeps its own parameter becomes one pytest item per point, while a test that depends on a fan-out is a single item.
- Tests are grouped with pytest marks, written with Zest's own `mark` (`@mark.nightly`).

**Why:**
- Tests then show up in editors' test views and in CI systems' test reports without any Zest-specific integration.
- Zest's `mark` records the marks without importing pytest. A Zestfile's top level runs on every `zest` command, including tab completion, and importing pytest takes about 130 ms, which alone is more than completion's 100 ms target.

# Settings
## Settings come from five places
In order of precedence: command-line flags, environment variables, `zest.local.toml`, the Zestfile, then `[tool.zest]` in `pyproject.toml`. Settings in `zest.local.toml` go in a `[tool.zest]` table, as in `pyproject.toml`. They are read only from the project root.

**Why:** this is the usual order: the most specific and personal place wins. The shared table name lets a setting move between the two files unchanged, and keeps settings apart from parameter defaults. Settings apply to the whole project, so a `zest.local.toml` next to some other Zestfile can't change them.

## `-j` sets the `cpus` setting, not `jobs`
**Why:** the guide already uses `jobs` as a task parameter, and `cpus` matches the resource that `@uses(cpus=...)` counts against.

# Parallelism and compute farms
## Resources are counted, not understood
Tasks say what they use with `@uses`, executors say what they have in the same terms, and pools are limits shared by all executors. Apart from `cpus`, Zest doesn't know what any name means. A resource an executor doesn't list is unlimited on it. `local-resources` describes the local machine.

**Why:** limits on licences, memory or GPUs work without Zest knowing anything about the tools or machines involved, and the same model covers the local machine, a farm and a single big host.

**Rejected:** separate `workers` and `cpus` options for executors that run many tasks per job. Declaring what an executor has covers both.

## A pool's limit belongs to the Zestfile that declares it
Usage is counted across the whole invocation, but each Zestfile's tasks are held to its own limit. An included Zestfile that doesn't declare a pool takes the limit from the Zestfile that includes it. Tasks waiting for a pool aren't served in any particular order.

**Why:** different parts of a project can be given different limits without Zest deciding which is right. Taking the limit from the including Zestfile stops one forgotten `pools()` line from removing the limit altogether. Serving waiting tasks in order wouldn't make anything finish sooner, because every one of those jobs needs a licence either way.

## Tasks that don't fit
A task that asks for more CPUs than an executor has runs on its own there. A task that needs more of any other resource than any executor in use can give is an error before anything runs. `--force` runs it anyway, on its own.

**Why:** declaring more CPUs than a laptop's `-j` is common and harmless, so refusing it would just get in the way. Any other shortfall, such as a GPU on a machine that has none or more licences than a pool allows, would otherwise leave the task waiting for good. `--force` is there for when the user knows better, for example when a pool was declared too small.

## Executors are command templates, or Python when a template isn't enough
A job calls back into Zest, which runs the task it was given, or more than one if the executor allows. A Python executor has `submit`, an optional `submit_interactive` and `close`, and returns jobs with `wait` and `cancel`. This needs a filesystem shared with the farm, with the same Python environment at the same path.

**Why:** most job schedulers have a submit command that waits for the job, so a template keeps Zest independent of any scheduler. Allowing more than one task per job means an executor can reserve a large host and run everything on it. `close` lets such an executor release the host.

## Several executors can be used at once
`--on` (the `executor` setting) takes a list, or `all`. Each task goes to the first executor in the list with room for it. `@runs_on(..., required=True)` keeps a task on the executors it can actually run on.

**Why:** using every executor at once gets the most work done. A plain `@runs_on` is a preference that `--on` can override. `required=True` is for tasks where sending them elsewhere would just fail, such as a tool that is only installed on the farm.

## A ready-made "reserve a host" executor is deferred
**Why:** anyone can build one in Python with `close`, and nothing in the current design has to change to add one later. A ready-made one can wait until a real farm setup shows what it needs. See [future.md](future.md).

# Documentation
Docs that are kept don't name specific third-party tools such as synthesis, simulation or formal tools, or job schedulers. They use placeholders like `synth-tool` and `farm-submit`.

**Why:** Zest shouldn't read as a tool built around any one vendor's flow.

# Zest
Zest runs tasks defined in a `Zestfile.py`. 
It is meant to be the only thing anyone on a project needs to run: every build, check and chore is a task.
Tasks can be discovered by running `zest` on its own. 
Zest has extensive caching capabilities, so it is well suited to managing highly paramterised projects, where running tasks needlessly is expensive.

# Tasks
The core unit of work in a Zestfile is a task, which is an ordinary Python function defined in the Zestfile. A task can do anything, Zest puts no limits on what it may do. Zest works best, though, when tasks are deterministic, self-contained pieces of work whose results can be cached.

```python
# Zestfile.py
def hello(name: str):
    """Say hello."""
    print(f"hello, {name}!")
```
```console
$ zest hello name=John
hello, John!
```

Only functions *defined* in a Zestfile are tasks. Functions whose names start with `_` are helpers rather than tasks, and functions imported from ordinary Python modules are never tasks.

You can give any number of tasks on the command line. Zest runs them as one graph, so a dependency shared by two of the tasks runs only once.

A task fails if it raises an exception. Raise `TaskFailed("message")` to fail with a message and no traceback.

Zest doesn't print what a task returns. Return values are for the tasks that depend on it. To show something when a task runs, print it. To find the files a task built, use `--where`, which prints the task's output directory.

## Helpers
### `sh`
`sh` runs a shell command. Its output is forwarded to the terminal (unless `quiet=True`) and is also captured in the task's log.

```python
result = sh("echo hello")
result.out    # captured stdout
result.err    # captured stderr
result.code   # exit code
```

- A non-zero exit code raises an exception, so the task fails. Pass `check=False` to handle the exit code yourself.
- `cwd=` and `env=` set the working directory and environment for the command.
- `shell=` chooses the shell. Otherwise the system default is used.

Use a t-string to put values into a command. `sh` quotes each value for you, and expands a list (or any other iterable) into separate arguments:

```python
srcs = [Path("rtl/a b.sv"), Path("rtl/c.sv")]
sh(t"lint-tool --top {top} {srcs}")    # runs: lint-tool --top soc 'rtl/a b.sv' rtl/c.sv
```

Don't put quotes around values yourself. A plain string is fine for a command that has no values put into it. Zest warns when a Zestfile passes `sh` an f-string with values in it, or puts quotes around a value in a t-string, because both usually mean the quoting is wrong.

# Dependencies
Tasks are most useful when combined into a graph. A task depends on another task by giving one of its parameters the default value `needs(...)`. That parameter then receives the dependency's return value:

```python
def generate(*, out: Out) -> Path:
    path = out / "name.txt"
    path.write_text("John")
    return path

def greet(name_file=needs(generate)):
    print(f"hello, {name_file.read_text()}!")
```

The parameter can have any name, and `needs` accepts any expression, so tasks from other Zestfiles are used the same way: `model=needs(cmodel.build)`.

`needs` can also fix some of the dependency's parameters for that one link:

```python
def compare(small=needs(synth, width=8), large=needs(synth, width=64)):
    ...
```

Any parameter that isn't fixed like this is passed through from the invocation (see [Parameters](#parameters)).

If a dependency has to run first but you don't use its return value, use the decorator form:

```python
@needs(generate_headers)
def build():
    ...
```

Tasks are only ever linked explicitly, not by name. Parameters are different: they *do* link by name, because they are command-line names (see [Parameters](#parameters)).

## Fanning out
`each(...)` runs a dependency once for each value:

```python
def regress(runs=needs(sim, seed=each(range(100)))):
    """Run 100 seeds and summarise them."""
    failed = [key.seed for key, result in runs.items() if not result.passed]
    ...
```

The parameter receives a mapping from values to results:

- Keys are named tuples of the swept parameters, so `key.seed` works.
- With one swept parameter you can look a result up by its value, `runs[3]`. With several, use a tuple in the order they're declared: `runs[3, "small"]`.
- `runs.values()` gives the results in sweep order.

Several `each` values give every combination: `needs(sim, seed=each(range(10)), config=each(configs))`. `each` accepts any of these:

- a list or other iterable;
- a source or task whose result is iterable, e.g. `each(properties)`;
- a function of parameters, e.g. `each(lambda n: range(n))`, where `n` becomes a parameter of the task.

Each point is a separate run of the dependency, cached on its own and run in parallel with the others.

A task can also sweep one of its own parameters by default:

```python
def sim(seed: int = each(range(100)), *, out: Out) -> SimResult:
    ...
```

`zest sim` runs all 100 seeds, and `zest sim seed=3` runs one. A task that depends on `sim` receives a single result if it fixes `seed`, either in `needs(sim, seed=3)` or by having a `seed` parameter of its own. Otherwise it receives a mapping. It still receives a mapping, with one entry, when `seed=3` is given on the command line, so its code doesn't have to handle two shapes.

## Choosing a dependency from a parameter
```python
def flow(impl=needs(choose("target", fpga=fpga_flow, asic=asic_flow))):
    ...
```

`target` becomes a parameter with the choices `fpga` and `asic`, and `--help` shows both branches.

## The graph should always be declared
Dependencies should only ever be declared with `needs`. A task should never  call another task while it runs, so that Zest knows the shape of the graph before anything runs, which allows `--plan`, `--help` and scheduling to work.

The number of points in a fan-out can depend on results. Zest works it out before running anything when the values come from parameters, sources or cached tasks. `--plan` shows the count as unknown (`prove × ?`) when the values come from a task that has to run first.

> [!NOTE]
> With these restrictions, you can't write patterns that require a task to "keep trying until one works". Sweep the candidates and pick the best instead, which runs them in parallel and caches each one, or write the loop inside a single task.

## When a dependency fails
A task that raises an error has no result, so nothing that depends on it runs. Zest reports tasks that couldn't run with the error. With `--keep-going`, independent tasks carry on, including the other points of a fan-out.

To summarise a regression that includes failures, keep the pass/fail decision out of the task being fanned out (see [Separate the work from the judgement](#separate-the-work-from-the-judgement)). The summary then depends on the work, which succeeds, and makes the judgement itself.

# Sources
A source is an input that is evaluated on every invocation and never cached. Its result decides whether the tasks that depend on it need to re-run. Sources should be cheap to evaluate, for example a list of files, a tool's version, or some configuration.

```python
# A static source: files and globs, relative to this Zestfile.
configs = source("config.toml", "configs/*.yaml")

# A dynamic source: a function, evaluated on every invocation.
@source
def design_files(top: str) -> list[Path]:
    """Every source file reachable from `top`."""
    return _find_design_files(top)

@source
def tool_version() -> str:
    return sh("synth-tool --version", quiet=True).out
```

A task uses a source the same way it uses any other dependency, e.g. `srcs=needs(design_files)`. A source can take parameters and use `needs` just like a task. `@source` behaves like `@always` plus `@hidden`: the source is evaluated every time, but the tasks that depend on it only rerun when its result changes.

Language plugins are ordinary Python libraries that provide sources and helpers. For example, a plugin might provide a source that follows a language's includes and imports to find every file a design depends on.

Keep the top level of a Zestfile cheap. It runs on every `zest` invocation, including listing tasks and tab completion. Put anything expensive, such as globbing a large tree or running a command, inside a source, which is only evaluated when it is needed.

# Outputs
## Output directories
A task that produces files should take an `out: Out` parameter. Zest gives the task a directory next to the Zestfile, for example `zest-out/synth/top=soc,width=32/`. The directory is unique to the task and to every parameter value it receives, including the values it passes on to its dependencies. `Unkeyed` parameters aren't part of the name.

```python
@needs(tool_version)
def synth(top: str, width: int = 32, srcs=needs(design_files),
          recipe: Path = Path("flows/synth.cfg"), *, out: Out) -> Path:
    """Synthesise `top`. Takes about two hours."""
    sh(t"synth-tool --top {top} --width {width} --recipe {recipe} {srcs}", cwd=out)
    return out / "netlist.v"
```

Everything written into `out` is the task's output, and it is cached and restored as a unit: file contents, permissions, symlinks and the task's log. Because the directory depends on the parameter values, different parameterisations never overwrite each other and many of them can exist side by side. `zest synth width=16 --where` prints the directory.

Some tools leave scratch files in their working directory. Give those tasks a `Scratch` directory instead, which is never cached:

```python
def run(*, tmp: Scratch):
    sh("some-tool", cwd=tmp)
```

## `@creates`
Use `@creates` for the few outputs that have to live at a fixed place in the source tree, such as generated files that other tools look for. The path can use the task's parameters:

```python
@creates("src/generated/{block}_regs.svh")
def regs(block: str, spec: Path = Path("spec/regs.yaml")):
    ...
```

## `@modifies`
Use `@modifies` for a task that edits files in place, such as a formatter or a generator that rewrites part of a checked-in file:

```python
@modifies("rtl/**/*.sv")
def fmt():
    """Format all RTL in place."""
    sh("formatter --in-place rtl")
```

Each time the task runs, Zest records the content of the modified files before and after. The next time it is requested:

- If the files match a recorded *before* state, and the task's other inputs are unchanged, Zest restores the matching *after* state instead of running the task.
- If the files match the *after* state of that same execution, the change has already been applied, so the task is skipped.
- Otherwise the task runs. In particular, it always runs on file content Zest hasn't seen before.

Each change, therefore, is applied at most once per file state. That makes edits like "insert this block" safe to request again and again. A task that should apply again every time it's run, such as bumping a version number, should be `@always`. If you force re-run a `@modifies` task (with `--re-run`), and Zest sees the file change again, it warns that running the task twice isn't the same as running it once.

## Rules for outputs
- Outputs should be declared up front, either as parameters or as decorators, so Zest knows what a task produces without running it.
- Each file should have exactly one task that writes it, and each parameterisation of a task should write different paths. A task that wants to change another task's output should write a new file of its own.
- Restoring from the cache never overwrites your work. Zest only overwrites a file if it is missing or if its current content was written by Zest. If you have edited the file, Zest stops and asks you to delete it or pass `--force`.
- Return values are cached alongside outputs, so they must be picklable.

# Caching
## What makes a task rerun
A cached task reruns only when one of these changes:

- **Its code.** This is the function's body (ignoring comments, docstrings and formatting) and the Zestfile helpers it calls.
- **Its parameter values**, except for `Unkeyed` ones (see [Parameters that don't affect results](#parameters-that-dont-affect-results)).
- **The content of any `Path` it receives**, whether from a parameter, a source or a dependency.
- **The results of its sources and dependencies:** their return values and the content of their outputs.
- **The content of the files it `@modifies`**, as described above.

Zest can't track every piece of Python a task might reach, so a task can also be given a version number, and changing it forces a rerun: `@cached(version=2)`.

Zest treats a `Path` as "the content of this file is an input". A `str` is just a string, even if it happens to look like a path.

A dependency counts by what it *produced*, not by what it was given. So if an edit, such as a changed comment, leaves a dependency's output unchanged, the tasks after it don't rerun. This doesn't work for outputs that embed the time they were made. For those, a task can supply a function that removes the parts that vary before outputs are compared: `@cached(fingerprint=_strip_timestamps)`.

To make a task depend on a tool, depend on a source that returns the tool's version, like `tool_version` above. Don't rely on environment variables such as `PATH`, which differ from machine to machine.

## Which tasks are cached
- A task that produces files is cached. That means it takes `out`, or uses `@creates` or `@modifies`.
- A task that produces nothing runs every time. Mark it `@cached` if it is worth skipping when its inputs haven't changed, such as a lint or a long-running check. It is then skipped if it last succeeded with the same inputs.
- `@always` marks a task that must never be cached, even if it produces files. Examples are utility tasks and tasks that fetch something. For tasks that open a tool's UI, see [Interactive tasks](#interactive-tasks). An `@always` task only reruns itself: the tasks that depend on it rerun only if its result changes.

The task list that `zest` prints marks which tasks are cached.

## Cache hits
When Zest skips a task, it restores the task's outputs and return value and prints one line:

```
synth (top=soc width=32)  restored — ran 3 days ago, saved 2h04m
```

A restored task doesn't run, so its output, including anything it printed, isn't shown again. `zest synth top=soc width=32 --log` shows the full log of the original run. `--plan` and `--why` (see [Command line](#command-line)) show what would rerun and why, before anything runs.

## Separate the work from the judgement
Keep expensive work and pass/fail decisions in separate tasks. The expensive task succeeds whenever its tool ran, and its result is cached. A cheap task then reads the reports and fails if the result isn't good enough:

```python
def check_timing(netlist=needs(synth)):
    """Fail if the synthesised design misses its timing target."""
    if _worst_slack(netlist.parent / "timing.rpt") < 0:
        raise TaskFailed("timing target not met")
```

A failing check then takes seconds to re-evaluate, and the expensive task never reruns just to reproduce the same failure.

## Tasks that don't always give the same result
Some tools give different results from one run to the next. The cache keeps one valid result and returns it every time, which makes results reproducible. If you want a different result, make whatever varies, such as a seed, a parameter.

## Cache size
- `@cached(local=["waves/**"])` keeps the matching outputs in the output directory but never copies them into the cache. A cache hit then needs the local copy to still be intact; if it isn't, the task reruns. Use this for very large outputs that are cheaper to regenerate than to store.
- `zest --cache` shows, for each task, how much space its cache entries use and how much time they have saved.
- When the cache reaches its size limit, the entries that are cheapest to recreate are removed first. Zest keeps a small record of every run even after its entry is removed, so `--why` and `--log` still work.

# Interactive tasks
Some runs need a person, for example opening a tool's UI to run an expensive step in it, watch it happen, or change it as it goes. These runs can't be cached, because their results depend on what the person did.

Mark a task that is always interactive with `@interactive`. If a task has both a batch mode and an interactive mode, give it an `Interactive` parameter:

```python
def synth(top: str, gui: Interactive = False, srcs=needs(design_files), *, out: Out) -> Path:
    mode = "--gui" if gui else "--batch"
    sh(t"synth-tool {mode} --top {top} {srcs}", cwd=out)
    return out / "netlist.v"
```

`zest synth` runs the batch mode, which is cached as usual. `zest synth gui=true` opens the UI. An interactive run:

- is never cached and never restored;
- has the terminal to itself: it starts once its dependencies are done, and nothing else prints while it runs;
- gets its own output directory, because `gui=true` is part of the directory name, so it never overwrites the batch result;
- stops caching downstream of it. In that invocation, every task that depends on the interactive run runs, and its results aren't stored, because Zest can't know what the person changed.

The interactive run's own dependencies are restored from the cache as usual, so the UI opens quickly with the same inputs a batch run would use.

Interactive work gets back into the cached flow through the source tree. If a session changes a file that a batch task uses as an input, the next batch run picks up the change like any other edit.

Use `Interactive` rather than a plain `bool`. With a `bool`, the second `zest synth gui=true` would restore the first session's result instead of opening the UI.

# Tests
Mark a task as a test with `@test`:

```python
def sim(seed: int = 1, *, out: Out) -> SimResult:
    ...

@test
def sim_passes(seed: int = each(range(100)), result=needs(sim)):
    """One test per seed."""
    if not result.passed:
        raise TaskFailed(result.summary)

@test
def regression(runs=needs(sim, seed=each(range(100)))):
    """One test covering every seed."""
    failed = [key.seed for key, r in runs.items() if not r.passed]
    if len(failed) > 2:
        raise TaskFailed(f"seeds {failed} failed")
```

A test is a task, so `zest sim_passes` runs it. `@test` implies `@cached`: a test that passed is skipped while its inputs haven't changed. In the example, `sim_passes` and `regression` share the same 100 `sim` runs.

## Running tests with pytest
Installing Zest also installs a pytest plugin that collects `Zestfile.py` files, so running `pytest` in a directory runs the tests of every Zestfile below it. Editors and CI systems that understand pytest therefore show Zest tests like any other tests, for example in an editor's test view or in JUnit XML reports.

- **Parameterised tests:** a test that sweeps one of its own parameters appears as one pytest test per point, like `pytest.mark.parametrize`. In the example, `sim_passes` appears as `Zestfile.py::sim_passes[seed=3]` and so on. A test that depends on a fan-out, like `regression`, is a single test.
- **Marks:** pytest marks work directly on test tasks, e.g. `@pytest.mark.nightly` and then `pytest -m nightly`. `-k` and test IDs work as usual.
- **Outcomes:** a test that raises is reported as *failed*. A test whose dependency failed is reported as an *error*, naming the dependency, and that dependency's failure is reported only once. Failure reports include the end of the log, the chain of tasks and a command that reruns just the failing task.
- **Cached passes** are reported as passed and marked as cached in pytest's verbose output. `pytest --zest-rerun` ignores the cache.
- **Scheduling:** Zest runs the selected tests with its own scheduling, parallelism and executors, and pytest reports each test as it finishes.
- **No duplicates:** a test is collected only from the Zestfile that defines it, so tests that another Zestfile includes aren't collected twice.

# Running in parallel and on compute farms
## Parallel jobs
Zest runs each task as soon as its dependencies are done, up to the limits you set. `-j 16` lets local tasks use 16 CPUs in total, and each task uses one CPU unless it says otherwise.

Tasks declare what they use with `@uses`. Apart from `cpus`, the names mean nothing to Zest; it just counts. So a limited resource, such as a tool licence, is simply another pool:

```python
pools(licence_a=4)

@uses(cpus=8, mem_gb=32, licence_a=1)
def place_and_route(...):
    ...

@uses(cpus=lambda jobs: jobs)          # amounts can depend on parameters
def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
    ...
```

While tasks run in parallel, Zest shows a live status line of what is running. It prints the full output only of the tasks you named on the command line and of tasks that fail, each as one block when the task finishes. Every task's output is in its log (`--log`). An interactive run has the terminal to itself.

## Compute farms
An executor sends whole tasks to somewhere else to run, such as a compute farm. The job runs `zest` on the farm machine to execute that one task. This needs a filesystem shared between your machine and the farm, with the same Python environment at the same path.

Most job schedulers have a submit command that waits for the job to finish, so an executor is usually just a command template:

```python
executor("farm",
         submit="farm-submit --cpus {cpus} --mem {mem_gb}G --wait -- {command}",
         interactive="farm-submit --interactive --cpus {cpus} -- {command}",
         max_jobs=500)
```

For anything a template can't express, write an executor in Python. It needs to do three things: submit a command with the task's resources, report when the command finishes and its exit code, and cancel it.

- Tasks run locally by default. `@runs_on("farm")` sets a task's default executor, and `--on=farm` or `--on=local` overrides it for one invocation.
- Sources always run locally, because Zest needs their results to plan.
- Interactive runs use the executor's `interactive` command. If the executor doesn't have one, they run locally.
- `max_jobs` limits each executor separately, while pools such as licences are shared by all executors.
- Ctrl-C cancels running jobs.

# Working directories
Relative paths in a Zestfile are relative to the directory of the Zestfile that defines the task, wherever `zest` was run from. That covers paths in `source(...)`, `@creates`, `@modifies` and `Path` defaults, and commands run with `sh`. The paths Zest passes to a task, such as sources, outputs and dependency results, are absolute, so a task can safely run commands in another directory with `sh(..., cwd=out)`.

Paths given on the command line are relative to the directory you ran `zest` from, so tab-completed paths work from anywhere.

# Using tasks from other Zestfiles
`include` loads another Zestfile, given its path relative to this one. Each line below is an alternative:

```python
                                    # Run with:
cmodel = include("cmodel")          # zest cmodel.build
build = include("cmodel").build     # zest build
cbuild = include("cmodel").build    # zest cbuild
```

The path can be any directory, including `../shared` or names that aren't valid Python identifiers. An included Zestfile's tasks run in their own directory and use their own `@parameter` definitions.

You can also run any task in any Zestfile by path, without including it: `zest cores/cpu:build`. If you don't give a path, `zest` uses the nearest Zestfile in the current directory or above it.

# Hiding tasks
Functions whose names start with `_` are not tasks. Tasks marked `@hidden`, which includes all sources, can still be run but aren't shown in the task list. `zest --list --all` shows them too.

# Parameters
You can supply a task parameter from the command line as `key=value`, unless the parameter is a dependency (`needs`), an output (`Out` or `Scratch`) or pass-through arguments (`*args`):

```python
def say_hello(name: str, times: int = 1):
    for _ in range(times):
        print("hello,", name)
```
```console
$ zest say_hello name=John times=2
```

## One set of values per invocation
A `key=value` on the command line applies to every task in the invocation that has a parameter with that name, including dependencies. For example, `zest check_timing top=alu` passes `top` to both `synth` and `design_files`. A task's command-line parameters are therefore its own plus those of everything it depends on. `zest check_timing --help` lists them all, along with the task each one comes from.

To give a value to just one task, or to just one included Zestfile, add a prefix: `synth.width=16`, `cmodel.top=model`.

Parameters link by name because they are command-line names. Tasks don't link by name (see [Dependencies](#dependencies)).

Zest reports an error, with a suggestion when there's a close match, for any of these:

- an unknown parameter name;
- a value that can't be converted to the parameter's type;
- a missing required parameter.

## Types
The type hint decides how a value is read from the command line:

| Type | Accepts |
|---|---|
| `str` | any text |
| `int`, `float` | numbers |
| `bool` | `true`/`false`, `yes`/`no`, `on`/`off`, `1`/`0` |
| `Path` | a path, relative to the directory you ran `zest` from |
| `Literal["a", "b"]` | one of the listed values |
| an `Enum` | the name of a member |
| `list[X]` | comma-separated values: `seeds=1,2,3` |
| `X \| None` | `none`, or an `X` |
| `X \| Y` | tried in order |
| anything else | needs a `@parameter` to convert it |

Zest uses the choices from `Literal` and `Enum` for tab completion, `--help`, and "did you mean" errors.

## Shared parameters: `@parameter`
When a parameter means the same thing across many tasks, define it once:

```python
@parameter
def board(name: Literal["small", "large"] = "small") -> Board:
    """Target board."""
    board = BOARDS[name]
    if not board.is_available():
        raise ValueError(f"{name} isn't available on this machine")
    return board
```

The function takes a single argument, which is the raw command-line value along with its type and default. It returns the value that tasks receive. Every task in the same Zestfile that has a parameter called `board` gets this value. The docstring is shown by `zest` and by `--help`.

Some choices can't be listed in a `Literal` because they depend on the project's contents. For those, give `@parameter` a function that lists them:

```python
@parameter(choices=lambda: _list_top_modules())
def top(name: str = "soc") -> str:
    """Top-level module."""
    return name
```

A `@parameter` applies to the tasks of the Zestfile that defines it. The raw value given on the command line is shared by name across the whole invocation, and each Zestfile's definition converts it for that Zestfile's own tasks. Zest warns when two Zestfiles in the same invocation define the same parameter with different types.

## Parameters that don't affect results
Mark parameters such as thread counts or verbosity as `Unkeyed`, so that changing them doesn't rerun a cached task:

```python
def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
    ...
```

Only do this when the outputs don't depend on the value - Zest doesn't have any way to check that this is correct for you.

## Presets and personal defaults
A project with many parameters can define presets:

```python
presets(
    small=dict(width=8, depth=4),
    large=dict(width=64, depth=32),
)
```
```console
$ zest synth --preset small width=16   # values on the command line win
```

Personal defaults go in a `zest.local.toml` next to the Zestfile. Don't commit this file.

```toml
jobs = 16
```

Zest takes each value from the first of these that sets it: the command line, the preset, `zest.local.toml`, then the default in the code. `--help` shows where each value came from.

## Aliases
`bind` creates a new task with some of the parameters fixed. It is listed like any other task:

```python
small_synth = synth.bind(width=8)
```

## Passing arguments through
A task with `*args` receives everything after `--` on the command line, unchanged:

```python
def sim(seed: int = 1, *args: str, out: Out):
    sh(t"simulator --seed {seed} {args}", cwd=out)
```
```console
$ zest sim seed=3 -- --verbose --trace
```

# Command line
```console
$ zest      # list tasks and shared parameters
$ zest <task>... [key=value]... [flags] [-- args]
```

| Flag | What it does |
|---|---|
| `--help`, `-h` | With task names, shows everything about those tasks: each parameter (including those of dependencies) with its type, choices, default and where its value comes from, plus the dependency chain and where outputs go. |
| `--list [--all]` | Lists tasks. `--all` includes hidden tasks. |
| `--plan` | Shows what would happen, without running anything: for each task, whether it would be restored, run or evaluated, and why. |
| `--why` | Explains why a task would rerun, naming the file, parameter, dependency or code that changed. |
| `--log` | Shows the log of a task's most recent run, cached or not. |
| `--where` | Prints a task's output directory. |
| `--rerun[=task,...]` | Ignores the cache for all tasks, or just for the listed ones. Results are still stored. |
| `--keep-going`, `-k` | Keeps running independent tasks after one fails. |
| `-j <n>` | Lets local tasks use `n` CPUs in total. |
| `--on <executor>` | Runs tasks with the given executor, e.g. `--on=farm` or `--on=local`. |
| `--preset <name>` | Applies a preset. |
| `--force` | Lets restoring files from the cache overwrite files you have edited. |
| `--cache` | Shows cache usage and lets you clear it. |
| `-C <dir>` | Runs as if `zest` were started in `<dir>`. |
| `--completions <shell>` | Prints a tab-completion script for your shell. |

Tab completion covers task names, parameter names and choice values, and completes `Path` values as files.

```console
$ zest
Tasks                                          ● = cached
  synth          ●  Synthesise `top`. Takes about two hours.
  check_timing      Fail if the synthesised design misses its timing target
  fmt            ●  Format all RTL in place
  cmodel.build   ●  Build the reference model

Parameters
  top   = <str>          Top-level module    default soc
  board = small|large    Target board        default small

$ zest check_timing --help
check_timing — Fail if the synthesised design misses its timing target
  top   = <str>     Top-level module    default soc    (via synth, design_files)
  width = <int>                         default 32     (via synth)
  needs: synth ← design_files, tool_version

$ zest check_timing --plan
  design_files, tool_version   evaluate
  synth                        run       rtl/alu.sv changed since the last run with these parameters (last took 2h04m)
  check_timing                 run       not cached

$ zest check_timing widht=16
error: nothing in this invocation takes `widht`. Did you mean `width`?
```

When a task fails, Zest prints the chain of tasks that led to it and a command that reruns just the failing task:

```
check_timing → synth (top=alu width=16) failed
  rerun with: zest synth top=alu width=16
```

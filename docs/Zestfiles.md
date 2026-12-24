# Zest
Zest runs tasks defined in a `Zestfile.py`. 
It is meant to be the only thing anyone on a project needs to run: every build, check and chore is a task.
Tasks can be discovered by running `zest` on its own. 
Zest has extensive caching capabilities, so it is well suited to managing highly parameterised projects, where running tasks needlessly is expensive.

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

A Zestfile imports what it uses from Zest like any other Python module, e.g. `from zest import needs, sh, Out`. The examples below leave the imports out.

Only functions *defined* in a Zestfile are tasks. Functions whose names start with `_` are helpers rather than tasks, and functions imported from other modules aren't tasks of the Zestfile.

You can give any number of tasks on the command line. Zest runs them as one graph, so a dependency shared by two of the tasks runs only once.

A task fails if it raises an exception. Raise `TaskFailed("message")` to fail with a message and no traceback.

Zest doesn't print what a task returns. Return values are for the tasks that depend on it. To show something when a task runs, print it. To find the files a task built, use `--where`, which prints the task's output directory. The one exception is a source named on the command line, which prints its result (see [Sources](#sources)).

## Helpers
### `sh`
`sh` runs a shell command. Its output is forwarded to the terminal (unless `quiet=True`) and is also captured in the task's log.

In an interactive run that has a terminal (see [Interactive tasks](#interactive-tasks)), a command that isn't `quiet` runs on that terminal, so it can read what you type. Its output is in the log, and `out` and `err` of its result are empty. A `quiet` command runs as in any other run.

```python
result = sh("echo hello")
result.out    # captured stdout
result.err    # captured stderr
result.code   # exit code
```

- A non-zero exit code raises an exception, so the task fails. Pass `check=False` to handle the exit code yourself.
- `cwd=` sets the working directory for the command.
- `env=` adds variables to the environment the command inherits. A value of `None` removes a variable.
- `shell=` chooses the shell. Otherwise the system default is used.
- When a task returns, Zest stops any process it left running, such as a daemon a command started, and warns that it did. Finding processes that detached relies on the platform (Linux can; macOS and Windows may miss some). A task that needs a process to outlive it should run in a different task or tool.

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

`target` becomes a parameter with the choices `fpga` and `asic`, and `--help` shows both branches. The parameter is required unless you give it a default: `choose("target", fpga=fpga_flow, asic=asic_flow, default="fpga")`.

## The graph should always be declared
Dependencies should only be declared with `needs`. A task shouldn't call another task while it runs, so that Zest knows the shape of the graph before anything runs, which allows `--plan`, `--help` and scheduling to work.

The number of points in a fan-out can depend on results. Zest works it out before running any task when the values come from parameters, sources or cached tasks, and `--plan` shows it, e.g. `prove × 3`. When the values come from a task that has to run first, or from a source that needs such a task, `--plan` shows the count as unknown: `prove × ?`.

> [!NOTE]
> With these restrictions, you can't write patterns that require a task to "keep trying until one works". Sweep the candidates and pick the best instead, which runs them in parallel and caches each one, or write the loop inside a single task.

## When a dependency fails
A task that raises an error has no result, so nothing that depends on it runs. Zest reports tasks that couldn't run with the error. With `--keep-going`, independent tasks carry on, including the other points of a fan-out.

To summarise a regression that includes failures, keep the pass/fail decision out of the task being fanned out (see [Separate the work from the judgement](#separate-the-work-from-the-judgement)). The summary then depends on the work, which succeeds, and makes the judgement itself.

# Sources
A source is an input that is evaluated on every invocation and isn't cached. Its result decides whether the tasks that depend on it need to rerun. Sources should be cheap to evaluate, for example a list of files, a tool's version, or some configuration.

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

A static source gives a list of absolute `Path`s. Each argument is a file name or a glob, and the files come in the order of the arguments, each argument's own files sorted by path, so the order is the same on every machine. A file that several arguments match is listed once, at its first place.

- A `str` with a `*` or `?` is a glob, and any other `str` is a file name. `*` matches any characters within one name, `?` one character, and `**` any number of directories, so `rtl/**/*.sv` finds every `.sv` file under `rtl`. `[` and `]` are ordinary characters. Patterns use `/` on every platform.
- A `Path` argument is always a file name, never a glob.
- Names are compared exactly, in every part of a pattern and on every platform, so `Rtl/*.sv` doesn't match `rtl/top.sv` even where the file system ignores case.
- A wildcard doesn't match a name that starts with `.`, unless the pattern's own part starts with one.
- `**` doesn't go into directories that start with `.`, such as `.git`, or into the places tasks put their outputs: any directory named `zest-out`, the directory the `output-dir` [setting](#settings) gives, and the directories of `Out` templates. In a template, each `{...}` stands for part of one name, so `build/{top}/` keeps `**` out of every directory that matches `build/*`. The output locations are those of the source's own Zestfile and the Zestfiles it includes, so a source lists the same files wherever `zest` is run from. A static source isn't ordered after any task, so a file it found in an output location could be read before or while a task writes it.
- A path you write out, or a pattern that names the directory, reaches files in those directories: `zest-out/synth/*.v` or `build/*/*.v`.
- `exclude=` leaves files out: `source("**/*.sv", exclude=["vendor/**", "rtl/old_*.sv"])`. Its names and globs follow the same rules as the source's own and start at the same directory, and a file that any of them matches isn't listed. A pattern that ends in `/**` leaves out everything below that directory, whatever the names, and `**` doesn't go into it. An `exclude` pattern that matches nothing isn't an error, but a glob whose files it all leaves out counts as matching nothing.
- Only files are listed. A link to a file is listed under its own path, and `**` follows links to directories. The paths are absolute and normalised, and links in them aren't resolved.
- Relative patterns start at the directory of the Zestfile that owns the source. A source that no Zestfile owns, such as one a library defines at its top level, starts at the project root.

A name that doesn't exist, a name that is a directory, a link to nothing, and a glob that matches no file are errors when the source is evaluated, so that a typo doesn't quietly drop a file. The message names the pattern, and for a missing name suggests a close match. Write `source("gen/*.sv", allow_empty=True)` for a glob that may match nothing, such as a directory of generated files that doesn't exist yet. Files that don't exist yet aren't listed, so a static source doesn't order its dependants after a task that creates the files it lists. To depend on files a task creates, write a dynamic source that lists them and takes the task with `needs`.

Naming a source on the command line evaluates it and prints its result: one line for each item of a list or tuple, otherwise the text of the result. Relative `Path`s a source or a task returns are made absolute, against the directory the code ran in, so a `Path` names the same file wherever it is read.

A task uses a source the same way it uses any other dependency, e.g. `srcs=needs(design_files)`. A source can take parameters and use `needs` just like a task. `@source` behaves like `@always` plus `@hidden`: the source is evaluated every time, but the tasks that depend on it only rerun when its result changes. A source runs in a local worker, once per invocation however many tasks need it, and its result can be swept with `each`: `needs(prove, prop=each(props))`, or `seed: int = each(seeds)` on a task's own parameter. The result has to be a list, a tuple or a range; a `str`, `bytes` or set is an error (sort a set first), and a value that appears twice is one point.

A source is evaluated before any task runs, unless it needs a task, which then runs first. A task can sweep one of its own parameters over a source only when the source needs no task. A fan-out over a source that needs a task shows as `× ?` in `--plan`.

A source has no output directory, cache entry, test or interactive run, and no executor of its own. `Out`, `@creates`, `@modifies`, `@cached`, `@test`, `@interactive`, `Interactive` and `@runs_on` on a source are errors. `Scratch`, `@uses`, `needs`, `@always` and `@hidden` are allowed.

Language plugins are ordinary Python libraries that provide sources and helpers. For example, a plugin might provide a source that follows a language's includes and imports to find every file a design depends on.

Sources and tasks belong to the Zestfile that creates them, under the name they're assigned to. That covers the functions it defines, and the ones made by calls such as `source(...)`, `include(...)` or a plugin's `rtl = sv_sources(top="soc")`. A source or task that is only imported from a module doesn't belong to the Zestfile, so it isn't listed and can't be run by name, but it can still be used in `needs(...)`.

Keep the top level of a Zestfile cheap. It runs on every `zest` invocation, including listing tasks and tab completion. Put anything expensive, such as globbing a large tree or running a command, inside a source, which is only evaluated when it is needed.

# Outputs
## Output directories
A task that produces files should take an `out: Out` parameter. Zest gives the task a directory next to the Zestfile, `zest-out/<task>/<hash>/`, for example `zest-out/synth/3f2a9c1e07bd/`. The 12-character hash is made from every parameter value the task receives, including the values it passes on to its dependencies. `Unkeyed` parameters aren't included, and a `Path` parameter counts by its path, not its content. So each parameterisation of a task always has the same directory, and many of them can exist side by side.

```python
@needs(tool_version)
def synth(top: str, width: int = 32, srcs=needs(design_files),
          recipe: Path = Path("flows/synth.cfg"), *, out: Out) -> Path:
    """Synthesise `top`. Takes about two hours."""
    sh(t"synth-tool --top {top} --width {width} --recipe {recipe} {srcs}", cwd=out)
    return out / "netlist.v"
```

`zest synth width=16 --where` prints a task's directory. `zest --what <path>` goes the other way: given a file or directory, it shows the task and parameter values that produced it, and the command that rebuilds it.

Everything written into `out` is the task's output, and it is cached and restored as a unit: file contents, permissions, symlinks and the task's log. Zest empties `out` before the task runs, so nothing from an earlier run is left in it, and a restore makes `out` match the cached outputs exactly.

A task can choose its own directory with a template. The template is relative to the Zestfile, and can use any parameter value the task receives:

```python
def sim(seed: int, config: str, *, out: Out = ".build/sim/seed_{seed}/{hash}/"):
    ...
```

- `{hash}` stands for the parameter values the template doesn't name; here, `config` and anything passed on to dependencies.
- If a template leaves some values out, parameterisations that differ only in those share the directory and replace each other's outputs. Zest restores whichever one is needed.
- Two runs in one invocation that would use the same directory are an error (see [Rules for outputs](#rules-for-outputs)).

The `output-dir` [setting](#settings) moves `zest-out`. Templates aren't affected by it. `**` in a static source doesn't go into either (see [Sources](#sources)).

Some tools leave scratch files in their working directory. Give those tasks a `Scratch` directory instead:

```python
def run(*, tmp: Scratch):
    sh("some-tool", cwd=tmp)
```

A `Scratch` directory isn't cached. Each run gets a fresh, empty one in the temp directory of the machine running the task. It is deleted when the task succeeds and kept when it fails, and the failure message gives its path. The `scratch-dir` [setting](#settings) moves it.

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

Each time the task runs, Zest records the content of the matching files before and after, as one set. The next time the task is requested:

- If the files match a recorded *before* state, and the task's other inputs are unchanged, Zest restores the matching *after* state instead of running the task.
- If the files match the *after* state of that same run, the change has already been applied, so the task is skipped.
- If some of the files match that run's *before* state and the rest its *after* state, for example because you reverted one file, Zest restores the *after* state of the reverted ones.
- Otherwise the task runs. In particular, it always runs on file content Zest hasn't seen before.

A skipped task needs no cache entry, so evicting its entry doesn't stop the skip. If the task also has an output directory or `@creates` paths, Zest checks that they are intact on disk, and stops with an error when they have changed.

Each change, therefore, is applied at most once per file state. That makes edits like "insert this block" safe to request again and again. A task that should apply again every time it's run, such as bumping a version number, should be `@always`. If you force a rerun of a `@modifies` task with `--rerun`, and Zest sees the files change again, it warns that running the task twice isn't the same as running it once.

## Rules for outputs
- Outputs should be declared up front, either as parameters or as decorators, so Zest knows what a task produces without running it.
- Each file should have exactly one task that writes it, and each parameterisation of a task should write different paths. A task that wants to change another task's output should write a new file of its own.
- Zest checks these rules before running anything. In one invocation, it is an error if:
  - two tasks, or two runs of one task, would write the same file or directory;
  - two `@modifies` tasks would change the same files;
  - a task reads files that another task writes, and neither depends on the other. A task given a directory reads everything below it, including other tasks' outputs (see [What makes a task rerun](#what-makes-a-task-rerun)), and a static source could list any file its patterns cover. Give the task only what it reads, such as a narrower directory or a list of files from a source; narrow the source's patterns or add `exclude=`; or add a `needs` if the task should read those files after they are written.
- Two invocations running at once, such as `zest lint` in one terminal and `zest synth` in another, aren't checked against each other, and a task in one can see files that the other is half-way through writing. So running two conflicting tasks in separate invocations isn't a way round the error.
- Restoring from the cache doesn't destroy your work. Zest only replaces or removes an existing file if it has a copy of the file's current content, because Zest wrote it or recorded it as a `@modifies` *before* state. Otherwise Zest stops with an error that names the file and tells you to delete it or pass `--force`.
- Return values must be picklable, because they may be cached, or passed between processes and machines.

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

A `Path` that names a directory stands for every file below it, at any depth: names that start with `.` too, files reached through links to directories, and the outputs other tasks write there. Only Zest's own `.zest/` directory and the task's own outputs are left out. Zest can't tell which of those files a tool reads, so a task given a directory reruns when anything below it changes, or when a file is added or removed, including version-control files such as `.git/` and the outputs of other tasks. Give a task the narrowest directory it reads, or a list of files from a source:

```python
def lint(files=needs(source("rtl/**/*.sv"))):
    sh(t"linter {files}")
```

A dependency counts by what it *produced*, not by what it was given. So if an edit, such as a changed comment, leaves a dependency's output unchanged, the tasks after it don't rerun.

That comparison doesn't work for files that contain the time they were made. A register generator that writes `// Generated 2026-12-01 14:03` at the top of each header looks changed every time it runs, so a long synthesis after it would rerun too. A fingerprint function tells Zest which part of each file to compare:

```python
def _strip_timestamps(path: Path) -> bytes:
    lines = path.read_bytes().splitlines(keepends=True)
    return b"".join(line for line in lines if not line.startswith(b"// Generated"))

@cached(fingerprint=_strip_timestamps)
@creates("src/generated/{block}_regs.svh")
def regs(block: str, spec: Path = Path("spec/regs.yaml")):
    ...
```

Zest calls the function once for each output file and compares what it returns, instead of the file. The files themselves are still stored and restored unchanged. Like `Unkeyed`, a fingerprint is a promise you make: Zest can't check that the parts you strip don't matter to anything downstream.

To make a task depend on a tool, depend on a source that returns the tool's version, like `tool_version` above. Don't rely on environment variables such as `PATH`, which differ from machine to machine.

## Which tasks are cached
- A task that produces files is cached. That means it takes `out`, or uses `@creates` or `@modifies`.
- A task that produces nothing runs every time. Mark it `@cached` if it is worth skipping when its inputs haven't changed, such as a lint or a long-running check. It is then skipped if it last succeeded with the same inputs.
- `@always` marks a task that isn't cached, even if it produces files. Examples are utility tasks and tasks that fetch something. For tasks that open a tool's UI, see [Interactive tasks](#interactive-tasks). An `@always` task only reruns itself: the tasks that depend on it rerun only if its result changes.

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

A failing check then takes seconds to re-evaluate, and the expensive task doesn't rerun just to reproduce the same failure.

## Tasks that don't always give the same result
Some tools give different results from one run to the next. The cache keeps one valid result and returns it every time, which makes results reproducible. If you want a different result, make whatever varies, such as a seed, a parameter.

## Where the cache lives
Each project has its own cache, in `.zest/` at the project root. The project root is the nearest directory that contains a `pyproject.toml`, looking from the Zestfile's own directory upwards. If there isn't one, it is the root of the git repository, and failing that, the Zestfile's own directory. Tasks from included Zestfiles use the cache of the project you ran `zest` in.

- Zest puts a `.gitignore` inside `.zest/`, so the cache isn't committed. It also marks the folder so that backup tools skip it, with a `CACHEDIR.TAG` file and, on macOS, a Time Machine exclusion.
- Deleting `.zest/` clears the cache, including the run history that `--why` and `--log` use. Your outputs in `zest-out/` are untouched. `git clean -fdx` deletes both.
- Cache entries belong to a task's full path. Outputs can contain absolute paths, so a project that is moved or copied starts with an empty cache, and two checkouts of a project don't share results.
- Several `zest` invocations can share the cache at once, including jobs on a compute farm. If another invocation finishes a task first, it is restored instead of run again. If another invocation is already running it, or writing to the same outputs, Zest waits for that run, showing its output if you named the task. Then it restores the result if it can, and otherwise runs the task itself, for example because that run failed or was stopped.
- Don't keep a project in a folder that syncs to the cloud, such as iCloud Drive or Dropbox. The cache and `zest-out/` would be uploaded too.

## Cache size
- `@cached(local=["waves/**"])` keeps the matching outputs in the output directory but doesn't copy them into the cache. A cache hit then needs the local copy to still be intact; if it isn't, the task reruns. Because the cache has no copy of these files, a restore that would remove one stops with an error unless you pass `--force`. Use this for very large outputs that are cheaper to regenerate than to store.
- A `local=` pattern is a path below the task's `Out` directory, with `/` between its parts. `*` matches any characters within one part and `?` one character, and neither matches `/`. A part that is `**` matches any number of directories, including none, so `waves/**` matches every file below `waves/` and `**/*.vcd` matches `.vcd` files at any depth. Patterns apply to the files in `Out` directories only, not to the files of `@creates` outputs. Zest warns when a pattern matches no output file, since the files are then stored in the cache.
- `zest --cache` shows, for each task, how much space its cache entries use and how much time they have saved. `zest --cache --clear` empties the cache.
- Each project's cache is kept under 5 GB, unless the `cache-size` [setting](#settings) says otherwise. When it's full, at the end of an invocation, Zest removes the entries least worth keeping. An entry's worth is the time it would take to recreate, divided by its size, and halved for every week since it was last used. So large, quick or long-unused entries go first. Zest keeps a small record of every run even after its entry is removed, so `--why` and `--log` still work.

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

- isn't cached or restored;
- has the terminal to itself. It starts once its dependencies are done. Other tasks keep running, but their output and the status line are held back until it finishes. Only one interactive run is active at a time;
- gets its own output directory, because `gui=true` is one of its parameter values, so it doesn't overwrite the batch result;
- stops caching downstream of it. In that invocation, every task that depends on the interactive run runs, and its results aren't stored, because Zest can't know what the person changed.

The interactive run's own dependencies are restored from the cache as usual, so the UI opens quickly with the same inputs a batch run would use.

An interactive run doesn't need a terminal. A tool's UI opens in its own window, so you can start one from an editor. A tool that reads typed input gets none.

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

A test is a task, so `zest sim_passes` runs it. `@test` implies `@cached`: a test that passed is skipped while its inputs haven't changed. In the example, `sim_passes` has its own `seed` parameter, so `sim_passes` with `seed=3` uses the `sim` run with `seed=3`. `sim_passes` and `regression` therefore share the same 100 `sim` runs.

## Running tests with pytest
Installing Zest also installs a pytest plugin that collects `Zestfile.py` files, so running `pytest` in a directory runs the tests of every Zestfile below it. Editors and CI systems that understand pytest therefore show Zest tests like any other tests, for example in an editor's test view or in JUnit XML reports.

- **Parameterised tests:** a test that sweeps one of its own parameters appears as one pytest test per point, like `pytest.mark.parametrize`. In the example, `sim_passes` appears as `Zestfile.py::sim_passes[seed=3]` and so on. A test that depends on a fan-out, like `regression`, is a single test.
- **Marks:** mark test tasks with Zest's `mark`, e.g. `@mark.nightly`, and select them with `pytest -m nightly`; Zest passes them on to pytest as ordinary marks. `-k` and test IDs work as usual. `@pytest.mark` works too, but then every `zest` command, including tab completion, has to import pytest, which is slow.
- **Skipping:** `@mark.skip(reason=...)` and `@mark.skipif(condition, reason=...)` leave a test out; pytest reports it as skipped and Zest doesn't run it. A `skipif` condition is a bool or a string, which is evaluated with `os`, `sys`, `platform` and `config` in scope. `xfail` isn't supported on Zest tests: a Zestfile with an `xfail` mark is a collection error.
- **Outcomes:** a test that raises is reported as *failed*. A test whose dependency failed is reported as an *error*, naming each dependency that failed, and each failure is reported in full once, with the first test it affects. Failure reports include the end of the log, the chain of tasks and a command that reruns just the failing task.
- **Cached passes** are reported as passed and marked as cached in pytest's verbose output. `pytest --zest-rerun` ignores the cache.
- **Scheduling:** Zest runs the selected tests with its own scheduling, parallelism and executors, and pytest reports each test as it finishes.
- **No duplicates:** a test is collected only from the Zestfile that defines it, so tests that another Zestfile includes aren't collected twice. A Zestfile is collected as Zest tests only, even when it is named on the command line.
- **Warnings** that Zest gives appear in pytest's warnings summary.
- **pytest-xdist:** Zest tests don't run under `pytest -n`, because Zest already runs them in parallel. Under `-n` they fail with a message that says so.

# Running in parallel and on compute farms
## Parallel jobs
Zest runs each task as soon as its dependencies are done and there is room for it. Each task uses one CPU unless it says otherwise. Local tasks can use all of the machine's CPUs between them; `-j 16` limits them to 16.

Tasks declare what they use with `@uses`. Apart from `cpus`, the names mean nothing to Zest; it just counts.

```python
@uses(cpus=8, mem_gb=32, licence_a=1)
def place_and_route(...):
    ...

@uses(cpus=lambda jobs: jobs)          # amounts can depend on parameters
def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
    ...
```

Other limits on your own machine go in the `local-resources` [setting](#settings), usually in your `zest.local.toml`:

```toml
[tool.zest]
local-resources = { mem_gb = 16, gpu = 0 }
```

A resource the machine doesn't list is unlimited on it, so `gpu = 0` keeps tasks that use a GPU off it.

A limited resource that every executor shares, such as a tool licence, is a pool:

```python
pools(licence_a=4)
```

A pool's limit applies to the tasks of the Zestfile that declares it, but the amount in use is counted across the whole invocation. Say `cores/cpu` declares `pools(licence_a=6)` and `cores/gpu` declares `pools(licence_a=4)`. A `cores/gpu` task only starts if that keeps the number of licences in use at 4 or fewer, and a `cores/cpu` task if it keeps it at 6 or fewer. An included Zestfile that uses a pool without declaring it takes the limit from the Zestfile that includes it.

A task that asks for more CPUs than an executor has runs on its own there, using all of them. If a task needs more of any other resource, including a pool, than any executor in use can give it, Zest reports an error before anything runs, naming the task and the resource. `--force` doesn't change that.

While tasks run, Zest shows a live status line of what is running. The tasks you named on the command line show their output as it happens. When more than one of them is running, each line starts with the task's name and parameters. The other tasks stay quiet unless they fail, in which case their output is printed when they finish. Every task's output is in its log (`--log`). An interactive run has the terminal to itself.

## Compute farms
An executor runs tasks somewhere else, such as on a compute farm. Each job calls back into Zest on the farm machine, which runs the task it was given, or more than one if the executor gives it room. This needs a filesystem shared between your machine and the farm, with the same Python environment at the same path.

Most job schedulers have a submit command that waits for the job to finish, so an executor is usually just a command template:

```python
executor("farm",
         submit="farm-submit --cpus {cpus} --mem {mem_gb}G --wait -- {command}",
         interactive="farm-submit --interactive --cpus {cpus} -- {command}",
         max_jobs=500)
```

`{command}` is the command that runs the task, and the other placeholders are the task's `@uses` amounts. A template executor submits one job per task, and `max_jobs` limits how many tasks it has at once. A task has to use every resource that a template of an executor it may go to has a placeholder for. This holds even when an earlier executor in `--on` could run the task without, so that the error shows before anything runs.

An executor can also say what it has, in the same terms as `@uses`, for example `executor("bighost", ..., cpus=64, mem_gb=256)`. Zest then only gives it tasks that fit in what it has left. A resource an executor doesn't list is unlimited on it.

For anything a template can't express, write an executor in Python:

```python
class Farm:
    def submit(self, command: list[str], resources: dict[str, int]) -> Job: ...
    def submit_interactive(self, command: list[str], resources: dict[str, int]) -> Job: ...  # optional
    def close(self) -> None: ...    # optional; called when the invocation ends

class Job:
    def wait(self) -> int: ...      # blocks until the job ends, and returns its exit code
    def cancel(self) -> None: ...

executor("farm", Farm(), max_jobs=500)
```

Zest calls `wait` from its own threads and makes every other call from one thread, so a simple executor doesn't have to deal with concurrency. The one exception is Ctrl-C: `cancel` may be called while `wait` is still waiting for the same job. A Python executor decides how to run what it is given: one farm job per task, or all of them on one large host that it reserves and then releases in `close`.

- Tasks run locally by default. `@runs_on("farm")` sets a task's default executor.
- The `executor` [setting](#settings), or `--on` on the command line, chooses the executors for an invocation, instead of each task's default: `--on=farm`, `--on=local,farm`, or `--on=all` for every executor, with `local` first. Zest puts each task on the first executor in the list that has room for it, so work spills from one to the next.
- `@runs_on("farm", required=True)` is for tasks that only work on certain executors. They run only on those, whatever `--on` says. If none of them is in use, Zest reports an error before anything runs.
- Sources always run locally, because Zest needs their results to plan. `@runs_on` on a source is an error.
- An executor name means the one declared by the nearest Zestfile that declares it: the task's own Zestfile first, then the Zestfile that includes it, and so on out to the project's Zestfile. A Zestfile can therefore declare its own `farm` without changing what `farm` means for the rest of the project. A task whose Zestfile sees no executor of that name is an error before anything runs.
- Interactive runs use the executor's `interactive` command or `submit_interactive`. If the executor doesn't have one, they run locally.
- Pools such as licences are shared by all executors.
- Ctrl-C cancels running jobs.

# Working directories
Relative paths in a Zestfile are relative to the directory of the Zestfile that defines the task, wherever `zest` was run from. That covers paths in `source(...)`, `@creates`, `@modifies`, `Path` defaults and output templates, and commands run with `sh`. A source that no Zestfile owns, such as one a library defines at its top level, runs in the project root. The paths Zest passes to a task, such as sources, outputs and dependency results, are absolute, so a task can safely run commands in another directory with `sh(..., cwd=out)`.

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
Functions whose names start with `_` are not tasks. Tasks marked `@hidden`, which includes all sources, can still be run but aren't shown in the task list. `zest --list --all` shows them too. A source bound to a name that starts with `_`, or to no name, can be used in `needs(...)` but can't be listed or run by name.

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

To give a value to just one task, or to just one included Zestfile, add a prefix: `synth.width=16`, `cmodel.top=model`. A prefix names the Zestfile's own tasks only, not those of the Zestfiles it includes: `outer.top=x` leaves `outer.inner.build` alone, and `outer.inner.top=x` sets it.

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

A parameter of a type that needs a `@parameter` but has none is an error only when a value for it is given, on the command line, in a preset or in `zest.local.toml`, so a Zestfile that never sets it loads and runs as usual.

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

The function takes one argument, which Zest reads from the command line using that argument's type hint and default. Whatever the function returns is the value that tasks receive. Every task in the same Zestfile that has a parameter called `board` gets this value. The docstring is shown by `zest` and by `--help`.

Some choices can't be listed in a `Literal` because they depend on the project's contents. For those, give `@parameter` a function that lists them:

```python
@parameter(choices=lambda: _list_top_modules())
def top(name: str = "soc") -> str:
    """Top-level module."""
    return name
```

These choices are used like those of a `Literal`: in tab completion, "did you mean" errors, and the listings from `zest` and `--help`. When there are many, listings show the first few and a count. The function runs whenever the choices are shown, so keep it cheap.

A `@parameter` applies to the tasks of the Zestfile that defines it. The raw value given on the command line is shared by name across the whole invocation, and each Zestfile's definition converts it for that Zestfile's own tasks. Zest warns when two Zestfiles in the same invocation define the same parameter with different types.

## Parameters that don't affect results
Mark parameters such as thread counts or verbosity as `Unkeyed`, so that changing them doesn't rerun a cached task:

```python
def synth(top: str, jobs: Unkeyed[int] = 8, *, out: Out):
    ...
```

Only do this when the outputs don't depend on the value - Zest doesn't have any way to check that this is correct for you.

A default in a task's signature that Zest can't encode, such as an instance of a class you wrote, counts by a digest of its pickle. A task with such a default is restored while the pickle is unchanged and reruns when it changes. The pickle holds the object's data, so it leaves out the code of the object's class or of a function it refers to, and the content of files it points to: use `@cached(version=...)` or a `Path` parameter for those. A pickle that differs from one run to the next, for example one that holds a set of strings, reruns the task needlessly, and gives each run a new output directory. A dependency that receives such a value from the task that needs it gets an unpickled copy, so a check like `opts is _UNSET` doesn't hold there, and a class that can't be unpickled fails there. In a cached task, a default that can't be pickled is an error before anything runs, unless the parameter is `Unkeyed`. A value of this kind from `bind`, `needs(...)` or a preset, or as the default of a `@parameter` function's argument, is always an error: use a simpler type, or a `@parameter` that builds the object from one.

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

Personal defaults go in a `zest.local.toml` next to the Zestfile. Don't commit this file. It can also hold your own Zest [settings](#settings).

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

# Settings
Zest's own settings, such as the cache size limit, can be given in several places. Each place wins over the ones after it:

1. a command-line flag, for the settings that have one;
2. an environment variable, named `ZEST_` followed by the setting's name in capitals, with `_` in place of `-`, e.g. `ZEST_CACHE_SIZE=20GB`;
3. `zest.local.toml`, for your own settings;
4. the Zestfile, with `settings(...)`;
5. `[tool.zest]` in `pyproject.toml`.

```toml
# pyproject.toml
[tool.zest]
cache-size = "20GB"
```

`zest.local.toml` takes the same `[tool.zest]` table. That keeps settings apart from the parameter defaults at the top level of the file:

```toml
# zest.local.toml
top = "alu"            # a parameter default

[tool.zest]
cache-size = "50GB"    # a setting
```

In a Zestfile, the same setting is written `settings(cache_size="20GB")`. Sizes are written like `500MB` or `20GB`, and a plain number means bytes.

A setting whose value is a table is written in an environment variable as a TOML inline table, like the one in `zest.local.toml`: `ZEST_LOCAL_RESOURCES="{ mem_gb = 16, gpu = 2 }"`.

Settings apply to the whole project, so they are read only from the [project root](#where-the-cache-lives): from its `pyproject.toml`, and from the `zest.local.toml` and Zestfile there, if it has them. Executors and pools themselves are declared in Zestfiles, not as settings (see [Running in parallel and on compute farms](#running-in-parallel-and-on-compute-farms)).

| Setting | Flag | Default | What it does |
|---|---|---|---|
| `cache-size` | | `5GB` | The size the cache is kept under. See [Cache size](#cache-size). |
| `cpus` | `-j` | the number of CPUs on the machine | How many CPUs local tasks may use in total. See [Parallel jobs](#parallel-jobs). |
| `executor` | `--on` | each task's own | The executors to use, in order of preference: one name, a list such as `["local", "farm"]` (`--on=local,farm`), or `all`. See [Compute farms](#compute-farms). |
| `local-resources` | | none | Other limits on the local machine, such as `{ mem_gb = 16 }`. See [Parallel jobs](#parallel-jobs). |
| `output-dir` | | `zest-out` | Where default output directories go. A relative path is resolved next to each Zestfile. An absolute path gets each Zestfile's path within the project added beneath it. See [Output directories](#output-directories). |
| `scratch-dir` | | the temp directory | Where `Scratch` directories go. A relative path starts from the project root. |

# Command line
```console
$ zest      # list tasks and shared parameters
$ zest <task>... [key=value]... [flags] [-- args]
```

| Flag | What it does |
|---|---|
| `--help`, `-h` | With task names, shows everything about those tasks: each parameter (including those of dependencies) with its type, choices, default and where its value comes from, plus the dependency chain and where outputs go. |
| `--list [--all]` | Lists tasks. `--all` includes hidden tasks. |
| `--plan` | Shows what would happen, without running any task: for each task, whether it would be restored, run or evaluated, and why. Sources are evaluated, so that the number of points of a fan-out over a source is known. |
| `--why` | Explains why a task would rerun, naming the file, parameter, dependency or code that changed. |
| `--log` | Shows the log of a task's most recent run, cached or not. |
| `--where` | Prints a task's output directory. |
| `--what <path>` | Shows the task and parameter values that produced a file or directory, and the command that rebuilds it. |
| `--rerun[=task,...]` | Ignores the cache for all tasks, or just for the listed ones. Results are still stored. |
| `--keep-going`, `-k` | Keeps running independent tasks after one fails. |
| `-j <n>` | Lets local tasks use `n` CPUs in total. This is the `cpus` [setting](#settings). |
| `--on <executors>` | Runs tasks with the given executors, e.g. `--on=farm`, `--on=local,farm` or `--on=all`. This is the `executor` [setting](#settings). |
| `--preset <name>` | Applies a preset. |
| `--force` | Goes ahead where Zest would otherwise stop: restoring from the cache may replace or remove files that Zest has no copy of. |
| `--cache [--clear]` | Shows cache usage. `--clear` empties the cache. |
| `-C <dir>` | Runs as if `zest` were started in `<dir>`. |
| `--completions <shell>` | Prints a tab-completion script for bash, zsh or fish. |

To load the completion script, put the line for your shell in its startup file:

- bash: `eval "$(zest --completions bash)"` in `~/.bashrc`.
- zsh: `eval "$(zest --completions zsh)"` in `~/.zshrc`, after `compinit`.
- fish: `zest --completions fish | source` in `~/.config/fish/config.fish`.

Tab completion covers task names, parameter names and choice values, and completes `Path` values as files.

Zest exits with 0 when everything succeeded, 1 when a task fails, 2 for an error found before any task runs (a mistake in a Zestfile or on the command line, a conflict between outputs, or a task that no executor can run), and 130 after Ctrl-C. An error that a task meets while it is being run, such as a restore that would replace a file Zest has no copy of, exits with 1.

Zest doesn't ask questions while it runs. When something needs your decision, it stops with an error that says what to do. Warnings go to stderr, start with `warning:`, and don't change the exit status.

```console
$ zest
Tasks                                          ● = cached
  synth          ●  Synthesise `top`. Takes about two hours.
  check_timing      Fail if the synthesised design misses its timing target
  fmt            ●  Format all RTL in place
  cmodel.build   ●  Build the reference model

Parameters
  top   = soc|alu|fpu|… (42)    Top-level module    default soc
  board = small|large           Target board        default small

$ zest check_timing --help
check_timing — Fail if the synthesised design misses its timing target
  top   = soc|alu|fpu|… (42)    Top-level module    default soc    (via synth, design_files)
  width = <int>                                     default 32     (via synth)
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

# Features after the initial implementation
These features aren't part of the initial implementation. The design should leave room for them, but they can wait.

# Catching missed inputs and outputs
Caching is only correct if a task's declared inputs and outputs are complete. If a task reads a file it didn't declare, it can be restored from the cache when it should have rerun. If it writes a file it didn't declare, that file goes missing whenever the task is restored. Language plugins and the "a `Path` means its content" rule remove most of the need to declare things by hand. The features below catch the mistakes that remain.

They come in three tiers, from cheapest to most thorough.

## Checks that don't need tracing
These work on any OS and are cheap enough to run all the time. They are the obvious ones to pull forward if this work starts early.

- **When a Zestfile loads**, Zest can check each task's syntax tree for:
  - string literals in a task body that name existing project files the task doesn't take as inputs, such as a script path written into a command;
  - literal paths into another task's `zest-out/` directory;
  - output templates from two tasks that could produce the same path.
- **File access by the task's own Python code.** Python's audit hooks see every `open()`, directory listing and glob made in Zest's process. They don't see the programs a task runs.
- **After each task:**
  - a declared `@creates` file that wasn't written is an error;
  - a declared `@modifies` file that wasn't touched gets a note.
- **Undeclared writes.** Zest records file sizes and timestamps across the project before and after each task, excluding output directories. New or changed files outside the task's declared outputs are reported.
  - The cost grows with the size of the project tree.
  - When tasks run in parallel, Zest can only say which set of running tasks one of them wrote the file. With one job at a time it is exact.
- **Language plugins** can compare the files they discover, for example by following includes, with what a task declares.

## `--check`: tracing the programs a task runs
Zest traces every file a task's processes open and write, then compares those against the task's declarations. Reports include the fix, for example:

- "synth read `rtl/defs.svh`, which isn't an input; add it to `design_files`";
- "check_timing reads a file synth wrote, but doesn't depend on synth".

Absolute paths make no difference, because tracing sees the real file. Reads outside the project count as environment and are ignored. Tracing also shows which programs ran. Zest can suggest project scripts that were executed as inputs, and tools from outside the project as version sources.

Mistakes usually appear when a task's code changes, so Zest can trace the first run after a change automatically. Most runs then cost nothing extra. It can also be run on demand or in CI.

### Linux
- Use the process-tracing interface that `strace` is built on (`ptrace`), limited by a filter (`seccomp`) to file-related system calls.
  - It attaches automatically to every new child process, and the filter is inherited by every descendant. So it covers shells, scripts, wrappers and anything they start, including statically linked programs.
  - Overhead is modest because of the filter.
- Intercepting the C library with `LD_PRELOAD` is cheaper. But it misses statically linked programs, programs that make system calls directly, and children started with a cleaned environment.

### macOS (requires sudo)
- Use `eslogger`, which has been built into macOS since version 13.
  - It streams Endpoint Security events (file opens, process starts and forks, and closes after writing) as JSON for every process. That includes system programs such as `/bin/sh`, which block library interception.
  - Zest filters the events down to the task's process tree.
  - It needs root, plus Full Disk Access for the terminal app.
- Alternatives that don't work well:
  - DTrace is blocked by System Integrity Protection, even with sudo.
  - A custom Endpoint Security client needs an entitlement that Apple has to grant.
  - `fs_usage` works with sudo, but its output is meant for people to read and is fragile to parse.

### Windows
- **Without admin:** API interception in the style of Microsoft's Detours library. Zest injects a DLL that intercepts file-open and process-creation calls, and re-injects itself into each child process. This is the most work to build, and antivirus software sometimes objects.
- **With admin:** the kernel file events from Event Tracing for Windows (ETW), a system-wide event stream with process IDs. This is the simplest option if limited support is acceptable.

### Gaps on every platform
- **Work done by processes that aren't descendants of the task**, such as:
  - requests to a server or background service that was already running;
  - containers started through a daemon;
  - jobs that a tool sends to another machine itself.
- **Programs that refuse to run under a tracer.** Some licence-protected programs check for a debugger, and on Linux a process can only have one tracer. This is why tracing is a mode and not always on, and why tasks need an opt-out: `@trace(False)`.
- **setuid programs** can't be traced on Linux without root.
- **Processes that outlive the task.** The task ends when its own process exits, and anything accessed after that is ignored.
- **Files opened through `io_uring`** on Linux bypass system-call tracing. This is rare.

## `--strict`: turning mistakes into errors
- **Linux:** run each task in a private mount namespace, which unprivileged user namespaces allow. The project is mounted read-only at its usual path, and only the task's output directories and declared `@creates`/`@modifies` paths are writable.
  - Undeclared writes fail immediately.
  - Because the project is remounted at its own path, absolute paths can't get around it.
  - Hiding undeclared inputs the same way is possible but heavier, so reads are better checked by tracing.
  - Some systems disable unprivileged user namespaces. There, fall back to `--check`.
- **macOS:** `sandbox-exec` can deny writes, and reads, outside allowed paths for a whole process tree, without sudo. It is deprecated but still works.
- **Windows:** there's no practical equivalent, so Windows only gets the warnings.

Under `--strict`, programs that write scratch files into their working directory will fail unless the task gives them a `Scratch` directory.

# Sharing results between people
Zest won't share task outputs between people in general. Outputs often contain absolute paths and other details of the machine that made them, so a result restored on someone else's machine wouldn't match what their own run would produce.

Instead, results can be shared explicitly as artifacts. You publish a named, versioned bundle: an output directory plus a record of its parameters, inputs and source revision. Others consume it as an ordinary input:

```python
def compare(golden=needs(artifact("golden_netlist", version="1.4")), ours=needs(synth)):
    ...
```

The consumer treats the artifact as an input, not as "what my own task would have produced", so it doesn't matter whether the paths inside it match the consumer's own checkout.

# Incremental runs
Some tools can start from a previous result instead of from scratch. A task could be given its own previous output as a starting point, kept out of its cache key.

- The result would be equivalent to a fresh run, but not identical to one, so this conflicts with the goal that a restored result is identical to a real run. A design for it has to deal with that first.
- Zest empties `out` before each run. A task that starts from its previous output would need `out` kept instead, or the previous output passed in from somewhere else.

# A ready-made executor that reserves a host
An executor that reserves one large host on a farm and runs every task it is given on that host, at the host's full width. Today this can be written as a Python executor that releases the host in `close()`. A ready-made version would let a template express it, for example `host="farm-submit --cpus 64 --wait -- {command}"`, where `{command}` starts a Zest worker that asks the invoking `zest` for tasks until there are none left. It can wait until a real farm setup shows what it needs.

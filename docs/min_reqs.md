# Requirements
- arbitrary python for tasks
- minimal boilerplate to do common things
- caching of tasks based on file content hashing or dependencies
- linking of tasks into chains
- caching of generated files as task outputs, restorable when re-running out of order - particularly to do with long, expensive steps like synthesising a design - this should never have to be re-run if the sources are in a state that we have seen before.
- re-application of file modifying actions from cache only if run with exact file states before - don't overwrite onto a user modified version of
a file from cache, instead run the task again. Don't re-apply if it's in a post-modification state that we did before, preventing double-modification essentially.
- simple, minimal command line entry into the tasks
- allow for highly configurable task execution (for hardware, specifically systemverilog, builds, where there may be many thousands of possible parameterisations of modules)
- plugins for languages (for cache specificity on those languages, and auto-discovery of dependencies based on language features)
- support for a variety of task types - builds, execution, simulation, synthesis, verification, formal running. These should be supported with good mechanisms required to be able to write them as tasks, not be directly supported by the tool.
- comprehensive enough to be a single entry point to all flow in almost any project
- cached execution is transparent to anything downstream
- easy to discover, from the command line, which tasks and parameters are available
- settings configurable from the command line, environment variables, a personal `zest.local.toml`, the Zestfile and `pyproject.toml`
- a cache per project, safe to share between invocations running at the same time, including jobs on a compute farm
- tasks can run on a compute farm that shares a filesystem with the user's machine
- all defined executors, including the local machine, can be used at once
- the most time-consuming parts of Zest itself, such as building the dependency graph, planning and hashing, can later be moved into something faster, such as Rust, without major changes to the code around them. It needn't be a drop-in swap, but the architecture should keep the possibility open in case performance becomes a problem.

# Platforms
- Python 3.14 or later
- Linux first, then macOS, then Windows

# Scale
- at least 200 source files and 50 tasks, across a few Zestfiles
- sweeps of thousands of points in one invocation, e.g. 5,000 simulation seeds
- parameter-swept synthesis of about 20 runs feeding one summary task
- headroom to about 10,000 source files and 10,000 task runs in one invocation
- single task outputs up to about 500 MB
- caches of tens of GB with no slowdown; 5 GB per project by default

# Responsiveness
On a local disk, with files already in the OS cache:

- tab completion under 100 ms, never over 250 ms
- `zest` and `--help` under 0.5 s
- `--plan` under 2 s for 10,000 task runs, not counting time spent in sources that run external programs

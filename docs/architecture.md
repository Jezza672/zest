# Architecture
Nothing is designed yet. This file holds what the implementation has to take into account. What Zest does is in [Zestfiles.md](Zestfiles.md), the reasons in [decisions.md](decisions.md), and the requirements, including the responsiveness targets, in [min_reqs.md](min_reqs.md).

# Performance budget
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

# Cache
- **Writes are atomic without file locking.** The cache often lives on a network filesystem shared with a compute farm, where many machines may write at once and locking is unreliable; SQLite, for one, warns against it. Writing each entry under a temporary name and renaming it into place works.
- **Entries are identified by the task's full path and its cache key.** An entry also records the parameter values behind its output directory's hash, for `zest --what` and to catch hash clashes.
- **A task is looked up when it is about to run,** as well as when planning, because its cache key depends on what its dependencies produced.
- **Input content is hashed when a task is about to run,** not when sources are evaluated. A source can list files that another task in the same invocation modifies first.

# Zestfiles
- Zestfiles are loaded as modules with stable names, so values of classes a Zestfile defines, such as a dataclass returned by a task, can be pickled and unpickled in another process or on another machine.

# Compute farms
- The implementation can assume that a user who can install Zest can manage the environment on the farm.
- Jobs are given absolute, resolved paths: the `zest` and Python executables, the project, and anything else the job needs to find.
- Farm jobs store their results straight into the project's cache, over the shared filesystem.

# Left to the architect
- **Tab completion:** how the completion script asks Zest for candidates, including the entry point it uses. A separate, lighter entry point may help to meet the completion target.
- **Farm job commands:** the command a job runs. It calls back into a Zest entry point, and may run more than one task.

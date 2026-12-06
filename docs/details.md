# Details
These are details of Zest's behaviour that [the guide](Zestfiles.md) doesn't state. The integration tests in `tests/integration/` check each one, and mark it `# ASSUMPTION:` in the test named in brackets. The reasons for Zest's behaviour are in [decisions.md](decisions.md), and how it is built in [architecture.md](architecture.md).

## Tasks
- Running an imported function or a `_helper` by name is an error (`test_imported_function_cannot_be_run_as_a_task`, `test_underscore_function_cannot_be_run_as_a_task`).
- An ordinary exception prints a traceback and its message, unlike `TaskFailed` (`test_exception_shows_a_traceback`).

## `sh`
- `shell=` runs `<shell> -c <command>` (`test_shell_chooses_the_shell`).
- Output from `quiet=True` is still in the log (`test_quiet_output_is_still_in_the_log`).
- Numbers and paths in a t-string are passed as text, and an empty iterable expands to no arguments (`test_non_string_values`, `test_empty_list_expands_to_nothing`).
- An f-string with no values in it doesn't warn, and double quotes around a value warn just as single quotes do (`test_f_string_without_values_does_not_warn`, `test_double_quotes_around_a_value_in_a_t_string_warn`).

## Dependencies, fan-out and `choose`
- A dependency that returns nothing gives its dependants `None` (`test_dependency_with_no_return_value_gives_none`).
- The decorator form accepts fixed parameters, e.g. `@needs(gen, width=5)` (`test_decorator_form_passes_unfixed_parameters_through`).
- When one point of a fan-out fails, the points that succeeded stay cached and only the failed one reruns (`test_failed_point_is_not_cached_but_the_others_are`).
- A cached task that hasn't run yet counts as "a task that has to run first", so `--plan` shows `× ?` (`test_count_is_unknown_when_the_task_is_not_cached_yet`).
- `--help` lists `n` from `each(lambda n: ...)` as a parameter of the task, and `n` is required (`test_parameter_of_the_function_becomes_a_parameter_of_the_task`, `test_missing_function_parameter_is_an_error`).
- For `choose`, "`--help` shows both branches" means it names the tasks each choice leads to, e.g. `fpga_flow` and `asic_flow` (`test_help_shows_the_parameter_and_both_branches`).

## Sources
- A source shared by two tasks is evaluated once per invocation (`test_shared_source_evaluated_once_per_invocation`).
- A static source's errors read: "`name` doesn't exist" with "Did you mean `other`?" for a missing name, "is a directory", "matches no file" with the `allow_empty=True` hint for an empty glob, and "Path arguments are literal; pass a str to use wildcards" for a `Path` that contains a wildcard. They fail the source with exit 1 and no traceback (`TestFailuresAtEvaluation`).
- A pattern with `**` inside a name, such as `rtl/**.sv`, is an error when the Zestfile is loaded, with exit 2 (`test_a_wildcard_pattern_shape_error_stops_at_loading`).
- Naming a source whose result isn't a list or tuple prints the text of the result, so a dict appears as its `repr` (`test_anything_else_is_printed_as_text`).
- With `--keep-going`, `--plan` shows a failed source as `failed` and what waits for it as `not run` with the reason `source <name> failed` (`TestPlanWhenASourceFails`).
- A task that sweeps one of its own parameters over a source that needs a task is an error with exit 2, which says to use `each(...)` on a `needs` link instead (`test_a_source_that_needs_a_task_is_refused_with_a_way_out`).

## Outputs
- `--where` only prints an absolute path containing the task name, even before the first run, and runs no task (`test_does_not_run_the_task`, `TestHelpFlag::test_where_outputs_go`).
- "Declared up front" means `--help` shows where outputs go without running anything (`TestOutputsDeclaredUpFront`).
- A cached return value can be a dataclass defined in the Zestfile (`test_restored_task_gives_dependants_its_return_value`).
- A return value that can't be pickled fails the task with an error that names the task and mentions pickling, whether or not the task is cached (`test_unpicklable_return_value_is_reported`, `test_uncached_task_return_value_must_be_picklable_too`).
- `--what` gives the rebuild command as `zest <task> key=value ...` (`test_what_shows_the_task_and_values_that_produced_a_file`).
- "The temp directory" for `Scratch` honours the `TMPDIR` environment variable (`test_is_in_the_temp_directory_of_the_machine`).
- The error for two runs that would use the same directory names that directory (`test_two_tasks_with_the_same_template_directory_is_an_error`).
- A `Path` parameter whose default is a file another task `@creates` counts as reading what that task writes (`TestOneWriterPerFile`).

## `@modifies`
- "That same run" means a recorded run with the same other inputs (`test_after_state_of_a_different_execution_does_not_skip`).
- Files outside the pattern aren't part of the state (`test_files_outside_the_pattern_are_not_part_of_the_state`).
- The forced-rerun warning names the task (`test_warns_when_the_file_changes_again`).

## Caching
- Environment variables a task reads aren't inputs, so changing one doesn't rerun the task (`test_environment_variables_are_not_tracked`).
- Adding or editing a docstring doesn't rerun a task (`TestCodeChanges`).
- `Path` content is compared by content, so rewriting identical content doesn't rerun anything (`test_path_parameter_unchanged_content_does_not_rerun`).
- The restored line's "ran … ago" and "saved …" are on the same line as the task name, and "saved" is always followed by a duration, even `0s` (`TestCacheHits`).
- `--why` describes a code change using the word "code" (`test_why_names_changed_code`, `TestWhyFlag::test_names_the_code`).
- A local-only copy (`@cached(local=...)`) that was deleted or edited isn't intact, so the task reruns (`test_reruns_when_the_local_copy_was_changed`).
- The task list marks cached tasks with a symbol, explained by a `<symbol> = cached` legend, as in the guide's console example (`TestTaskListMarksCachedTasks`).
- `zest --cache` shows one line per task, with a size such as `49KB` and a duration (`TestCacheFlag`).
- After eviction, `--why` still succeeds and names the task (`test_why_still_works_after_eviction`).
- When looking for the project root, a git repository's root is the directory containing `.git` (`TestProjectRoot`).

## Interactive tasks
- Commands that an interactive task runs inherit the terminal and can read typed input (`TestTerminalToItself`).
- "Results aren't stored" is tested as: after an interactive invocation, a batch invocation reruns and produces batch content (`test_results_are_not_stored_for_a_later_invocation`).

## Tests and the pytest plugin
- The plugin registers itself through a pytest entry point, so `pytest` needs no `-p` option (all of `test_pytest_plugin.py`).
- Tasks that aren't `@test` aren't collected (`test_only_tests_are_collected`).
- Test IDs and paths are relative to pytest's root directory, and a test from an included Zestfile has the ID `lib/Zestfile.py::lib_test` (`test_tests_of_every_zestfile_below_the_directory_run`, `test_included_test_is_collected_once`).
- When two tests depend on one failing task, its failure message appears exactly once (`test_dependency_failure_is_reported_once`).
- Failure reports show the chain as `test → task` (or `->`) and the rerun command as `zest <task>` (`test_error_report_has_chain_and_rerun_command_for_the_dependency`).
- A cached pass shows "cached" on its verbose line (`test_cached_pass_is_passed_and_marked_cached`).
- The machine running the tests has at least 2 CPUs, so the default `cpus` setting lets two tasks run at once (`test_independent_tests_run_in_parallel`, `TestCpuBudget::test_by_default_tasks_may_use_all_the_machines_cpus`, `TestEachSetting::test_cpus_default_is_the_machines_cpus`).

## Parallel jobs
- The live status line is drawn only on a terminal, and it names each running task (`test_shows_what_is_running`).

## Compute farms
- `{cpus}` is 1 for a task without `@uses` (`test_cpus_default_to_one`).
- A task run on the farm still gives its return value and outputs to local dependants (`test_result_comes_back_to_a_local_dependant`).
- `--on` accepts both `--on=farm` and `--on farm`.
- The `interactive=` template is used for both `@interactive` tasks and `Interactive` parameters set to true (`TestInteractiveOnAFarm`).
- After Ctrl-C, the job is cancelled and `zest` exits non-zero (`test_ctrl_c_cancels_the_job`).

## Working directories
- A `Path` given on the command line reaches the task as an absolute path (`test_the_task_sees_an_absolute_path`).

## Using tasks from other Zestfiles
- `cbuild = include("cmodel").build` makes the task available only as `cbuild`, so `zest build` fails (`test_single_task_form_doesnt_also_bring_in_the_original_name`).
- Nested includes are named `outer.inner.build` (`test_include_is_relative_to_the_including_zestfile`).
- `zest cores/cpu:build` works without a Zestfile in the current directory, and its path is relative to the directory `zest` was run from (`test_by_path_without_a_zestfile_in_the_current_directory`, `test_by_path_from_another_directory`).
- "The nearest Zestfile" means only that Zestfile's tasks are available. Zestfiles farther up aren't merged in (`test_nearest_one_is_used_not_a_farther_one`).

## Parameters
- Setting a `needs`, `Out`, `Scratch` or `*args` parameter with `key=value` is an error (`TestParametersThatCantBeSetOnTheCommandLine`).
- When `width=8` and `synth.width=16` are both given, the prefixed value wins for that task (`test_task_prefix_beats_the_unprefixed_value`).
- A prefix that names nothing in the invocation is an error (`test_prefix_that_names_nothing_in_the_invocation`).
- A parameter fixed by `bind` can't be overridden from the command line (`test_the_fixed_parameter_isnt_taken_from_the_command_line`).

## Types
- `key=value` splits at the first `=`, so `value=a=b` gives `"a=b"` (`TestStr::test_any_text`).
- `3` is a valid `float` (`TestNumbers::test_float`), and an `int` parameter rejects `2.5` (`test_rejects_non_numbers`).
- An `Enum` accepts member names only, not member values (`TestEnum::test_rejects_a_member_value`).
- `none` means `None` even for `str | None` (`TestOptional::test_none_for_an_optional_str`).
- A type that needs a `@parameter` but has none is an error when a value for it is given, not when the Zestfile loads (`TestOtherTypes::test_without_a_parameter_definition_it_is_an_error`).

## `@parameter`
- An exception raised in the function fails the invocation with its message, and no task runs (`test_an_exception_from_the_function_is_reported`).
- A value outside `choices=` is rejected with a "did you mean" (`test_did_you_mean`).
- The warning about conflicting definitions covers a different argument type or a different returned type (`TestConflictingDefinitions::test_different_types_warn`).

## Presets
- Preset values reach dependencies, like command-line values (`test_preset_values_reach_dependencies`).
- Parameter defaults in `zest.local.toml` are read only from the Zestfile's own directory, not from a parent directory or the directory `zest` was run from (`test_a_file_that_isnt_next_to_the_zestfile_is_ignored`).
- `--help` labels a value's origin as the command line, a preset, `zest.local.toml` or the default (`TestHelpShowsWhereEachValueCameFrom`, `TestHelpFlag::test_where_the_value_comes_from`).

## Settings
- A setting whose value is a table, such as `local-resources`, is written in its environment variable as a TOML inline table: `ZEST_LOCAL_RESOURCES="{ mem_gb = 16 }"` (`TestEnvironmentNames::test_local_resources_from_the_environment`).

## Command line
- `--what` on a file that no task produced is an error (`TestWhatFlag::test_a_file_zest_didnt_produce_is_an_error`).
- With several tasks, the arguments after `--` go to the tasks that take `*args` (`test_synopsis`).
- `zest` exits with 0 on success and non-zero on any failure or usage error (every test).
- The completion script calls `zest __complete WORD...`, and Zest prints one candidate per line, optionally followed by a tab and a description. ([architecture.md](architecture.md#completion); `test_cli.py`, `test_parameter_types.py`, `test_shared_parameters.py`, `test_sources.py::_tab_complete`).

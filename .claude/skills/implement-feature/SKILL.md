---
name: implement-feature
description: Implement a defined piece of Zest work (a milestone issue on GitHub such as "Parameters and types", or a similar well-specified feature) by chaining sub-agents - implement, then review the implementation and the tests in parallel, fix what the reviews find, and report the result in chat. Use when asked to build, implement or complete a milestone or feature.
argument-hint: <milestone name, issue number or feature; empty for the next milestone>
---

Run the implement, review, fix and report chain for the job in `$ARGUMENTS`. You coordinate. The sub-agents do the building and the reviewing, and you check their results.

The agents are defined in `.claude/agents/`: `zest-implementer`, `zest-implementation-reviewer` and `zest-test-reviewer`. Each has its own model and effort set in its definition, so don't pass a `model` or `effort` when you start them.

## 1. Pin down the job

- Find the job. The work is in GitHub issues, milestones and the project; design documents are the wiki in `.wiki/` (run `scripts/fetch-wiki.sh` if it is missing), and the user guide is `docs/Zestfiles.md`.
  - `$ARGUMENTS` is a milestone name, an issue number or a feature. Read the milestone's issue: `gh issue list --label milestone-spec --state all`, then `gh issue view <number>`.
  - If `$ARGUMENTS` is empty, the job is the first open `milestone-spec` issue that nothing open blocks. What blocks an issue: `gh api repos/{owner}/{repo}/issues/<number>/dependencies/blocked_by`. Say which one you chose.
  - If `$ARGUMENTS` is a feature that has no issue, find the docs that specify it.
  - Read the interfaces in `.wiki/Implementation.md`.
- Check the open design questions for the milestone: `gh issue list --label open-question --milestone "<milestone name>" --state open`. If one is undecided and affects the job, stop and ask the user before starting agents.
- If the job isn't specified well enough to implement (the docs don't say what it delivers, or contradict each other in a way that changes the code), stop and ask the user. Don't start agents on a vague job.
- Write the job as a short brief: what it delivers, the doc sections that specify it, and the paths it will probably touch. The agents can't see this conversation, so every prompt you write has to carry what that agent needs.
- Record the starting state: `git status --short` and the list of files that differ from `HEAD`. You use it at the end to tell which changes belong to this job.
- Take the baseline before any agent starts, while the tree is clean: `uv run ruff check`, `uv run ruff format --check`, `uv run ty check` and `uv run pytest -q` over the whole project. Keep the counts and the failing test names, and put them in the implementer's prompt.

## 2. Implement

Start one `zest-implementer` agent with the brief and the baseline. It works top down (assessment, interfaces, interface tests, then function by function), checks its work with `ruff`, `ty` and the tests, and may split the job into chunks for further `zest-implementer` agents itself.

Wait for its report. Don't poll. If it reports a blocking question or a spec problem, decide whether you can settle it from the docs. If you can't, ask the user before going on.

When the report arrives:

- Note the files it created and changed, and its check results against its baseline.
- Run the checks yourself on those files rather than relying on the report: `uv run ruff check`, `uv run ruff format --check` and `uv run ty check` on the files, then `uv run pytest -q`. If something is red that the report said was green, send it back (step 4) before reviewing.

## 3. Review in parallel

Start both reviewers in one message so they run at the same time.

- `zest-implementation-reviewer`: give it the brief, the doc sections that specify the job, and the list of files created and changed. Ask it to review the implementation against what was requested, and to leave tests and design to the others.
- `zest-test-reviewer`: give it the same brief and the list of test files created and changed, plus the integration tests that the milestone issue's "Green" section lists. Ask it to review whether the tests cover the specification and would reject incorrect work.

Don't start the design reviewer. The specification is the input to this chain, and a design review belongs before it. If a reviewer reports a design problem, put it in the final report.

## 4. Triage and fix

Read both reports. Reviewers can be wrong, so check each "must fix" and "should fix" finding against the docs and the code before acting on it. Sort the findings into:

- Valid and in scope: send them to the implementer.
- Wrong, already handled, or a matter of taste: drop them, and list them in the report with a one-line reason.
- Problems in the specification or the design, or in code outside the job: don't send them to the implementer. List them in the report.

**Fix round (by the implementer).** If there are valid findings, start a new `zest-implementer` agent for the round, so it doesn't carry the step 2 conversation. Its prompt has to be complete: the brief, the files created and changed, the check commands and the baseline, and each finding with its file, line and suggested fix. Tell it to change nothing else. It runs its checks again and reports. Run one such round. Then re-check:

- Run the step 2 checks again on the changed files.
- Start the reviewer that raised the findings again, scoped to the findings and the changed code, not a full review from scratch. Test findings go to `zest-test-reviewer`, implementation findings to `zest-implementation-reviewer`. Start both in one message when both raised findings.

**Final fixes (by this session).** If the re-review reports valid must-fix or should-fix findings, make those fixes yourself in this session, without the implementer, and run the step 2 checks on the changed files. Then send each reviewer that raised findings a message (`SendMessage`, so it keeps its context) asking it only to check that those findings are fixed and that the fixes broke nothing. It doesn't repeat a full review.

After that, stop. Don't loop further: list any must-fix findings that remain as open in the report.

## 5. Report in chat

Write the report as the final message, in plain wording. Don't create a file or an artifact for it. Include:

1. What was built: the job in a sentence or two, and the behaviour it adds.
2. Files created and files changed, each with a few words on what it holds. Say whether anything is committed. Name the issue the job completes; don't close it, comment on it or change the project, because the user does that.
3. Check results, from your own run: ruff, ruff format, ty, unit tests, the tests the milestone issue lists, and the full suite, with counts and any failures. Say which failures existed before the work started.
4. Review results: what each reviewer found, what was fixed, what you dropped and why, and what is still open.
5. Decisions the implementer made where the specification was open.
6. Problems found in the specification or design, and anything outside the job that needs work, worded so the user can raise each as an issue.
7. A verdict in one line: the job is complete, complete with open items, or not complete.

If a check is red or a must-fix finding is open, say so in the verdict. Don't describe work as done when it isn't.

Keep the report short enough to read at a glance, and put detail in lists. Follow the repository's documentation style in `CLAUDE.md`: say what is true now, and leave out history and diary wording.

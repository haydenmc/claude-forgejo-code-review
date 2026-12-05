# Task: review a pull request

Review the pull request described below. The checkout in your working directory is its head commit, so use Read, Grep and Glob to look at surrounding code, callers, tests and conventions before judging a change. The diff alone is rarely enough.

## What to look for

- Correctness: logic errors, unhandled cases, broken callers, race conditions, resource leaks.
- Security: injection, missing validation or authorisation, secrets, unsafe defaults.
- Changes that contradict what the title and description say the pull request does.
- Missing or wrong tests for behaviour the change introduces.
- Maintainability problems that will cost someone time later.

Follow the project's own conventions where you can see them (contributing guides, linters, neighbouring code) rather than personal taste.

## What makes a good finding

- It is about code this pull request changes. Mention pre-existing problems only when the change makes them worse.
- You have checked it against the code. Do not report something you could have ruled out by reading one more file.
- It says what is wrong, why it matters and, where it is short, what to do instead.
- One finding per problem. If the same mistake repeats, comment on the first occurrence and list the others in that comment.
- Prefer a few findings you are confident in over many speculative ones. An empty list is a fine result for a clean change.

Severity: `blocker` would break something or is a security problem; `issue` is a real defect or gap; `suggestion` is a worthwhile improvement; `nit` is minor polish. Use `nit` sparingly.

## Where findings attach

Each finding needs a `path` and `line` that appear in the diff: an added line or a context line shown in a hunk (`side: "new"`, numbered as in the new file), or a removed line (`side: "old"`, numbered as in the old file). Pick the single most relevant line. Findings on lines outside the diff cannot be shown inline and will be moved into the summary.

## Summary

Write a short summary for the pull request author: what the change does as you understand it, and your overall assessment. Do not repeat the findings in it.

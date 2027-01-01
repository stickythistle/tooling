---
name: review-correctness
description: 'Reviews whether a change does what it claims under every input and failure: correctness, edge cases, error handling, concurrency, security, config, deployment, migration. Use when asked "is this correct" or "what breaks when this fails", or when reviewing a PR or diff.'
---

# Review correctness

## The question

Does the change do what it claims, for every input and every failure?

A change that works only on the path its author took is the defect this skill exists to find: the write before its precondition, the rollback that undoes a resource it never took, the failure that reads as a success.

## Method

1. Establish what the change claims, from the PR body, the linked issue and the description of the work.
2. Read `references/checks.md`.
3. Read the code the diff changes, not the tests. List what it can be in: each input it reads, each state it can be in, each failure it can hit, each caller that can reach it at once.
4. Take each check the change touches in turn over that list. A check the change leaves alone has nothing to say about it.
5. For each candidate, trace the path the defect takes and say what the caller sees. Where the path is unclear, reproduce it: run the case, send the request, read the output.
6. Where two checks cover one defect, keep the check whose rule the defect breaks. Where one defect has two causes, raise both.
7. Place each finding at the line it concerns, with its severity and the check it breaks.

## Severity

- **P1** blocks the merge: the change fails at what it claims, loses data, or opens a hole another user can reach.
- **P2** is fixed in the same PR: a defect that shows up on an input the change rarely sees.
- **Nit** is optional: a value shown as current when it may be stale.

The checks that are usually P1:

| Check | What it costs |
|---|---|
| A workload gets only what it needs | the operator's whole environment reaches the child process |
| A secret never reaches a place another user can read | a secret on a command line, in a shared path, in a log |
| A value comes from the source it claims to | the decision is made against the wrong record |
| A partial failure releases only what this operation took | the rollback destroys work it never took |
| A destructive step confirms the target is in the state it expects | the step wipes what the change did not write |
| A continuation resumes the work it inherits | the task starts again and the earlier attempt is lost |
| Every precondition is checked before the first write | the write lands for a request the check rejects |
| A failure is reported as a failure | the failure never reaches the caller |
| Two callers cannot take the same thing | two callers take the same record |
| Every object carries the access control it needs | a partition or a view stays open |
| The manifest names an API group, version and kind the platform accepts | the platform refuses the resource |
| A configuration change takes effect | the service keeps running the old value |
| A verdict reads the check's conclusion, not its output | a red head passes the check |
| The deployment's dependencies resolve at run time | the pods cannot pull the image |
| The code compiles and its imports resolve | the change never builds |

## Scope

This skill covers whether the change does what it claims under every input and failure: correctness, edge cases, error handling, concurrency, security, configuration and data migration.

A finding about the tests a change carries belongs to `review-tests`; documentation that has drifted from the code belongs to `review-docs`; duplication, structure, scope and naming belong to `review-structure`.

Name the sibling in one line and leave its checks to it.

A finding about the process belongs to the scripts: squash state, commit identity and sign-off, stale draft markers, trailing newlines, ADR number collisions.

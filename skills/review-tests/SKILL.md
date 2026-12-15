---
name: review-tests
description: Reviews whether a change's tests would catch the change breaking. Use when checking test coverage, when asked "would these tests catch it" or "is this change tested", or when reviewing a PR or diff.
---

# Review tests

## The question

Would the tests fail if the change were wrong?

A green suite that a broken change also passes is the defect this skill exists to find. It has two shapes: a path the change adds that nothing exercises, and a test that cannot fail.

## Method

1. Read `references/checks.md` and work through every check the change touches.
2. Read the production code the diff changes, not the tests. List what it can do wrong: every new or changed branch, guard, refusal, error path, boundary, retry and side effect.
3. Find the test that exercises each item. An item with no test is a finding.
4. For each test, ask what would make it fail. Revert, invert or delete the production line it covers: the test must go red.
5. Where the answer is unclear, run it. Revert or invert the line locally and run the test; report the result, not the suspicion.
6. Place each finding at the line it concerns, with its severity, naming the mutation that survives and the test that should have failed.

## Severity

- **P1** blocks the merge: a fix with no test that fails when the fix is reverted, or a changed script that no test executes.
- Also P1: the checks about a test that cannot fail, a fake that lies, a test off the production path, or a suite left asserting a replaced contract.
- **P2** is fixed in the same PR: a missing case off the change's main path, an assertion looser than the property it names, a sleep where a condition belongs, or a test that depends on the machine.
- **Nit** is optional: test naming and layout, plus a fixture that reads worse than it needs to.

## Scope

This skill covers what the tests cover and what they prove. swe-tester writes the test a change is missing; this skill reviews the tests a change carries.

A defect in the production code belongs to `review-correctness`; documentation that has drifted from the code belongs to `review-docs`; duplication, structure, scope and naming belong to `review-structure`.

Name the sibling in one line and leave its checks to it. A finding about the process, such as squash state or commit identity, belongs to the scripts.

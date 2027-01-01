---
name: review-docs
description: Reviews whether docs, comments and PR text match the code. Use when asked "are these docs stale", "is the PR description right" or "does this read well", when checking documentation drift, or when reviewing a PR or diff.
---

# Review docs

## The question

Do the docs, the comments and the pull request text say what the code does? Do they read well?

Two defects: text that has drifted from the code it describes; text that says the same thing twice, in the past tense, or in words the reader cannot parse.

## Method

1. Read the pull request body and the linked issue. Write down what the change claims: the behaviour it adds or changes, the decisions it makes, the constraints it introduces. Every later check is judged against those claims.
2. Read `references/checks.md` and work through every check the change touches.
3. Read the code the diff changes, next to the text that describes it. For each comment, docstring, documentation section and pull request paragraph, ask what the code now does and whether the text still says it.
4. Apply the same checks to the pull request body; a body that misstates the change drifts like a doc does.
5. Run the prose finder over the diff (`python3 ~/.claude/skills/condense-prose/find_prose.py --diff origin/main`); condense what it flags, then report the blocks you keep and why.
6. Place each finding at the line it concerns, with its severity, quoting the text that is wrong and naming the code that says otherwise.

## Severity

- **P1** blocks the merge: a prose block the change neither condensed nor reported as kept; a doc or PR body claiming a check or a security property the code never enforces.
- Also P1: an edit that drops a rule the text existed to state; steps the text gives that fail as written.
- **P2** is fixed in the same PR: a comment that has drifted from the code; a name the tree lacks; a fact stated twice; a sentence that fails to parse; an issue number in a comment or a doc.
- **Nit** is optional: wording, ordering and layout.

## Scope

This skill covers the text: documentation, comments and pull request text. A defect in the code belongs to `review-correctness`; whether the tests would catch it belongs to `review-tests`; duplication of code, structure, scope and naming belong to `review-structure`.

Name the sibling in one line and leave its checks to it. A finding about the process, such as squash state or commit identity, belongs to the scripts.

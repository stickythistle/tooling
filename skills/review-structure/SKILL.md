---
name: review-structure
description: Reviews duplication, architecture, scope, naming. Use when asked "does this duplicate", "is this in scope", "is the structure right" or "should this be a separate service", on module boundaries, or reviewing a PR or diff.
---

# Review structure

## The question

Does the change fit where it lands: one implementation of each piece of work, one owner for each rule, one change per pull request, one name for each value?

A change that repeats what the tree already has, that lands in the wrong shape, or that carries a name for something else is the defect this skill exists to find.

## Method

1. Establish what the change claims: the behaviour it adds, the decisions it makes, the constraints it introduces, from the pull request body and the linked issue.
2. Read `references/checks.md` and work through every check the change touches.
3. Read the code the diff changes, then list what it adds: each helper, task and rule, each table and query it writes, each name it gives, each module and service boundary it draws. Read the tests for callers.
4. Take each check over that list. A check the change leaves alone has nothing to say about it.
5. For a change that adds a process or service boundary, a broker, a saga, event sourcing or CQRS, find the symptom the change names: if it names none, that is the finding.
   - A write from outside a table's single-writer owner is a finding outright, with no symptom named.
   - A cross-module read join is a finding only when you can name one of the symptoms its check lists.
6. Where two checks cover one defect, keep the one whose rule the defect breaks; where one defect has two causes, raise both.
7. Place each finding at the line it concerns, with its severity and the check it breaks.

## Severity

- **P1** blocks the merge: a second implementation that conflicts with one in an open pull request or in the tree, a write to another module's table with an invariant, a dual write, a pattern with no symptom named.
- **P2** is fixed in the same PR: a second implementation of work the tree already does, a value restated where a shared one would do, a name for the wrong thing, work the issue never asked for.
- **Nit** is optional: the wording of a name, the order two examples sit in.
- One more copy of a pattern the tree already repeats is Nit: consolidate, or accept it and stop counting. A copy that conflicts with the tree or an open pull request is P1.

The checks that are usually P1:

| Check | What it costs |
|---|---|
| A piece of work is done in one place | two open pull requests implement the same rule, and only one can merge |
| A table with an invariant has one writer | the invariant the owner enforces is broken |
| Writes to outside systems go through an outbox | the commit and the external call disagree |
| A distributed pattern names its symptom | the team maintains the complexity the pattern adds |
| A split needs one of three triggers | the split spreads the dysfunction it was meant to fix |
| Replacements are strangled, not rewritten | the old path is gone before the new one carries the traffic |

## Scope

This skill covers duplication, architecture, scope and naming: what the change repeats, where it lands, how much of it there is, and what its parts are called.

A defect in the behaviour belongs to `review-correctness`; whether the tests would catch it belongs to `review-tests`; text that has drifted from the code belongs to `review-docs`.

Name the sibling that owns a finding and leave its checks to it. A finding about the process, such as squash state or commit identity, belongs to the scripts.

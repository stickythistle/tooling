---
name: clarify-prose
description: Rewrite prose so a reader gets it right on the first pass. Use when asked to make prose clear, to define a term, to name the actor, to expand an abbreviation, or to split sentences.
---

# Clarify prose

## What it does

`condense-prose` cuts prose to its non-obvious facts. What is left is
accurate and can be dense: a term the reader has to guess, a sentence with no
actor, an abbreviation before its long form, a sentence holding two ideas.

This skill rewrites that prose so a reader gets it right on the first pass.
It may add words, and every word it adds traces to a named check. The
condense pass that follows leaves each addition alone.

## When to use it

- A pull request body, a README section or a comment that a reader has to
  read twice.
- Prose that names a term the reader has not met yet.
- A sentence that tells the reader to do two things.
- After a `condense-prose` pass, never before. The order is condense, then
  clarify: a clarification of prose that is about to be cut is work thrown
  away.

## The procedure

1. Run the finder over the change:

   ```bash
   python3 ~/.claude/skills/clarify-prose/find_unclear.py --diff origin/main
   ```

   It reports the sentences a check can decide: a sentence over the word
   limit, a sentence with more than one instruction, an abbreviation used
   before it is expanded, and a passive sentence whose actor a pattern can
   find.

   It runs no model. A sentence it reports needs a change. A sentence it
   leaves alone may still need one.

2. Read `references/checks.md` and work through the checks the finder cannot
   reach. Every check cites the standard it comes from. A rewrite can be
   defended by naming the clause.

3. Rewrite each flagged sentence, never a trim of it. A definition needs a
   subject and a verb. An actor needs its name in front of the action. A
   split needs two sentences that each hold one idea.

4. Leave the addition in the prose. Read `references/protected.toml` first.
   It holds the classes this skill adds and the shape each class has once
   the addition is in it.

   `condense-prose` recognises a check-required sentence by that shape. It
   leaves the sentence alone, and it sets the sentence's words aside from
   the size limit, up to the ceiling.

   No marker goes into the text. A PR body, a README and a code comment
   are product prose, and a marker in them is tooling markup a reader
   never asked for.

5. Run the finder again. A second pass that reports a sentence you just
   rewrote means the rewrite did not land.

6. Check the growth. The ceiling is the `ceiling` value in
   `references/protected.toml`. Prose that grows past the ceiling names the
   check that required each addition, or the addition goes.

7. Report, in the format below.

## The report

**For every sentence you changed, report the sentence before and the
sentence after.** The coordinator reads those pairs. It never rebuilds them
from the diff. The difference is the point: only the pair shows that the
meaning stayed.

One entry per changed sentence:

    skills/pr-review-coordinator/SKILL.md:24
    - "The gate runs the tests and the reviewer reads the verdict."
    + "The gate runs the tests."
    + "The reviewer reads the verdict."
    words: 12 -> 15 (+3)
    check: S2 one instruction per sentence

The text on both sides is the sentence as it stands in the file, not a
paraphrase. The word count is the count of the whole entry: the words before
the change and the words after it.

The `check:` line names the check that required the addition. A reader can
look the clause up in `references/checks.md`.

Report the sentences you kept and why, the way `condense-prose` does. A
sentence kept because it already satisfies the check is a result. A sentence
kept because the finder never reached it is a gap.

## The report and the change

The report says what changed. The change is in the file. A report is never a
substitute for the rewrite.

## Rules of engagement

- A rewrite that changes the meaning is a defect, not a style choice. If the
  prose and the code disagree, fix the code or say so in the report.
- Leave `gh pr edit`, pushing and review replies to the coordinator unless
  the instruction asks for them in so many words.
- Run this skill after `condense-prose`, never before.

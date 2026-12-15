# Documentation checks

- **The prose finder passes on the diff.**
  - Look at the diff with the prose finder: `python3 ~/.claude/skills/condense-prose/find_prose.py --diff origin/main`.
  - The violation is a flagged block the change neither condensed nor reported as kept.
  - Example: prose blocks in the diff and in a script were left flagged; the readiness check refused the pull request.

- **The doc promises only what the code delivers.**
  - Look at each claim of capability, coverage or guarantee in the text the diff touches: the route it says exists, the check it says runs, the property it says holds.
  - The violation is a doc promising a capability, a manual procedure or a guarantee the code leaves unimplemented.
  - Example: a runbook implied that reading the audit rows detects tampering, when only the HMAC verifier can.

- **An edit keeps what the text decided.**
  - Look at each hunk that rewrites prose: what it removed.
  - The violation is a dropped decision, rationale, constraint, warning or qualifier, or a qualifier silently broadened or narrowed.
  - Example: a setting's detailed rationale about stray posts was reduced to a one-line summary.

- **What the doc tells a reader to do works as written.**
  - Look at each command, invocation, ordered step and example configuration the text gives; check it against the tool it names.
  - The violation is a step out of order, a missing step, an invocation the tool rejects, or an example that fails validation when copied.
  - Example: a section described the finishing steps but left out the order they run in.

- **The comment says what the code does.**
  - Look at each comment, docstring and documentation section the diff adds or rewrites, beside the code it describes: the mechanism, the default, the fallback, the bound or limit, the owner, the key, the return, the consumers sharing it.
  - The violation is a mechanism, default, fallback, bound or limit, owner, key or return the text names wrongly, a consumer of a shared resource the text leaves out, or a blame on a step the change removed.
  - Example: a comment said a required image variable must be set, while the code silently falls back.

- **The text carries no reference to the work behind it.**
  - Look at each comment, docstring and documentation section for references to the past or the tracker: what used to happen, the incident that led here, an issue, a pull request, a review round.
  - The violation is a comment that narrates the past, or a comment, docstring or documentation section that names an issue, a pull request or a review round.
  - Example: a doc comment said a value `used to be computed`, leaving out the hazard the test guards against.

- **A fact is stated once.**
  - Look at each fact the diff documents and at every place that states it.
  - The violation is the same explanation in two files, or the same rule restated in two comments of one file.
  - condense-prose's `duplicate` and `near-duplicate` findings catch the identical text; this check is for one fact in different words.
  - Example: the same packaging instructions appeared in three README files.

- **The comment adds what the code leaves unsaid.**
  - Look at each comment the diff adds for what it explains beyond the code beside it.
  - The violation is a comment that explains the code it sits on.
  - condense-prose's `echoes-code` finding catches the comment that names the next line's identifiers; act on it first.
  - Example: a comment explained a discarded return value that the line beside it already made obvious.

- **Every name the doc uses points at what it names; a comment cites no line number.**
  - Look at each command, route, file, type, flag, path and line number the text names; find it in the tree.
  - The violation is a name the tree lacks, a name the tree spells another way, a line number the comment cites, or a file cited for the wrong thing.
  - Example: a runbook pointed operators at an audit-log endpoint and two commands that were never in the tree.

- **Every sentence parses and names its terms.**
  - Look at each sentence the diff adds: read it as a sentence, then check every term it uses.
  - The violation is a sentence that fails to parse, a label that reads as two states, or a term used for the wrong thing.
  - Example: a status label of two words read as two separate states when it named one compound condition.

- **The docs that named what the change replaced are updated.**
  - Look at each resource, dependency, setting or feature the diff removes or replaces. Then look at every place that names it: docs, comments, examples and inventories.
  - The violation is a place that still describes the old state.
  - Example: four places in the documentation and the inline comments still described a dependency the change removed.

- **A comment is as short as its rule.**
  - Look at each comment and docstring the diff adds: how many lines it takes, what else it carries.
  - The violation is a paragraph of explanation on a rule one line would carry, or a comment that carries material belonging to another decision.
  - condense-prose's `oversize` finding flags a block that runs long; act on it before this check.
  - Example: a configuration file carried a multi-paragraph comment that included a discussion of an unrelated gate.

- **The doc gives the reason that applies.**
  - Look at each comment or documentation section that states a rule: why it is there, what the reader loses when it is broken.
  - The violation is a rule restated with nothing about why it matters to the reader, or a reason that names a cause that applies elsewhere.
  - Example: a comment justified a storage choice with a risk that applied to the other paths as much as to this one.

- **The doc states the preconditions, caveats and limitations.**
  - Look at each setting, mode and limit the text describes: what must be set first, what holds in one mode only, what silently stops working.
  - The violation is a required setting left unstated, a caveat that lives only in a comment the reader never sees, or a conditional requirement stated as unconditional.
  - Example: the documentation for a digest said nothing about the setting that must be present or no digest rows are written.

- **The doc is consistent with itself and with every other definition.**
  - Look at each term the diff defines, then at every place that defines it: the same file, another file, the repository's own terms.
  - The violation is a new clause that redefines a term another page defines, or a sentence the next sentence refutes.
  - Example: a new clause defined a term differently from the definition the same file gave at the top.

- **The doc comment sits on the function it describes.**
  - Look at each doc comment: the item it is attached to.
  - The violation is a paragraph that belongs on the neighbouring function.
  - Example: a paragraph describing one variant of a function sat in the doc of the other variant.

- **The doc reports the status of decisions and issues as it stands.**
  - Look at each decision record, ADR and issue link the diff touches: accepted or draft, open or closed.
  - The violation is a status the text never corrected once the change settled it, such as a decision marked accepted before the change finished, or a point left open that an issue had decided.
  - Example: a section left a decided point reported as open.

- **A record of what happened is left alone.**
  - Look at each dated entry, log line or result row the diff touches: living documentation, or the record of what already ran.
  - The violation is a record rewritten to match the new state.
  - Example: a dated result row was rewritten; it was the record of what ran that day.

- **A comment sits next to the code it explains.**
  - Look at each comment the diff moves or adds; find the code it explains.
  - The violation is a comment separated from its subject, or a comment moved away from its code to satisfy a linter.
  - Example: a comment explaining a join sat after the query, away from the joins it explains.

- **The doc adds no decision nobody made.**
  - Look at each conclusion, design claim and decision the diff adds to a doc, plus the issue or discussion that settled it.
  - The violation is a decision no issue or discussion made.
  - Example: two sections asserted decisions that no issue had made.

- **The text serves every consumer it reaches.**
  - Look at each comment or doc: who reads it, whether the rationale it gives belongs to one of them.
  - The violation is a comment carrying one deployment's reason while the file serves others.
  - Example: a header comment gave a reason specific to one deployment, while the script also served another.

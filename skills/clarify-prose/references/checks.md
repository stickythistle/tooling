# Plain-language checks

Each check has an id, the clause it comes from, what a violation looks like,
and the fix. The id is what the report and the finder use.

The standards:

- **ASD-STE100 Simplified Technical English**.
- **ISO 24495-1**, Plain language, Part 1: Governing principles and
  guidelines.
- **California Plain Language Equity Standard**, California Office of Data
  and Innovation.
- **Plain Writing Act of 2010**, Pub. L. 111-274, 124 Stat. 2861.
- **Maryland Digital Playbook, Plain Language Standards**.

## Words

### T1 — One word, one meaning

- **Clause:** ASD-STE100, Rule 1.3, "Use approved words only with their
  approved meanings".
- **Clause:** the STE dictionary gives each approved word one meaning and
  one part of speech.
- **Violation:** the same word carries two meanings in one document. The
  reader has to learn it twice.
- **Fix:** pick the one meaning the document is about. Use a different word
  for the other. A term of the subject field is named once, in its approved
  meaning. It keeps that meaning for the rest of the document.

### T2 — A term is defined on first use

- **Clause:** Maryland Digital Playbook, Plain Language Standards, "Define
  and explain technical terms", "Use definitions. Clarify the term in the same
  paragraph."
- **Clause:** California Plain Language Equity Standard, "All state
  departments should", "Avoid jargon and technical terms as much as
  possible".
- **Clause:** ISO 24495-1, 5.3.2 "Choose familiar words".
- **Violation:** the reader meets a term the first time in a sentence that
  cannot be understood without it.
- **Fix:** define the term in the sentence that uses it, in the words a
  reader already knows. A term is defined once. Later uses leave the
  definition out.

### T3 — An abbreviation is expanded on first use

- **Clause:** ASD-STE100, Rule 8.3, "You can use parentheses ... To include
  abbreviations", whose example writes the long form first.
- **Clause:** Maryland Digital Playbook, Plain Language Standards, "Define
  and explain technical terms", "Use definitions", whose example expands an
  abbreviation.
- **Violation:** the reader meets the short form first. The long form comes
  later, or nowhere.
- **Fix:** write the long form first and the short form in brackets. The
  short form alone is enough after that.

## Sentences

### S1 — A sentence is short enough to read at once

- **Clause:** ASD-STE100, Rule 6.3, "Write short sentences. Use a maximum
  of 25 words in each sentence" for descriptive writing.
- **Clause:** ASD-STE100, Rule 5.1, "Write short sentences. Use a maximum of
  20 words in each sentence" for procedures.
- **Clause:** ISO 24495-1, 5.3.4 "Write concise sentences".
- **Clause:** Maryland Digital Playbook, Plain Language Standards, "Use short
  sentences", "Limit sentences to 15-20 words".
- **Violation:** the reader has to hold the whole sentence in the head before
  the verb arrives.
- **Fix:** split the sentence at its ideas, as S2 says. Then cut what the
  reader never needs. The finder counts a sentence at 25 words, the
  descriptive limit. A procedure is held to 20.

### S2 — One instruction per sentence

- **Clause:** ASD-STE100, Rule 5.2, "Write only one instruction in each
  sentence unless two or more actions occur at the same time".
- **Clause:** ISO 24495-1, 5.3.3 "Write clear sentences".
- **Clause:** Maryland Digital Playbook, Plain Language Standards, "Use short
  sentences", "Break apart complex ideas so there is only one idea in each
  sentence".
- **Violation:** the sentence tells the reader to do two things. One of them
  gets missed.
- **Fix:** one instruction per sentence, in the order the reader does them.
  Two actions that happen at the same time can keep one sentence.

### A1 — The actor is named

- **Clause:** ASD-STE100, Rule 3.6, "Use the active voice. In descriptive
  writing, you can use the passive voice only when the agent is unknown".
- **Clause:** Maryland Digital Playbook, Plain Language Standards, "Use
  active voice", "Active voice makes it clear who is supposed to do what".
- **Violation:** the sentence hides who acts. The reader cannot tell what
  the sentence asks of them.
- **Fix:** put the actor in the subject and the action in the verb. When the
  actor is unknown, say that the actor is unknown.

## The document

### P1 — The reader can find what they need

- **Clause:** ISO 24495-1, Principle 2, "Readers can easily find what they
  need (findable)".
- **Clause:** ISO 24495-1, 5.2.2 "Structure the document for readers" and
  5.2.4 "Use headings to help readers predict what comes next".
- **Clause:** Maryland Digital Playbook, Plain Language Standards, "Organize
  information", "Use headings and subheadings to guide readers through the
  document".
- **Violation:** the fact the reader wants is in the file, in a place the
  reader never looks.
- **Fix:** a heading that names what is under it. The fact goes where the
  reader's question leads them.

### P2 — The reader understands it on the first pass

- **Clause:** ISO 24495-1, Principle 3, "Readers can easily understand what
  they find (understandable)".
- **Clause:** ISO 24495-1, 5.3.3 "Write clear sentences" and 5.3.5 "Write
  clear and concise paragraphs".
- **Clause:** California Plain Language Equity Standard, "All state
  departments should", "Provide information to the public at an 8th grade
  reading level or lower".
- **Clause:** Plain Writing Act of 2010, section 3(3): plain writing is
  "writing that is clear, concise, well-organized".
- **Clause:** the same section: plain writing "follows other best practices
  appropriate to the subject or field and intended audience".
- **Violation:** the reader understands each word and still misses the
  sentence.
- **Fix:** the sentence-level checks above. Then read the paragraph as a
  whole: one topic per paragraph, the topic in the first sentence.

### P3 — The reader can use it

- **Clause:** ISO 24495-1, Principle 4, "Readers can easily use the
  information (usable)".
- **Clause:** ISO 24495-1, 5.4.2 "Evaluate the document continually as it
  is developed" and 5.4.3 "Evaluate the document further with readers".
- **Clause:** Plain Writing Act of 2010, section 4(a)(1)(C): an agency
  "train[s] employees in plain writing".
- **Violation:** the prose is clear and the reader still cannot act. Nothing
  says what to do with it.
- **Fix:** name the action the reader takes. Check the document against the
  readers it is for.

## Unsettled

These are cited by the standard and the principle, because the clause could
not be pinned down. They are listed so nobody reads a gap as a citation.

- **The STE rule that requires an abbreviation to be expanded on first
  use.** ASD-STE100 carries no rule that says it. Rule 8.3 allows brackets
  to carry an abbreviation. Its example writes the long form first.

  T3 leans on that example and on Maryland's "Use definitions" for the
  requirement itself.
- **The clause text of ISO 24495-1, 5.2.3 to 5.4.4.** The clause numbers
  and the titles are taken from the published table of contents. The wording
  of each clause is left out here. P1 to P3 cite the titles.
- **The California standard's own numbering.** The Plain Language Equity
  Standard is published as a page with named sections and no clause numbers.
  Its checks cite the section by name.

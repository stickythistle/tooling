#!/usr/bin/env python3
"""Flag the prose a check in `references/checks.md` requires a change to.

Deterministic: it reports what a pattern can tell, and it runs no model. A
sentence it reports needs a change. A sentence it leaves alone may still need
one.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import sys
import tokenize
import tomllib
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROTECTED = HERE / "references" / "protected.toml"

# ASD-STE100 Issue 9, Rule 6.3: a descriptive sentence has a maximum of 25
# words. Rule 5.1 sets 20 for a procedural sentence.
MAX_WORDS = 25

# The check each finding belongs to, in `references/checks.md`.
CHECK_OF = {
    "long-sentence": "S1",
    "two-instructions": "S2",
    "unexpanded-abbreviation": "T3",
    "passive-voice": "A1",
}


def protected_classes() -> dict[str, dict]:
    """The classes clarify-prose adds, from the file condense-prose reads too.

    A class's shape says what the sentence looks like once the clarification
    is in it. The abbreviation class holds the short form in its first group.
    """
    try:
        with PROTECTED.open("rb") as fh:
            doc = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {
        entry["id"]: entry
        for entry in doc.get("class", [])
        if entry.get("id") and entry.get("shape")
    }


CLASSES = protected_classes()
# The shape of the class that expands an abbreviation. Its first group holds
# the short form, so the checker and condense-prose agree on what an expanded
# abbreviation looks like.
EXPANDED = re.compile(
    CLASSES.get("expand-abbreviation", {}).get("shape", r"()")
)


# A sentence ends at a full stop, a question mark or an exclamation mark.
SENTENCE_END = re.compile(r"[.!?]+[\"')\]]*\s+")
# A token that ends no sentence: an initial, an initialism or a name the
# reader knows ("U.S.", "e.g.", "No.").
ABBREVIATION = re.compile(
    r"^(?:[A-Za-z]|[A-Za-z]\.[A-Za-z](?:\.[A-Za-z])?|e\.g|i\.e|etc|vs|cf|fig|no|"
    r"mr|mrs|ms|dr|st|approx|al|dept|est|vol)$",
    re.IGNORECASE,
)
# The join that carries a second instruction.
JOIN = re.compile(r"\s+(?:and|then)\s+|;\s*", re.IGNORECASE)
# An abbreviation. The expansion that introduces it is the shape of the
# class that expands one, read from the file both skills read.
ABBREVIATED = re.compile(r"\b[A-Z][A-Z0-9]{1,}\b")
# A file name, which is a literal and not an abbreviation.
FILE_NAME = re.compile(r"\b[A-Z][A-Z0-9]{1,}\.[a-z]{1,4}\b")
# A passive sentence: the verb "to be" and a past participle. The participle
# in "-en" is one of the irregular ones. "is broken" and "is open" read as
# passive only when the participle is on the list.
IRREGULAR = (
    "taken|written|spoken|broken|chosen|driven|given|seen|shown|known|done|"
    "made|sent|set|put|kept|held|built|found|thought|brought|caught|taught|"
    "left|felt|meant|met|paid|read|said|sold|told|understood|won|run|"
    "become|born|drawn|fallen|frozen|hidden|risen|sworn|woven|thrown|bound"
)
PASSIVE = re.compile(
    r"\b(?:is|are|was|were|be|been|being)\s+"
    r"(?:(?:not|also|already|always|usually|often|never|only|still|then)\s+)*"
    r"(?:\w+ed\b|(?:" + IRREGULAR + r")\b)",
    re.IGNORECASE,
)

# The verbs whose presence says a clause is an instruction. A closed list, so
# a noun that ends in "s" reads as no verb.
VERBS = frozenset("""
be have do say get make go know take see come think look want use find give
tell work call try ask need feel become leave put mean keep let begin seem
help talk turn start show hear play run move live believe bring happen write
provide sit stand lose pay meet include continue set learn change lead
understand watch follow stop create speak read allow add spend grow open walk
win offer remember love consider appear buy wait serve die send expect build
stay fall cut reach kill remain suggest raise pass sell require report decide
pull
""".split())
IRREGULAR_VERBS = frozenset("""
is are was were been being am has have had does did went gone made took taken
gave given saw seen said told got gotten found thought brought wrote written
read left felt kept held built sent set put ran run began begun meant met paid
sold understood won
""".split())


def is_verb(word: str) -> bool:
    """Whether a word is a verb in a form this checker knows."""
    w = word.lower().strip(".,;:!?\"'()")
    if not w:
        return False
    if w in IRREGULAR_VERBS:
        return True
    for verb in VERBS:
        if w in (verb, verb + "s", verb + "es", verb + "ed", verb + "ing"):
            return True
        if verb.endswith("e") and w == verb[:-1] + "ing":
            return True
        if len(verb) > 2 and verb[-1] == verb[-2] and w == verb + verb[-1] + "ing":
            return True
    return False


@dataclass
class Sentence:
    """One sentence of prose, with the line it starts on."""
    line: int
    text: str


def python_prose(src: str) -> list[tuple[int, str]]:
    """The comments and the docstrings of a Python file."""
    rows: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                rows.append((tok.start[0], tok.string.lstrip("#").strip()))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    try:
        tree = ast.parse(src)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                doc = ast.get_docstring(node, clean=True)
                if doc:
                    rows.append((node.body[0].value.lineno, " ".join(doc.split())))
    return sorted(rows)


def markdown_prose(src: str) -> list[list[tuple[int, str]]]:
    """The paragraphs of a Markdown file, without the code and the frontmatter.

    The frontmatter is metadata: the name and the description of a skill are
    no prose a reader reads.
    """
    lines = src.splitlines()
    frontmatter = 0
    if lines and lines[0].strip() == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                frontmatter = index + 1
                break
    paragraphs: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(lines, 1):
        if number <= frontmatter:
            continue
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if not line.strip():
            if current:
                paragraphs.append(current)
                current = []
            continue
        current.append((number, line.strip()))
    if current:
        paragraphs.append(current)
    return paragraphs


def prose(path: Path) -> list[list[tuple[int, str]]]:
    """The prose of a file, as paragraphs of (line number, text) pairs."""
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if path.suffix == ".py":
        return [[row] for row in python_prose(src)]
    if path.suffix == ".md":
        return markdown_prose(src)
    return plain_prose(src)


def plain_prose(src: str) -> list[list[tuple[int, str]]]:
    """The paragraphs of a plain text file, without the frontmatter."""
    lines = src.splitlines()
    frontmatter = 0
    if lines and lines[0].strip() == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                frontmatter = index + 1
                break
    paragraphs: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for number, line in enumerate(lines, 1):
        if number <= frontmatter:
            continue
        if not line.strip():
            if current:
                paragraphs.append(current)
                current = []
            continue
        current.append((number, line.strip()))
    if current:
        paragraphs.append(current)
    return paragraphs


def _join(rows: list[tuple[int, str]]) -> tuple[str, list[int]]:
    """The prose as one string, with the line each character came from."""
    parts: list[str] = []
    owner: list[int] = []
    for number, text in rows:
        if parts:
            parts.append(" ")
            owner.append(number)
        parts.append(text)
        owner.extend([number] * len(text))
    return "".join(parts), owner


def _ends_with_abbreviation(chunk: str) -> bool:
    """Whether the text before the full stop is an initial or a name."""
    word = chunk.rstrip().rstrip(".").rstrip("\"')]").split()[-1] if chunk.split() else ""
    return bool(ABBREVIATION.match(word))


def sentences(rows: list[tuple[int, str]]) -> list[Sentence]:
    """The sentences of the prose, with the line each one starts on."""
    text, owner = _join(rows)
    found: list[Sentence] = []
    start = 0
    for match in SENTENCE_END.finditer(text):
        if _ends_with_abbreviation(text[start : match.start()]):
            continue
        chunk = text[start : match.end()].strip()
        if chunk:
            found.append(Sentence(owner[start], chunk))
        start = match.end()
    tail = text[start:].strip()
    if tail:
        found.append(Sentence(owner[start], tail))
    return found


def findings_for(sentence: Sentence, expanded: set[str]) -> list[tuple[str, str]]:
    """The findings of one sentence: (finding, the words that caused it)."""
    found: list[tuple[str, str]] = []
    words = sentence.text.split()
    if len(words) > MAX_WORDS:
        found.append(("long-sentence", f"{len(words)} words"))

    parts = [part for part in JOIN.split(sentence.text) if part.strip()]
    if len(parts) > 1:
        with_verb = sum(
            1 for part in parts if any(is_verb(w) for w in part.split())
        )
        if with_verb > 1:
            found.append(("two-instructions", " and ".join(p.strip() for p in parts)))

    bare = FILE_NAME.sub(" ", sentence.text)
    bare = re.sub(r"`[^`]*`", " ", bare)
    for match in EXPANDED.finditer(sentence.text):
        expanded.add(match.group(1))
    for match in ABBREVIATED.finditer(bare):
        token = match.group(0)
        if token in expanded:
            continue
        found.append(("unexpanded-abbreviation", token))

    if PASSIVE.search(sentence.text):
        found.append(("passive-voice", PASSIVE.search(sentence.text).group(0)))
    return found


def scan(path: Path) -> tuple[list[dict], int]:
    """The findings of a file, and the number of sentences read."""
    found: list[dict] = []
    expanded: set[str] = set()
    sentences_read = 0
    for paragraph in prose(path):
        for sentence in sentences(paragraph):
            sentences_read += 1
            for finding, detail in findings_for(sentence, expanded):
                found.append(
                    {
                        "path": str(path),
                        "line": sentence.line,
                        "check": CHECK_OF.get(finding, "?"),
                        "finding": finding,
                        "detail": detail,
                        "text": sentence.text,
                    }
                )
    return found, sentences_read


def main() -> int:
    global MAX_WORDS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", default=["."],
                        help="files or directories")
    parser.add_argument("--max-words", type=int, default=MAX_WORDS,
                        help="the word limit of a sentence")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    MAX_WORDS = args.max_words

    targets: list[Path] = []
    for raw in args.paths:
        path = Path(raw)
        if path.is_dir():
            targets += [
                p for p in sorted(path.rglob("*"))
                if p.is_file() and p.suffix in {".md", ".py", ".txt", ".rst"}
            ]
        elif path.is_file():
            targets.append(path)

    found: list[dict] = []
    total = 0
    for path in targets:
        here, count = scan(path)
        found += here
        total += count

    if args.json:
        json.dump(found, sys.stdout, indent=2)
        print()
    else:
        for item in found:
            print(
                f"{item['finding']}: {item['path']}:{item['line']} "
                f"({item['check']}) {item['detail']}"
            )
            print(f"  {item['text']}")
            print()
        print(f"{len(found)} findings in {total} sentences.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

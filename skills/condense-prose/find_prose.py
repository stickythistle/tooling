#!/usr/bin/env python3
"""Flag prose blocks that are candidates for deletion, ranked by how safe the cut is.

Deletion is a judgment call; this only finds candidates. Exit status is always 0 —
a finding is a question, not a failure.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import math
import re
import subprocess
import sys
import tokenize
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

HASH_SUFFIXES = {".toml", ".yml", ".yaml", ".sh", ".cfg", ".ini", ".cmake"}
# `#[...]` attributes are code, not comments, so Rust needs no lexer of its own.
SLASH_SUFFIXES = {".h", ".hpp", ".cc", ".cpp", ".hujson", ".js", ".ts", ".tsx", ".rs"}
# `--` needs its own lexer: the hash lexer would keep the second dash.
SQL_SUFFIXES = {".sql"}
PROSE_SUFFIXES = {".py", ".md"} | HASH_SUFFIXES | SLASH_SUFFIXES | SQL_SUFFIXES
# Interpreters whose scripts are conventionally installed without a suffix, so
# the shebang is the only thing that says what the file is.
SHEBANG_HASH = ("sh", "bash", "zsh", "ksh", "dash", "python", "ruby", "perl")


def hash_commented(path: Path, rev: str | None = None) -> bool:
    """Whether a file with no known suffix, like `bin/gate-verify` or
    `hosts.env.example`, opens with a #-shebang or a `#` comment.

    `@generated` files such as `Cargo.lock` open with a comment nobody wrote.
    """
    try:
        if rev:
            first = run(["git", "show", f"{rev}:{path}"]).split("\n", 1)[0]
        else:
            with path.open("r", errors="replace") as fh:
                first = fh.readline(200)
    except (OSError, UnicodeDecodeError, subprocess.CalledProcessError):
        return False
    first = first.rstrip("\n")
    if "@generated" in first:
        return False
    if first.startswith("#!"):
        return any(name in first for name in SHEBANG_HASH)
    return first == "#" or first.startswith("# ")

# Ranked most-mechanical first: a duplicate is a fact in N places, an oversize block
# is only a suspicion.
FINDING_ORDER = [
    "provenance",
    "duplicate",
    "enforced-in-raise",
    "echoes-code",
    "echoes-prose",
    "trailing-clause",
    "near-duplicate",
    "roadmap",
    "negative-space",
    "oversize",
]

ROADMAP = re.compile(
    r"\b(TODO|FIXME|for now|in the future|eventually|milestone|deferred|"
    r"coming soon|next step|(?:for|until|handled?|addressed?|revisit(?:ed)?|"
    r"tighten(?:ed)?|left)\s+later|will (?:be|become|land|move|need))\b",
    re.IGNORECASE,
)
# A link back to the session that wrote the change: provenance, never product history.
PROVENANCE = re.compile(r"claude\.ai/code/session_")
# Tool directives and ASCII dividers are not prose.
PRAGMA = re.compile(r"^(noqa|type:|pylint|ruff|mypy|flake8|fmt:|isort:|pragma|-\*-)", re.I)
DIVIDER = re.compile(r"[-=~#*_]{3,}")
NEGATIVE_SPACE = re.compile(
    r"\b(is not|are not|isn't|aren't|does not|doesn't|do not|don't|no longer|"
    r"rather than|instead of|not part of|lives elsewhere|nothing here|"
    r"there is no|has no)\b",
    re.IGNORECASE,
)
# A changelog bullet ends at the action; what follows a comma or dash is rationale.
TRAILING_CLAUSE = re.compile(
    r",\s+(so|which|and|because|since|making|keeping|letting|allowing|ensuring|"
    r"that way|thereby)\b|\s+—\s+|\s+--\s+",
    re.IGNORECASE,
)
BACKTICKED = re.compile(r"``([^`]+)``|`([^`]+)`")
WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]+")

# A skill file is not prose that describes behaviour. It *is* the behaviour:
# a lane loads it and acts on it. So an instruction, a rule's example, a
# trigger phrase in the description, or a negation in a skill file cannot be
# cut or reworded -- only restatements, filler and history can.
#
# The finder cannot tell an instruction from a restatement, so it marks the
# block and leaves the judgement to the reader. The mark is context, not a
# finding.
SKILL_FILE = re.compile(r"(^|/)skills/[^/]+/SKILL\.md$")

# The additions a check requires. One file, shared with clarify-prose: a
# second copy of the list would drift, and the drift would show as a
# clarification this finder reports as a cut.
PROTECTED = (
    Path(__file__).resolve().parent.parent
    / "clarify-prose"
    / "references"
    / "protected.toml"
)


def protected_doc() -> dict:
    """The file both skills read. Without it, the finder protects nothing."""
    try:
        with PROTECTED.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


PROTECTED_DOC = protected_doc()
# The classes of addition a check requires, by class id.
CLASSES = {
    entry["id"]: entry
    for entry in PROTECTED_DOC.get("class", [])
    if entry.get("id") and entry.get("shape")
}
# The most a clarification may grow a block. It bounds what a shape can
# excuse: a block may not excuse more than this share of its own words.
CEILING = float(PROTECTED_DOC.get("ceiling") or 0)

# A sentence ends at a full stop, a question mark or an exclamation mark. A
# full stop after an initial or a name ("U.S.", "e.g.") leaves the sentence
# open.
SENTENCE_END = re.compile(r"[.!?]+[\"')\]]*\s+")
NOT_A_SENTENCE_END = re.compile(
    r"(?:[A-Za-z]|[A-Za-z]\.[A-Za-z](?:\.[A-Za-z])?|e\.g|i\.e|etc|vs|cf|fig|no)$",
    re.IGNORECASE,
)

# A test file's prose states the case: what it sets up and the response
# shape it pins. Cutting it to 40 words cuts the fact the test exists for.
# Every other finding still applies there.
TEST_FILE = re.compile(r"(^|/)tests/")

STOPWORDS = frozenset(
    "a an the and or but if is are was were be been being to of in on for with "
    "that this it its as at by from so no not can will each every one two per "
    "when what which while how why has have had do does did than then there "
    "here into via same only also all any".split()
)


@dataclass
class Block:
    path: str
    line: int
    end_line: int
    kind: str
    text: str
    findings: list[str] = field(default_factory=list)
    # The block's source lines, kept only for tables: a table's rows are
    # judged one at a time, and the `--diff` filter judges only the
    # rows the diff touched, so each row has to carry the line it sits
    # on.
    lines: list[str] = field(default_factory=list)
    # Context marks where a block came from. They change how a finding is
    # read, so they travel with the block, but they are not findings
    # themselves and a count of findings ignores them.
    context: list[str] = field(default_factory=list)
    # The words a check required, which a condense pass must not cut.
    protected: int = 0
    # The block's lines as they contribute to its text: `(line, text)` for
    # each one, with the comment marker already stripped. Under `--diff`
    # the added lines of a block decide whether it is oversize, so the
    # words of each line have to be countable on their own.
    parts: list[tuple[int, str]] = field(default_factory=list)
    # Findings only the block's inherited lines carry, under `--diff`:
    # reported as pre-existing, never findings that fail a run.
    pre_existing: list[str] = field(default_factory=list)

    @property
    def words(self) -> int:
        return len(self.text.split())

    def added_words(self, added: set[int]) -> int:
        """The words this block contributes from the lines the diff added.

        A block that grew by a paragraph is judged on that paragraph.
        """
        return sum(
            len(text.split()) for line, text in self.parts if line in added
        )

    @property
    def key(self) -> str:
        return " ".join(re.sub(r"[^a-z0-9 ]", " ", self.text.lower()).split())

    @property
    def content_words(self) -> set[str]:
        return {w.lower() for w in WORD.findall(self.text)} - STOPWORDS

    def preview(self, width: int = 78) -> str:
        flat = " ".join(self.text.split())
        return flat if len(flat) <= width else flat[: width - 1] + "…"


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def joined(parts: list[tuple[int, str]]) -> tuple[str, list[int]]:
    """A block's lines as one string, with the line each character came from."""
    chunks: list[str] = []
    owner: list[int] = []
    for line, text in parts:
        if chunks:
            chunks.append(" ")
            owner.append(line)
        chunks.append(text)
        owner.extend([line] * len(text))
    return "".join(chunks), owner


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """The spans of the sentences in a text."""
    spans: list[tuple[int, int]] = []
    start = 0
    for match in SENTENCE_END.finditer(text):
        if NOT_A_SENTENCE_END.search(text[start : match.start()].rstrip()):
            continue
        spans.append((start, match.end()))
        start = match.end()
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def protected_sentences(
    parts: list[tuple[int, str]], added: set[int] | None
) -> int:
    """The words of the sentences a check required.

    A sentence a check required is recognised by its shape: the classes live
    in the file clarify-prose reads. The count is of the words on the lines a
    diff added.
    """
    if not CLASSES or not parts:
        return 0
    text, owner = joined(parts)
    count = 0
    for start, end in sentence_spans(text):
        sentence = text[start:end].strip()
        if not sentence:
            continue
        if not any(re.search(cls["shape"], sentence) for cls in CLASSES.values()):
            continue
        for word in re.finditer(r"\S+", sentence):
            if added is not None and owner[start + word.start()] not in added:
                continue
            count += 1
    return count


def exempt_words(protected: int, total: int) -> int:
    """The words a check required that the size limit sets aside.

    A clarification may grow a block by at most the ceiling, so the words it
    adds may not be more than that share of the block.
    """
    if protected <= 0:
        return 0
    allowed = math.ceil(CEILING * max(total, 0))
    return min(protected, allowed)


def changed_lines(
    base: str, paths: list[str]
) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """``(touched, added)``: the lines the diff touches, and the lines it adds.

    ``touched`` is every line the diff reaches: an added line, and for a
    deletion the two lines that border the gap. ``added`` is only the lines
    the diff puts into the file, so a caller can judge a block on what the
    diff wrote rather than on what it inherited.

    ``base`` may be ``BASE..HEAD``. A single ref is rewritten to its merge
    base so ``git diff`` against it includes uncommitted working-tree edits;
    an explicit ``A..B`` is left.
    """
    if ".." in base:
        revs = base.split("..")
    else:
        merge_base = run(["git", "merge-base", base, "HEAD"]).strip()
        revs = [merge_base]
    out = run(["git", "diff", "-U0", "--no-color", *revs, "--", *paths])
    touched: dict[str, set[int]] = defaultdict(set)
    added: dict[str, set[int]] = defaultdict(set)
    current = None
    # The new-side line number the next diff body line sits on.
    new_line = 0
    for line in out.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
        # A deleted file: its hunks belong to no file in the tree.
        elif line.startswith("+++ /dev/null"):
            current = None
        elif line.startswith("@@") and current:
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if match:
                start = int(match.group(1))
                count = int(match.group(2) or 1)
                # `+start,count` covers start..start+count-1. A pure deletion
                # (count 0) touches both lines that border its gap.
                if count:
                    touched[current].update(range(start, start + count))
                else:
                    touched[current].update({start, start + 1})
                new_line = start
        elif current and line.startswith("+") and not line.startswith("+++"):
            # The diff body is authoritative about which lines are new: a
            # hunk header gives the range, and this counts the lines in it
            # that the diff actually wrote. The header's range is not
            # enough on its own — a hunk that replaces a line carries the
            # replacement, and only the body says which side it is on.
            added[current].add(new_line)
            new_line += 1
        elif current and line.startswith(" "):
            # A context line takes a new-side number but adds nothing.
            new_line += 1
    return touched, added


def python_blocks(rel: str, src: str) -> tuple[list[Block], str]:
    """Docstrings and comment groups, plus every string raised in the file."""
    blocks: list[Block] = []
    raised: list[str] = []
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
                    literal = node.body[0].value
                    block = Block(
                        rel, literal.lineno, literal.end_lineno, "docstring", doc
                    )
                    # The docstring's own lines, so `--diff` can judge it on
                    # the lines the diff added alone.
                    block.parts = [
                        (lineno, line.strip())
                        for lineno, line in enumerate(
                            src.splitlines()[literal.lineno - 1 : literal.end_lineno],
                            literal.lineno,
                        )
                    ]
                    blocks.append(block)
            if isinstance(node, ast.Raise):
                raised += [
                    n.value
                    for n in ast.walk(node)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)
                ]
    blocks += comment_blocks(rel, src, "python")
    return blocks, " ".join(raised)


def comment_blocks(rel: str, src: str, lexer: str) -> list[Block]:
    """Comment rows grouped into blocks. ``lexer`` is python, hash, or slash."""
    rows: list[tuple[int, str]] = []
    if lexer == "python":
        try:
            for tok in tokenize.generate_tokens(io.StringIO(src).readline):
                if tok.type == tokenize.COMMENT:
                    rows.append((tok.start[0], tok.string.lstrip("#").strip()))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
    elif lexer == "hash":
        for lineno, line in enumerate(src.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") and not stripped.startswith("#!"):
                rows.append((lineno, stripped.lstrip("#").strip()))
    elif lexer == "sql":
        # SQL comments are `--` lines; strip exactly the two dashes. PRAGMA
        # below drops a `-- noqa: ...` directive (matches `^noqa`) before it
        # reaches the grouping loop, so a migration can mix prose headers with
        # lint hints.
        for lineno, line in enumerate(src.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("--") and not stripped.startswith("---"):
                rows.append((lineno, stripped[2:].strip()))
    else:
        in_block = False
        for lineno, line in enumerate(src.splitlines(), 1):
            stripped = line.strip()
            if in_block:
                rows.append((lineno, stripped.removesuffix("*/").lstrip("*").strip()))
                in_block = "*/" not in stripped
            elif stripped.startswith("//"):
                rows.append((lineno, stripped.lstrip("/").strip()))
            elif stripped.startswith("/*"):
                body = stripped.removeprefix("/*").removesuffix("*/").strip()
                rows.append((lineno, body))
                in_block = "*/" not in stripped

    blocks: list[Block] = []
    for lineno, text in rows:
        if PRAGMA.match(text):
            continue
        if blocks and blocks[-1].end_line == lineno - 1:
            blocks[-1].end_line = lineno
            blocks[-1].text += " " + text
            blocks[-1].parts.append((lineno, text))
        elif text:
            blocks.append(Block(rel, lineno, lineno, "comment", text))
            blocks[-1].parts.append((lineno, text))

    for block in blocks:
        # A label fenced by rules is a section banner: navigation, not narration.
        if DIVIDER.search(block.text):
            block.kind = "banner"
        block.text = DIVIDER.sub(" ", block.text).strip()
    return [b for b in blocks if len(b.text.split()) >= 3]


def markdown_blocks(rel: str, src: str) -> list[Block]:
    blocks: list[Block] = []
    fenced = False
    buffer: list[str] = []
    start = 0
    for lineno, line in enumerate(src.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line.strip():
            if not buffer:
                start = lineno
            buffer.append(line)
            continue
        if buffer:
            blocks += _markdown_blocks(rel, start, buffer)
            buffer = []
    if buffer:
        blocks += _markdown_blocks(rel, start, buffer)
    return [b for b in blocks if b.text]


LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def _markdown_blocks(rel: str, start: int, lines: list[str]) -> list[Block]:
    """One block per paragraph, table, or list item — a list is many facts, not one."""
    if not any(LIST_ITEM.match(line) for line in lines):
        return [_markdown_block(rel, start, start + len(lines) - 1, lines)]

    items: list[Block] = []
    for offset, line in enumerate(lines):
        if LIST_ITEM.match(line) or not items:
            items.append(Block(rel, start + offset, start + offset, "list-item", line.strip()))
            items[-1].parts.append((start + offset, line.strip()))
        else:
            items[-1].end_line = start + offset
            items[-1].text += " " + line.strip()
            items[-1].parts.append((start + offset, line.strip()))
    return items


def _markdown_block(rel: str, start: int, end: int, lines: list[str]) -> Block:
    text = " ".join(line.strip() for line in lines)
    kind = "markdown"
    if lines[0].lstrip().startswith("#"):
        kind = "heading"
    elif lines[0].lstrip().startswith("|"):
        kind = "table"
    # A table keeps its lines, so its rows can carry the line they sit
    # on for the `--diff` filter.
    block = Block(rel, start, end, kind, text, lines=list(lines) if kind == "table" else [])
    block.parts = [
        (start + offset, line.strip()) for offset, line in enumerate(lines)
    ]
    return block


def table_rows(block: Block) -> list[tuple[int, str, list[str]]]:
    """The table's rows, one per line, with the line each sits on.

    Each entry is `(line, text, cells)`: the whole line, so its cells are
    judged together, and the cells are kept so one can be judged alone.
    """
    rows: list[tuple[int, str, list[str]]] = []
    for offset, line in enumerate(block.lines):
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        text = " ".join(cell for cell in cells if cell)
        if not text:
            continue
        # The header separator carries no prose. The header row is a row,
        # and a header repeating the prose above the table is an echo of it.
        if set(text) <= set("-: "):
            continue
        rows.append((block.line + offset, text, cells))
    return rows


def _echoes(words: set[str], prose: list[Block]) -> bool:
    """True when these words repeat one of the paragraphs.

    The measure is the share of *these* words found in the paragraph.
    """
    for p in prose:
        if not p.content_words:
            continue
        if overlap(words, p.content_words) >= 0.7:
            return True
    return False


def _row_echoes(row: str, cells: list[str], prose: list[Block]) -> bool:
    """True when a row, or one of its cells, repeats a paragraph."""
    row_words = {w.lower() for w in WORD.findall(row)} - STOPWORDS
    if len(row_words) >= 3 and _echoes(row_words, prose):
        return True
    for cell in cells:
        cell_words = {w.lower() for w in WORD.findall(cell)} - STOPWORDS
        # A cell with fewer than three content words is a name or a
        # value, and is skipped.
        if len(cell_words) < 3:
            continue
        if _echoes(cell_words, prose):
            return True
    return False


def stems(text: str) -> set[str]:
    """Content words with plurals folded in, so `document` matches `documents`."""
    words = set()
    for raw in WORD.findall(text):
        word = raw.lower()
        if word in STOPWORDS:
            continue
        words.add(word[:-1] if len(word) > 3 and word.endswith("s") else word)
    return words


def overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a) if a else 0.0


def next_code_line(src_lines: list[str], block: Block) -> str:
    for line in src_lines[block.end_line : block.end_line + 3]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def identifiers(code: str) -> set[str]:
    parts: set[str] = set()
    for token in WORD.findall(code):
        parts.update(p.lower() for p in re.split(r"_|(?<=[a-z])(?=[A-Z])", token) if p)
    return parts - STOPWORDS


def text_findings(text: str, kind: str, raised: str, code: set[str]) -> list[str]:
    """Findings this prose carries on its own words."""
    found: list[str] = []
    if PROVENANCE.search(text):
        found.append("provenance")
    if ROADMAP.search(text):
        found.append("roadmap")
    if NEGATIVE_SPACE.search(text):
        found.append("negative-space")
    if raised and restated_in_raise(text, raised):
        found.append("enforced-in-raise")
    if kind == "list-item" and TRAILING_CLAUSE.search(text):
        found.append("trailing-clause")
    if kind == "comment" and len(text.split()) <= 15 and code:
        words = {w.lower() for w in WORD.findall(text)} - STOPWORDS
        if overlap(words, code) >= 0.6:
            found.append("echoes-code")
    return found


def restated_in_raise(text: str, raised: str) -> bool:
    """True when one sentence of the block says what a raise in the same file says.

    A shared backticked token alone is a coincidence — the docstring of a helper
    names the same parameters its guard rejects.
    """
    raised_words = stems(raised)
    if len(raised_words) < 3:
        return False
    for sentence in re.split(r"(?<=[.;:])\s+", text):
        quoted = {
            (m.group(1) or m.group(2)).strip() for m in BACKTICKED.finditer(sentence)
        }
        if not any(len(q) > 2 and q in raised for q in quoted):
            continue
        words = stems(sentence)
        if words and overlap(words, raised_words) >= 0.5:
            return True
    return False


def collect(
    paths: list[Path],
    root: Path,
    min_words: int,
    rev: str | None = None,
    touched: dict[str, set[int]] | None = None,
    added: dict[str, set[int]] | None = None,
) -> list[Block]:
    """Scan ``paths``; with ``rev`` set, read them out of that commit.

    With ``touched`` set, only the lines a diff named are judged. With
    ``added`` set as well, ``oversize`` is decided by the lines the diff
    added: a block that grew by a paragraph is judged on that paragraph.
    """
    blocks: list[Block] = []
    for path in paths:
        try:
            src = (
                run(["git", "show", f"{rev}:{path}"]) if rev else path.read_text()
            )
        except (OSError, UnicodeDecodeError, subprocess.CalledProcessError):
            continue
        try:
            rel = str(path.relative_to(root))
        except ValueError:
            rel = str(path)
        lines = src.splitlines()
        if path.suffix == ".py" or (not path.suffix and src.startswith("#!") and "python" in src.split("\n", 1)[0]):
            found, raised = python_blocks(rel, src)
        elif path.suffix == ".md":
            found, raised = markdown_blocks(rel, src), ""
        elif path.suffix == ".sql":
            found, raised = comment_blocks(rel, src, "sql"), ""
        else:
            lexer = "slash" if path.suffix in SLASH_SUFFIXES else "hash"
            found, raised = comment_blocks(rel, src, lexer), ""

        prose = [b for b in found if b.kind not in {"table", "heading"}]
        # A skill file's blocks are marked, not protected: the mark says
        # how to read a finding there, it does not stand in for one.
        in_skill = bool(SKILL_FILE.search(rel))
        in_test = bool(TEST_FILE.search(rel))
        for block in found:
            if in_skill:
                block.context.append("skill-file")
            # The words a check required are set aside from the size limit.
            block.protected = protected_sentences(
                block.parts,
                added.get(block.path, set()) if added is not None else None,
            )
            # A table's length comes from its row count, so no table is
            # oversize. The per-row checks below still apply to it.
            if (block.kind != "table" and not in_test
                    and block.words > min_words):
                # Under `--diff` the size is what the diff wrote: a block
                # that grew by a paragraph is judged on that paragraph.
                size = block.words
                if added is not None:
                    size = block.added_words(added.get(block.path, set()))
                if size - exempt_words(block.protected, size) > min_words:
                    block.findings.append("oversize")
            # A block the diff partly changed is judged on the lines
            # the diff wrote; findings only its inherited lines carry
            # are pre-existing. Once the diff's words are at least
            # half the block's, it is the diff's own prose, judged
            # whole.
            own_text = ""
            if added is not None:
                own = [
                    text
                    for line, text in block.parts
                    if line in added.get(block.path, set())
                ]
                if own and len(own) < len(block.parts):
                    own_words = sum(len(text.split()) for text in own)
                    if own_words * 2 < block.words:
                        own_text = " ".join(own)
            code = (
                identifiers(next_code_line(lines, block))
                if block.kind == "comment"
                else set()
            )
            judged = own_text if own_text else block.text
            block.findings += text_findings(judged, block.kind, raised, code)
            if own_text:
                whole = set(text_findings(block.text, block.kind, raised, code))
                block.pre_existing = sorted(
                    whole - set(block.findings),
                    key=lambda f: FINDING_ORDER.index(f),
                )
            if block.kind == "table":
                judged = table_rows(block)
                if touched is not None:
                    # A row the diff never touched stays unjudged.
                    diff_lines = touched.get(block.path, set())
                    judged = [
                        (lineno, text, cells)
                        for lineno, text, cells in judged
                        if lineno in diff_lines
                    ]
                for _, row, cells in judged:
                    # The row is the unit: a row that restates the
                    # paragraph is an echo. A cell is judged the same
                    # way, because a row's own cells dilute its share
                    # of the paragraph.
                    if _row_echoes(row, cells, prose):
                        block.findings.append("echoes-prose")
                        break
        blocks += found
    return blocks


def cross_file_duplicates(blocks: list[Block]) -> list[list[Block]]:
    groups: dict[str, list[Block]] = defaultdict(list)
    for block in blocks:
        if block.words >= 4:
            groups[block.key].append(block)

    exact = []
    for members in groups.values():
        if len({b.path for b in members}) > 1:
            for block in members:
                block.findings.append("duplicate")
            exact.append(members)

    flagged = {id(b) for group in exact for b in group}
    unique = [b for b in blocks if b.words >= 8 and id(b) not in flagged]
    near: list[list[Block]] = []
    for i, left in enumerate(unique):
        for right in unique[i + 1 :]:
            if left.path == right.path:
                continue
            if SequenceMatcher(None, left.key, right.key).ratio() >= 0.85:
                left.findings.append("near-duplicate")
                right.findings.append("near-duplicate")
                near.append([left, right])
    return exact + near


def rank_findings(blocks: list[Block]) -> None:
    """Order each block's findings so the first one is the most mechanical cut."""
    for block in blocks:
        block.findings = sorted(
            dict.fromkeys(block.findings), key=lambda f: FINDING_ORDER.index(f)
        )


def report(blocks: list[Block], groups: list[list[Block]]) -> None:
    flagged = [b for b in blocks if b.findings]
    by_kind: dict[str, list[Block]] = defaultdict(list)
    for block in flagged:
        by_kind[block.findings[0]].append(block)

    # The skill-file notice comes first, because it changes what every
    # other finding on those blocks means.
    skill_blocks = [b for b in flagged if "skill-file" in b.context]
    if skill_blocks:
        print(
            "skill-file: these blocks are in a skill file, which is the "
            "behaviour rather than a description of it."
        )
        print(
            "  An instruction, a rule's example, a trigger phrase in the "
            "description, or a negation cannot be cut or reworded."
        )
        print(
            "  Only restatements, filler and history can. A flagged block with "
            "none of those to remove stays, and is reported as kept."
        )
        print()

    grouped_ids = {id(b) for group in groups for b in group}
    for group in groups:
        kind = group[0].findings[0]
        print(
            f"{kind}: {len(group)} copies, {group[0].words} words each "
            f"— keep one, delete {len(group) - 1}"
        )
        for block in group:
            print(f"  {block.path}:{block.line}")
        print(f"  {group[0].preview()}")
        print()

    for kind in FINDING_ORDER:
        rest = [
            b for b in by_kind.get(kind, []) if id(b) not in grouped_ids
        ]
        for block in rest:
            tags = ",".join(block.findings)
            note = f" [{','.join(block.context)}]" if block.context else ""
            print(
                f"{tags}{note}: {block.path}:{block.line} "
                f"({block.words} words, {block.kind})"
            )
            print(f"  {block.preview()}")
            print()

    # Findings only inherited lines carry are context for the change,
    # not a reason to refuse it.
    pre = [b for b in blocks if b.pre_existing]
    if pre:
        print(
            "pre-existing: these findings sit on lines the diff did not "
            "change; they do not fail the run."
        )
        for block in pre:
            tags = ",".join(block.pre_existing)
            note = f" [{','.join(block.context)}]" if block.context else ""
            also = " (also flagged above)" if block.findings else ""
            print(
                f"{tags}{note}{also}: {block.path}:{block.line} "
                f"({block.words} words, {block.kind})"
            )
            print(f"  {block.preview()}")
            print()

    words = sum(b.words for b in flagged)
    print(
        f"{len(flagged)} of {len(blocks)} prose blocks flagged, {words} words in play."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", default=["."], help="files or directories")
    parser.add_argument("--diff", metavar="REF", help="only blocks the diff vs REF touches")
    parser.add_argument("--min-words", type=int, default=40, help="oversize threshold")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    root = Path.cwd()
    touched: dict[str, set[int]] = {}
    added: dict[str, set[int]] = {}
    candidates: list[Path] = []
    rev = args.diff.split("..")[-1] if args.diff and ".." in args.diff else None
    if args.diff:
        touched, added = changed_lines(args.diff, args.paths)
        candidates = [
            Path(p)
            for p in touched
            if (Path(p).suffix in PROSE_SUFFIXES or hash_commented(Path(p), rev))
            and (rev or Path(p).is_file())
        ]
    else:
        for raw in args.paths:
            path = Path(raw)
            if path.is_dir():
                candidates += [
                    p
                    for p in path.rglob("*")
                    if (p.suffix in PROSE_SUFFIXES or (p.is_file() and hash_commented(p)))
                    and ".git" not in p.parts
                ]
            elif path.suffix in PROSE_SUFFIXES or hash_commented(path):
                candidates.append(path)

    blocks = collect(
        sorted(set(candidates)),
        root,
        args.min_words,
        rev,
        touched if args.diff else None,
        added if args.diff else None,
    )
    if args.diff:
        blocks = [
            b
            for b in blocks
            if touched.get(b.path, set()) & set(range(b.line, b.end_line + 1))
        ]
    groups = cross_file_duplicates(blocks)
    rank_findings(blocks)

    if args.json:
        # Only a block with a finding is listed. Context marks ride along
        # on the blocks that are listed, so a count of the array is a count
        # of findings and nothing else.
        json.dump(
            [
                {
                    "path": b.path,
                    "line": b.line,
                    "kind": b.kind,
                    "words": b.words,
                    "findings": b.findings,
                    "context": b.context,
                    "pre_existing": b.pre_existing,
                    "text": b.text,
                }
                for b in blocks
                if b.findings
            ],
            sys.stdout,
            indent=2,
        )
        print()
    else:
        report(blocks, groups)
    return 0


if __name__ == "__main__":
    sys.exit(main())

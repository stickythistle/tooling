#!/usr/bin/env python3
"""Three checks on a change: a stale marker in a body, a text file without
a final newline, and two branches adding the same ADR number.

The judgement is pure; the reads are at the edge, and both tools agree.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import traceback
from dataclasses import dataclass, replace
from pathlib import Path

# The markers a body carries while it is still a draft, as they are
# written: the upper-case tokens match in upper case only, so lower-case
# prose passes.
MARKER_PATTERNS = (
    ("TODO", re.compile(r"\bTODO\b")),
    ("WIP", re.compile(r"\bWIP\b")),
    ("(draft)", re.compile(r"\(draft\)")),
    ("TBD", re.compile(r"\bTBD\b")),
)

# A fenced code block: three or more backticks or tildes at the start of
# a line, at any indentation, so a fence inside a list item is one.
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

# An inline code span: a run of backticks and the text it holds.
CODE_SPAN_RE = re.compile(r"(`+)([^`]+?)\1")

# An ATX heading: up to three spaces, one to six hashes, and the text.
HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})(\s|$)")

# A list item: its marker and the space after it. The content of the item
# is indented past the marker.
LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])(\s+)")

# An indented code block: four spaces of indentation, past any list the
# line sits in.
CODE_INDENT = 4

# The issue a line names: the keyword at the start of the line, the way a
# lane writes it, and the number it carries.
ISSUE_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(closes|fixes|resolves|refs)\b[ \t]*:?[ \t]*#(\d+)",
    re.IGNORECASE | re.MULTILINE)

# An ADR: four digits and a slug, in the directory the repositories that
# keep ADRs use. The README and the template beside them carry no number.
ADR_RE = re.compile(r"^docs/adr/(\d{4})-[^/]*\.md$")


@dataclass(frozen=True)
class ChangedFile:
    """One path the change touches, and what the check needs.

    `status` is the diff's, `old_path` where the path stood at the merge
    base, `content` the bytes at the head, `base_content` those at the
    fork point, `text` the attribute.
    """

    path: str
    status: str
    old_path: str = ""
    content: bytes | None = None
    base_content: bytes | None = None
    text: str = "unspecified"


@dataclass(frozen=True)
class Problem:
    check: str
    detail: str

    def __str__(self) -> str:
        return f"{self.check}: {self.detail}"


class ReadError(Exception):
    """A read failed, so the answer is unknown.

    Both tools fail closed on it: `pr-ready` refuses to promote, and
    `merge-check` ends the run with `ERR`.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


# ----- the judgement -------------------------------------------------------

def _scan(body: str) -> tuple[list[str], list[str], list[bool]]:
    """The body's lines, the same lines with code blanked, and which are code.

    Code is blanked and the lines stay, so a line number stays where it
    was in the body and a finding can be pointed at.
    """
    raw = body.split("\n")
    visible: list[str] = []
    code: list[bool] = []
    in_fence = False
    opener = ""
    in_block = False
    list_indent = 0
    after_blank = True
    for line in raw:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if in_fence:
            code.append(True)
            visible.append("")
            if stripped and set(stripped) == {opener[0]} \
                    and len(stripped) >= len(opener):
                in_fence = False
            after_blank = not stripped
            continue
        fence = FENCE_RE.match(line)
        if fence:
            in_fence = True
            opener = fence.group(1)
            code.append(True)
            visible.append("")
            after_blank = not stripped
            continue
        if in_block:
            if not stripped or indent >= list_indent + CODE_INDENT:
                code.append(True)
                visible.append("")
                after_blank = not stripped
                continue
            in_block = False
        item = LIST_RE.match(line) if indent < CODE_INDENT else None
        if item is not None:
            list_indent = (len(item.group(1)) + len(item.group(2))
                           + len(item.group(3)))
        elif stripped and indent < list_indent:
            list_indent = 0
        if stripped and indent >= list_indent + CODE_INDENT and after_blank:
            in_block = True
            code.append(True)
            visible.append("")
            after_blank = not stripped
            continue
        code.append(False)
        visible.append(CODE_SPAN_RE.sub(
            lambda m: " " * len(m.group(0)), line))
        after_blank = not stripped
    return raw, visible, code


def _headings(visible: list[str], code: list[bool]) -> list[tuple[int, int, str]]:
    headings = []
    for index, line in enumerate(visible):
        if code[index]:
            continue
        match = HEADING_RE.match(line)
        if not match:
            continue
        headings.append((index, len(match.group(1)), line.strip()))
    return headings


def _empty_headings(raw: list[str], visible: list[str],
                    code: list[bool]) -> list[tuple[int, str]]:
    """The headings with nothing under them, and their line and text.

    A section ends at the next heading of the same or a higher level, so a
    heading over a subheading holds that text. Blank lines leave it empty.
    """
    headings = _headings(visible, code)
    empty = []
    for position, (index, level, text) in enumerate(headings):
        end = len(raw)
        for later, later_level, _ in headings[position + 1:]:
            if later_level <= level:
                end = later
                break
        if all(not line.strip() for line in raw[index + 1:end]):
            empty.append((index + 1, text))
    return empty


def marker_problems(body: str) -> list[Problem]:
    """The stale markers a body still carries, and its empty headings.

    Text inside a code span or a fence is an example of a marker, and an
    example passes.
    """
    raw, visible, code = _scan(body)
    problems = []
    for index, line in enumerate(visible):
        for name, pattern in MARKER_PATTERNS:
            if pattern.search(line):
                problems.append(Problem(
                    "body",
                    f"PR body line {index + 1} carries the stale marker "
                    f"'{name}'"))
                break
    for number, text in _empty_headings(raw, visible, code):
        problems.append(Problem(
            "body",
            f"PR body line {number} is the heading '{text}' with nothing "
            "under it"))
    return problems


def issue_numbers(text: str) -> list[tuple[int, int]]:
    """The issues a text names, with the line each is named on."""
    found = []
    for match in ISSUE_RE.finditer(text):
        found.append((int(match.group(2)),
                      text.count("\n", 0, match.start()) + 1))
    return found


def issue_problems(body: str, commit_message: str) -> list[Problem]:
    """The body names an issue the head commit leaves out.

    A lane's commit names its issue in its last line, and a body left
    over from another brief names another. A commit naming no issue
    passes: nothing to compare.
    """
    _raw, visible, _code = _scan(body)
    commit_set = {number for number, _ in issue_numbers(commit_message)}
    if not commit_set:
        return []
    extra = [(number, line) for number, line in issue_numbers("\n".join(visible))
             if number not in commit_set]
    if not extra:
        return []
    number, line = extra[0]
    return [Problem(
        "body",
        f"PR body line {line} names #{number}, which the head commit does "
        "not name")]


def _touched(status: str) -> bool:
    """Whether a status means the file's content was added or changed.

    A rename whose content is unchanged (R100) leaves the file's ending
    as it was: the bytes at the head are the bytes that were there
    before.
    """
    if status[:1] in ("R", "C"):
        return status[1:].strip() != "100"
    return status[:1] in ("A", "M")


def newline_problems(files: list[ChangedFile]) -> list[Problem]:
    """The text files the change leaves without a final newline.

    Only a missing newline the change introduced is refused: an added file
    or a changed file whose earlier version ended in a newline.
    """
    problems = []
    for entry in files:
        if entry.text == "unset":
            continue
        if not _touched(entry.status):
            continue
        content = entry.content
        if not content:
            continue
        if b"\x00" in content:
            continue
        if content.endswith(b"\n"):
            continue
        if entry.base_content and not entry.base_content.endswith(b"\n"):
            # The earlier version already lacked the newline.
            continue
        problems.append(Problem(
            "newline",
            f"{entry.path} has no final newline; end the file with one, or "
            "mark it as not text in .gitattributes"))
    return problems


def adr_problems(added: list[str], base_files: list[str],
                 open_pr_files: dict[int, list[str]],
                 pr: int) -> list[Problem]:
    """The ADRs the change adds that the base or another branch already has.

    `base_files` are the paths at the base, and `open_pr_files` the paths
    each other open pull request adds. The lower-numbered pull request
    keeps the number.
    """
    base_numbers: dict[str, str] = {}
    for path in base_files:
        match = ADR_RE.match(path)
        if match:
            base_numbers.setdefault(match.group(1), path)
    open_entries: dict[str, list[tuple[int, str]]] = {}
    for number, paths in open_pr_files.items():
        for path in paths:
            match = ADR_RE.match(path)
            if match:
                open_entries.setdefault(match.group(1), []).append((number, path))
    problems = []
    for path in added:
        match = ADR_RE.match(path)
        if not match:
            continue
        number = match.group(1)
        if number in base_numbers:
            problems.append(Problem(
                "adr",
                f"{path} collides with {base_numbers[number]}, which the "
                "base already has"))
            continue
        for other_pr, other_path in open_entries.get(number, []):
            if other_path == path:
                continue
            if other_pr > pr:
                continue
            problems.append(Problem(
                "adr",
                f"{path} collides with {other_path}, which pull request "
                f"#{other_pr} adds"))
            break
    return problems


# ----- the reads ------------------------------------------------------------

def _decode(data: bytes) -> str:
    """Text read from git, with a byte that is no UTF-8 kept as itself."""
    return data.decode("utf-8", "surrogateescape")


def _run(cmd: list[str], what: str, stdin: bytes | None = None) -> bytes:
    """Run one command and return its stdout, or say why it failed."""
    proc = subprocess.run(cmd, capture_output=True, input=stdin)
    if proc.returncode != 0:
        detail = _decode(proc.stderr or proc.stdout or b"").strip().splitlines()
        reason = detail[0] if detail else f"exited {proc.returncode}"
        raise ReadError(f"{what} failed: {reason}")
    return proc.stdout


def _git_bytes(worktree: str, *args: str) -> bytes:
    """Run one git command in the checkout and return its stdout."""
    return _run(["git", "-C", worktree, *args], f"git {' '.join(args)}")


def _git(worktree: str, *args: str) -> str:
    """Run one git command in the checkout and return its stdout as text."""
    return _decode(_git_bytes(worktree, *args))


def _gh_json(args: list[str]) -> object:
    """Run one gh command and parse its stdout as JSON."""
    out = _run(["gh", *args], f"gh {' '.join(args[:2])}")
    try:
        return json.loads(_decode(out))
    except json.JSONDecodeError as exc:
        raise ReadError(f"gh {' '.join(args[:2])} did not return JSON: {exc}")


def read_commit_message(worktree: str, head: str) -> str:
    """The head commit's message."""
    return _git(worktree, "log", "-1", "--format=%B", head)


def merge_base(worktree: str, base: str, head: str) -> str:
    """The commit the branch forked from."""
    out = _git(worktree, "merge-base", base, head).strip()
    if not out:
        raise ReadError(f"git merge-base {base} {head} found no common "
                        "ancestor")
    return out


def _diff(worktree: str, fork: str, head: str) -> list[ChangedFile]:
    """The paths the change adds, changes, renames or deletes.

    The status comes from the diff against the fork point, and a rename
    is reported as one: a renumbering adds no file.
    """
    out = _git(worktree, "diff", "--name-status", "-M", "-z", fork, head)
    fields = [field for field in out.split("\0") if field]
    changed: list[ChangedFile] = []
    index = 0
    while index < len(fields):
        status = fields[index]
        index += 1
        old_path = ""
        if status[:1] in ("R", "C"):
            # The old path and the new one: the new one is the file at
            # the head.
            if index + 1 >= len(fields):
                break
            old_path = fields[index]
            index += 1
            path = fields[index]
            index += 1
        else:
            if index >= len(fields):
                break
            path = fields[index]
            index += 1
            # A path the change did not add stood at the fork point
            # under the name it has now.
            if status[:1] != "A":
                old_path = path
        changed.append(ChangedFile(path=path, status=status, old_path=old_path))
    return changed


def read_contents(worktree: str, head: str,
                  paths: list[str]) -> dict[str, bytes]:
    """The content at the head of the paths that carry one.

    A deleted path, a symlink and a submodule are left out: each of them
    is no text file.
    """
    if not paths:
        return {}
    entries = {}
    for record in _git(worktree, "ls-tree", "-r", "-z", head).split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        fields = meta.split()
        if len(fields) < 3:
            continue
        entries[path] = (fields[0], fields[1], fields[2])
    contents = {}
    for path in paths:
        entry = entries.get(path)
        if entry is None:
            continue
        mode, kind, sha = entry
        if kind != "blob" or mode == "120000":
            continue
        contents[path] = _git_bytes(worktree, "cat-file", "blob", sha)
    return contents


def read_attributes(worktree: str, paths: list[str],
                   source: str) -> dict[str, str]:
    """The `text` attribute of each path, as `git check-attr` reports it.

    The attributes are read at `source`: a checkout away from the head
    would read a `.gitattributes` the change never carried.
    """
    if not paths:
        return {}
    out = _run(["git", "-C", worktree, "check-attr", "-z", "--source",
                source, "--stdin", "text"], "git check-attr",
               stdin="".join(path + "\0" for path in paths).encode(
                   "utf-8", "surrogateescape"))
    fields = [field for field in out.split(b"\0") if field]
    values = {}
    for index in range(0, len(fields) - 2, 3):
        if _decode(fields[index + 1]) != "text":
            continue
        values[_decode(fields[index])] = _decode(fields[index + 2])
    return values


def read_base_files(worktree: str, base: str) -> list[str]:
    """The paths the base carries."""
    out = _git(worktree, "ls-tree", "-r", "--name-only", "-z", base)
    return [path for path in out.split("\0") if path]


def read_files(worktree: str, base: str, head: str) -> list[ChangedFile]:
    """The paths the change touches, with what the newline check needs.

    The content at the head and at the fork point, and the `text`
    attribute of each path, come with the status the diff gives.
    """
    fork = merge_base(worktree, base, head)
    changed = _diff(worktree, fork, head)
    paths = [entry.path for entry in changed]
    at_head = read_contents(worktree, head, paths)
    at_fork = read_contents(worktree, fork,
                            [entry.old_path for entry in changed
                             if entry.old_path])
    attributes = read_attributes(worktree, paths, head)
    return [replace(entry,
                    content=at_head.get(entry.path),
                    base_content=at_fork.get(entry.old_path),
                    text=attributes.get(entry.path, "unspecified"))
            for entry in changed]


def _pages(payload: object) -> list[dict]:
    """The entries of a paginated listing, whichever way it came back."""
    pages = payload if isinstance(payload, list) else [payload]
    flat: list[dict] = []
    for page in pages:
        if isinstance(page, list):
            flat += [entry for entry in page if isinstance(entry, dict)]
        elif isinstance(page, dict):
            flat.append(page)
    return flat


def read_open_prs(repo: str) -> list[int]:
    """The numbers of the repository's open pull requests."""
    payload = _gh_json(["api", f"repos/{repo}/pulls?state=open&per_page=100",
                        "--paginate", "--slurp"])
    numbers = []
    for entry in _pages(payload):
        number = entry.get("number")
        if isinstance(number, int):
            numbers.append(number)
    return numbers


def read_pr_added_files(repo: str, number: int) -> list[str]:
    """The paths a pull request adds.

    A file it renames or changes is no addition, so it cannot collide.
    """
    payload = _gh_json(["api", f"repos/{repo}/pulls/{number}/files"
                        "?per_page=100", "--paginate", "--slurp"])
    added = []
    for entry in _pages(payload):
        if entry.get("status") != "added":
            continue
        filename = entry.get("filename")
        if isinstance(filename, str) and filename:
            added.append(filename)
    return added


def collect(*, repo: str, pr: int, worktree: str, head: str, base: str,
            body: str) -> list[Problem]:
    """Read what the change needs and judge it.

    The body is the caller's: `pr-ready` and `merge-check` each fetch it
    as part of their own reads, and a body that could not be fetched is
    refused there.
    """
    problems = []
    message = read_commit_message(worktree, head)
    problems += marker_problems(body)
    problems += issue_problems(body, message)
    files = read_files(worktree, base, head)
    problems += newline_problems(files)
    added = [entry.path for entry in files if entry.status[:1] == "A"]
    adrs = [path for path in added if ADR_RE.match(path)]
    if adrs:
        # The listing is only needed when the change adds an ADR, so a
        # repository that keeps none never pays for it.
        open_files = {}
        for number in read_open_prs(repo):
            # The open pull requests whose number this one must yield to:
            # a lower-numbered one keeps it, and the pull request itself
            # is no other branch.
            if number >= pr:
                continue
            open_files[number] = read_pr_added_files(repo, number)
        problems += adr_problems(adrs, read_base_files(worktree, base),
                                 open_files, pr)
    return problems


def _emit(text: str) -> None:
    """Write one line, keeping a byte that is no UTF-8 as itself."""
    sys.stdout.buffer.write(text.encode("utf-8", "surrogateescape") + b"\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check", help="check a pull request's change")
    check.add_argument("--repo", required=True, help="owner/name")
    check.add_argument("--pr", required=True, type=int)
    check.add_argument("--worktree", required=True,
                       help="the checkout to read")
    check.add_argument("--head", required=True, help="the head to read")
    check.add_argument("--base", default="origin/main",
                       help="the base to compare against")
    check.add_argument("--body-file", required=True,
                       help="the file carrying the pull request's body")
    args = parser.parse_args(argv)
    try:
        body = Path(args.body_file).read_text(encoding="utf-8",
                                              errors="replace")
    except OSError as exc:
        print(f"could not read the pull request's body: {exc}",
              file=sys.stderr)
        return 2
    try:
        problems = collect(repo=args.repo, pr=args.pr,
                           worktree=args.worktree, head=args.head,
                           base=args.base, body=body)
    except ReadError as exc:
        print(exc.detail, file=sys.stderr)
        return 2
    except Exception:
        # A crash says nothing about the change: the caller has to hear
        # about it, because an empty answer is no pass.
        print("the change hygiene check failed:", file=sys.stderr)
        traceback.print_exc()
        return 2
    for problem in problems:
        _emit(str(problem))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Pin that clarify-prose and condense-prose agree on the prose a check
requires.

The corpus under `tests/fixtures/clarify-prose` holds every fixture twice:
the prose the condense pass left, and the prose a clarification made of it.
The clarified form is a fixed point -- the condense finder finds nothing to
cut and the checker finds nothing to change -- and the condensed form is what
the checker is there to report.

The protected pair is the case condense gets wrong: the clarification is what
pushes the block over the size limit. A finder that skips the protected class
cuts a sentence a check required. A sentence is protected by its shape, so
the prose carries no marker.

The classes live in one file, `skills/clarify-prose/references/protected.toml`,
and both skills read it. A second copy of that list would drift, and the
drift would show as a cut clarification.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "clarify-prose"
FIND_PROSE = REPO_ROOT / "skills" / "condense-prose" / "find_prose.py"
FIND_UNCLEAR = REPO_ROOT / "skills" / "clarify-prose" / "find_unclear.py"
PROTECTED = REPO_ROOT / "skills" / "clarify-prose" / "references" / "protected.toml"
CHECKS = REPO_ROOT / "skills" / "clarify-prose" / "references" / "checks.md"
SKILL = REPO_ROOT / "skills" / "clarify-prose" / "SKILL.md"
CONDENSE_SKILL = REPO_ROOT / "skills" / "condense-prose" / "SKILL.md"

# Every fixture, the prose the condense pass left and the prose a
# clarification made of it.
PAIRS = [
    ("pr-body", "pr-body.condensed.txt", "pr-body.clarified.md"),
    ("pr-notes", "pr-notes.condensed.txt", "pr-notes.clarified.md"),
    ("readme", "readme.condensed.txt", "readme.clarified.md"),
    ("skill", "skill.condensed.txt", "skill.clarified.md"),
    ("comments", "comments.condensed.py", "comments.clarified.py"),
    ("protected", "protected.condensed.txt", "protected.clarified.md"),
]

# A marker comment. The prose carries none: a sentence is protected by its
# shape, and a marker in a PR body or a code comment is tooling markup a
# reader never asked for.
MARKER = re.compile(r"<!--.*?-->", re.DOTALL)

# A module-level holder, so a helper can report without threading a list
# through every call.
failures_holder: list[str] = []


def fail(msg: str, detail: str = "") -> None:
    failures_holder.append(f"{msg}: {detail}" if detail else msg)


def run_find_prose(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(FIND_PROSE), "--json", *args],
        capture_output=True, text=True, check=False,
    )


def run_find_unclear(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(FIND_UNCLEAR), "--json", *args],
        capture_output=True, text=True, check=False,
    )


def blocks_for(proc: subprocess.CompletedProcess) -> list[dict]:
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"non-JSON output from find_prose.py: "
                             f"{proc.stdout[:200]!r} (stderr={proc.stderr!r})") from exc


def findings_for(proc: subprocess.CompletedProcess) -> list[dict]:
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"non-JSON output from find_unclear.py: "
                             f"{proc.stdout[:200]!r} (stderr={proc.stderr!r})") from exc


def classes() -> list[dict]:
    with PROTECTED.open("rb") as fh:
        return tomllib.load(fh)["class"]


def ceiling() -> float:
    with PROTECTED.open("rb") as fh:
        return float(tomllib.load(fh)["ceiling"])


def prose_words(path: Path) -> int:
    """The words of a file, without the markers. A marker is metadata."""
    return len(MARKER.sub(" ", path.read_text()).split())


# The corpus is copied out of the tree before the finders read it: a file
# under `tests/` is judged on nothing but its size, and the protected pair is
# there to be judged on its size.
def corpus_copy(tmp: str) -> Path:
    corpus = Path(tmp) / "corpus"
    shutil.copytree(FIXTURES, corpus)
    return corpus


def test_the_clarified_fixtures_are_a_fixed_point() -> None:
    """The condense finder finds nothing to cut and the checker finds
    nothing to change in the prose a clarification made."""
    with tempfile.TemporaryDirectory() as tmp:
        corpus = corpus_copy(tmp)
        proc = run_find_prose(str(corpus))
        assert proc.returncode == 0, proc.stderr
        blocks = blocks_for(proc)
        if blocks:
            fail("the clarified fixtures are not a fixed point of condense",
                 repr([(b["path"], b["findings"]) for b in blocks]))
        for name, _, clarified in PAIRS:
            proc = run_find_unclear(str(corpus / clarified))
            assert proc.returncode == 0, proc.stderr
            findings = findings_for(proc)
            if findings:
                fail(f"the clarified {name} fixture is not a fixed point of "
                     "the checker", repr(findings))


def test_the_condensed_fixtures_are_reported() -> None:
    """The checker reports the prose a clarification is there to make."""
    for name, condensed, _ in PAIRS:
        proc = run_find_unclear(str(FIXTURES / condensed))
        assert proc.returncode == 0, proc.stderr
        findings = findings_for(proc)
        if not findings:
            fail(f"the checker reports nothing in the condensed {name} "
                 "fixture", "")


def test_the_checker_finds_each_kind() -> None:
    """Each of the four checks the checker runs reports its own kind."""
    text = (
        "The gate reports the last line of the output of the run and the "
        "reviewer reads that line before the PR leaves the draft state, "
        "because a gate nobody reads is a gate nobody trusts.\n"
        "The state of the pull request is read by the reviewer.\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "prose.md"
        path.write_text(text)
        proc = run_find_unclear(str(path))
        assert proc.returncode == 0, proc.stderr
        kinds = {item["finding"] for item in findings_for(proc)}
    for kind in ("long-sentence", "two-instructions", "passive-voice",
                 "unexpanded-abbreviation"):
        if kind not in kinds:
            fail("the checker does not report " + kind, repr(sorted(kinds)))


def test_condense_leaves_a_required_addition_alone() -> None:
    """The protected pair: the addition a check required is what pushes the
    block over the size limit. A finder that skips the protected class cuts
    it."""
    source = (FIXTURES / "protected.clarified.md").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "protected.md"
        target.write_text(source)
        proc = run_find_prose(str(target))
        assert proc.returncode == 0, proc.stderr
        blocks = blocks_for(proc)
        if blocks:
            fail("condense reports a sentence a check required",
                 repr([(b["path"], b["findings"]) for b in blocks]))

    # The block is over the limit on its own. Without the shape the finder
    # reads, it would be oversize, and the test above would prove nothing.
    block = source.split("\n\n", 1)[-1]
    words = len(block.split())
    if words <= 40:
        fail("the protected fixture is under the size limit, so the "
             "protection is not what holds it", f"{words} words")


def test_the_growth_stays_within_the_ceiling() -> None:
    """A clarification grows the prose, and the growth stays under the
    ceiling the two skills read from one file."""
    limit = ceiling()
    for name, condensed, clarified in PAIRS:
        before = prose_words(FIXTURES / condensed)
        after = prose_words(FIXTURES / clarified)
        growth = (after - before) / before
        if growth > limit:
            fail(f"the {name} fixture grows past the ceiling",
                 f"{growth:.3f} > {limit}")


def test_both_skills_read_one_list() -> None:
    """The classes live in one file, each with a shape, and the prose
    carries no marker."""
    for entry in classes():
        if not entry.get("shape"):
            fail("a class carries no shape", entry.get("id", "?"))
    for path in sorted(FIXTURES.iterdir()):
        if MARKER.search(path.read_text()):
            fail("the fixture carries a marker", path.name)


def test_condenses_skill_points_at_the_shared_list() -> None:
    """condense-prose's skill says where the protected class lives, and keeps
    no second copy of it."""
    text = CONDENSE_SKILL.read_text()
    if "protected.toml" not in text:
        fail("condense-prose's skill does not name the file the protected "
             "class lives in", "")
    for entry in classes():
        if entry["id"] in text:
            fail("condense-prose's skill keeps its own copy of the "
                 "protected class", entry["id"])


def test_every_check_cites_a_clause() -> None:
    """Every check names the clause it comes from, what a violation looks
    like, and the fix."""
    text = CHECKS.read_text()
    sections = re.split(r"^### ", text, flags=re.M)[1:]
    assert sections, "the checks file holds no check"
    ids = set()
    for section in sections:
        heading = section.splitlines()[0]
        cid = heading.split(" ")[0]
        ids.add(cid)
        for label in ("Clause:", "Violation:", "Fix:"):
            if label not in section:
                fail(f"check {cid} has no {label.rstrip(':').lower()}",
                     heading)
    for entry in classes():
        if entry["check"] not in ids:
            fail("a class names a check the checks file does not hold",
                 f"{entry['id']} -> {entry['check']}")


def test_the_skill_asks_for_the_report() -> None:
    """The report pairs every changed sentence with its original and its word
    count, and names the check that required the change."""
    text = SKILL.read_text()
    for phrase in ("the sentence before and the", "words:", "check:"):
        if phrase not in text:
            fail("the skill does not ask for " + phrase, "")


def main() -> int:
    global failures_holder
    failures_holder = []
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except AssertionError as exc:
                failures_holder.append(f"{name}: {exc}")
                print(f"FAIL {name}: {exc}")
    if failures_holder:
        print(f"\n{len(failures_holder)} failure(s)")
        for f in failures_holder:
            print(f" - {f}")
        return 1
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

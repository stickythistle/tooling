"""The review-loop pipeline over a data directory the operator names.

Findings are keyed by GitHub id and fetched through the pipeline's own
GraphQL query; the existing fetchers hold less than labelling needs.
"""
from __future__ import annotations

import collections
import concurrent.futures as cf
import json
import os
import re
import statistics
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

from review_threads import ThreadFetchError, dig, gh_json as _threads_gh_json

PRS = "prs.jsonl"
FINDINGS = "findings.jsonl"
LESSONS = "lessons.jsonl"
CHECKS = "checks.json"
STATE = "state.json"

# GitHub's maximum page size, for both the PR list and the threads.
PAGE = 100

# The four page sizes of the query, named: the node budget is their
# product, and the truncation report reads the caps. 20 x 100 x 60 is
# 120,000 possible nodes, under GitHub's 500,000 limit.
PR_PAGE = 20
THREAD_PAGE = 100
COMMENT_PAGE = 60
REVIEW_PAGE = 60

PR_QUERY = (
    "query($owner:String!,$name:String!,$cursor:String){\n"
    "  repository(owner:$owner,name:$name){\n"
    f"    pullRequests(states:[MERGED,CLOSED],first:{PR_PAGE},"
    "after:$cursor,"
    "orderBy:{field:UPDATED_AT,direction:DESC}){\n"
    "      pageInfo{hasNextPage endCursor}\n"
    "      nodes{number databaseId title state createdAt mergedAt closedAt"
    " updatedAt additions deletions\n"
    "        author{login}\n"
    f"        reviewThreads(first:{THREAD_PAGE}){{nodes{{\n"
    "          isResolved isOutdated path line originalLine\n"
    f"          comments(first:{COMMENT_PAGE}){{nodes{{databaseId"
    " author{login} body"
    " createdAt diffHunk\n"
    "            pullRequestReview{state}}}}}\n"
    f"        reviews(first:{REVIEW_PAGE}){{nodes{{databaseId"
    " author{login} state"
    " submittedAt body}}}}}}")


class LoopError(Exception):
    """A command could not run. `detail` says what was lost."""


# ----- fetch ---------------------------------------------------------------

def gh_json(args: list[str]) -> object:
    """One `gh api` call, parsed, through the fetch `lib/review_threads`
    already owns; its refusal is re-raised as this pipeline's error."""
    try:
        return _threads_gh_json(args)
    except ThreadFetchError as exc:
        raise LoopError(str(exc)) from exc


def _pr_pages(repo: str, on_page) -> None:
    """Walk the closed pull requests of one repository, newest update
    first, handing each page to `on_page`.

    GraphQL answers a failed query with HTTP 200 and an `errors` list,
    so a broken query would otherwise read as no pull requests.
    """
    owner, _, name = repo.partition("/")
    if not owner or not name:
        raise LoopError(f"the repository {repo!r} is not owner/name")
    cursor = None
    for _page in range(PAGE):
        args = ["api", "graphql", "-f", f"query={PR_QUERY}",
                "-F", f"owner={owner}", "-F", f"name={name}"]
        if cursor is not None:
            args += ["-F", f"cursor={cursor}"]
        payload = gh_json(args)
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if isinstance(errors, list) and errors:
            message = (errors[0].get("message")
                       if isinstance(errors[0], dict) else "")
            raise LoopError(f"{repo}: {message or 'the query failed'}")
        prs = dig(payload, "data", "repository", "pullRequests")
        if not isinstance(prs, dict) or not isinstance(prs.get("nodes"),
                                                       list):
            raise LoopError(f"{repo}: no pull requests in the response")
        stop = on_page(prs["nodes"])
        info = prs.get("pageInfo")
        if not isinstance(info, dict):
            raise LoopError(f"{repo}: the page carried no pageInfo")
        if stop or not info.get("hasNextPage"):
            return
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise LoopError(f"{repo}: the next page came with no cursor")
    raise LoopError(f"{repo}: pagination never ended")


def _read_jsonl(path: Path) -> list[dict]:
    """Every well-formed object in a JSONL file; a truncated last line
    from a killed write loses only itself."""
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _append_jsonl(path: Path, rows: list[dict]) -> None:
    """Append lines, each its own record; a half-written last line
    gets its newline back first so the next record stays apart."""
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = ""
    if path.exists() and path.stat().st_size:
        with path.open("rb") as probe:
            probe.seek(-1, 2)
            if probe.read(1) != b"\n":
                prefix = "\n"
    with path.open("a") as fh:
        if prefix:
            fh.write(prefix)
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _pr_key(pr: dict) -> tuple:
    return (str(pr.get("repo", "")), str(pr.get("number", "")))


def cmd_fetch(data: Path, repo: str) -> int:
    """Record the pull requests closed since the last run of `fetch`.

    The walk stops at the horizon, which advances past stored pull
    requests alone. A known number whose `updatedAt` moved is rewritten
    with what this page returned.
    """
    # Newest-update-first: closing updates a pull request, and anything
    # closed later was updated later too; the order makes the stop
    # sound, and with no limit the walk reaches every closed pull
    # request.
    prs_path = data / PRS
    stored = {_pr_key(r): r for r in _read_jsonl(prs_path)}
    order = [_pr_key(r) for r in _read_jsonl(prs_path)]
    state = {}
    if (data / STATE).exists():
        try:
            loaded = json.loads((data / STATE).read_text())
            state = loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            state = {}
    since = str(state.get(repo, ""))
    horizon = since
    added = replaced = 0
    thread_cap, comment_cap, review_cap = (THREAD_PAGE, COMMENT_PAGE,
                                           REVIEW_PAGE)
    truncated: list[str] = []

    def on_page(nodes: list) -> bool:
        nonlocal horizon, added, replaced
        stop = False
        for node in nodes:
            if not isinstance(node, dict):
                continue
            updated = str(node.get("updatedAt") or "")
            if since and updated and updated <= since:
                # Past the horizon: this pull request is settled, and
                # so is everything behind it in the walk's order.
                stop = True
                continue
            key = _pr_key({"repo": repo, "number": node.get("number")})
            record = dict(node)
            record["repo"] = repo
            # A connection that returned exactly its `first:` cap may
            # hold more than it returned; the count is what the proof
            # of concept counted, so it stays.
            threads = (record.get("reviewThreads") or {}).get("nodes") \
                or []
            if any(len((t.get("comments") or {}).get("nodes") or [])
                   >= comment_cap for t in threads
                   if isinstance(t, dict)) \
                    or len(threads) >= thread_cap \
                    or len((record.get("reviews") or {}).get("nodes")
                           or []) >= review_cap:
                truncated.append(str(node.get("number")))
            if key in stored:
                if updated > str(stored[key].get("updatedAt") or ""):
                    stored[key] = record
                    replaced += 1
                continue
            stored[key] = record
            order.append(key)
            added += 1
            closed = str(node.get("closedAt") or "")
            if closed and closed > horizon:
                horizon = closed
        return stop

    _pr_pages(repo, on_page)
    # Written beside the corpus and moved over it, so a run killed
    # before the move leaves the previous corpus and its horizon
    # standing and the next run fetches what it lost.
    tmp_path = prs_path.with_name(prs_path.name + ".tmp")
    with tmp_path.open("w") as fh:
        for key in order:
            fh.write(json.dumps(stored[key], sort_keys=True) + "\n")
    os.replace(tmp_path, prs_path)
    state[repo] = horizon
    (data / STATE).write_text(json.dumps(state, sort_keys=True, indent=1)
                              + "\n")
    print(f"review-loops fetch: {repo} -> {prs_path} "
          f"({added} new, {replaced} refreshed, "
          f"horizon {horizon or 'none'})")
    if truncated:
        print(f"review-loops fetch: possibly truncated (a connection "
              f"returned its page cap): {', '.join(truncated)}")
    return 0


# ----- findings ------------------------------------------------------------

# The words a reply that fixed the finding carries. Quoting a commit
# sha alone says where a change lives, and a pushback that cites one
# stays a pushback.
FIXED = re.compile(
    r"\b(fixed|done|addressed|applied|changed|updated|removed|added|now)\b",
    re.I)
PUSHBACK = re.compile(
    r"\b(won't|will not|disagree|intentional|by design|not changing|"
    r"keeping|out of scope|declin\w*|leave (?:it|as)|pre-existing|"
    r"follow-?up)\b", re.I)


def outcome(thread: dict, pr_author: str) -> str:
    """What the implementer did with a finding.

    Pushback beats fixed: "keeping it, see 4f2a91b" is a refusal
    quoting a commit. Outdated beats resolved: the line moved.
    """
    if not isinstance(thread, dict):
        return "open"
    comments = thread.get("comments")
    nodes = (comments.get("nodes")
             if isinstance(comments, dict) else None) or []
    replies = " ".join(
        str(c.get("body") or "")
        for c in nodes[1:]
        if isinstance(c, dict)
        and ((c.get("author") or {}).get("login") == pr_author))
    if PUSHBACK.search(replies):
        return "pushback"
    if thread.get("isOutdated") or FIXED.search(replies):
        return "fixed"
    if thread.get("isResolved"):
        return "resolved"
    return "open"


def _login(node: dict | None) -> str:
    user = node.get("author") if isinstance(node, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) and login else ""


def build_findings(prs: list[dict]) -> tuple[list[dict], list[str]]:
    """The finding records keyed by their GitHub ids, and the records
    skipped for lacking one: two id-less records would key alike and
    the resume would skip the second.
    """
    rows: list[dict] = []
    errors: list[str] = []
    for pr in prs:
        repo = str(pr.get("repo", ""))
        number = str(pr.get("number", ""))
        author = _login(pr)
        base = {
            "repo": repo, "pr": number,
            "title": str(pr.get("title") or ""),
            "pr_author": author,
            "state": str(pr.get("state") or ""),
            "merged_at": str(pr.get("mergedAt") or ""),
        }
        threads = pr.get("reviewThreads")
        for thread in ((threads.get("nodes")
                        if isinstance(threads, dict) else None) or []):
            if not isinstance(thread, dict):
                continue
            comments = thread.get("comments")
            nodes = (comments.get("nodes")
                     if isinstance(comments, dict) else None) or []
            first = next((c for c in nodes if isinstance(c, dict)), None)
            if first is None:
                continue
            if _login(first) == author or not _login(first):
                continue
            if not first.get("databaseId"):
                errors.append(f"{repo}#{number}: a thread's first "
                              f"comment carried no id")
                continue
            rows.append(dict(base, **{
                "kind": "inline",
                "id": str(first.get("databaseId")),
                "key": f"{repo}#{number}:inline:"
                       f"{first.get('databaseId')}",
                "reviewer": _login(first),
                "path": str(thread.get("path") or ""),
                "created_at": str(first.get("createdAt") or ""),
                "body": str(first.get("body") or ""),
                "hunk": str(first.get("diffHunk") or "")[-600:],
                "review_state": str(
                    ((first.get("pullRequestReview") or {})
                     .get("state") or "")),
                "replies": [
                    {"who": _login(c), "body": str(c.get("body") or "")[:1500]}
                    for c in nodes[1:] if isinstance(c, dict)],
                "resolved": bool(thread.get("isResolved")),
                "outcome": outcome(thread, author),
            }))
        reviews = pr.get("reviews")
        for review in ((reviews.get("nodes")
                        if isinstance(reviews, dict) else None) or []):
            if not isinstance(review, dict):
                continue
            body = str(review.get("body") or "")
            if len(body.strip()) < 120:
                continue
            who = _login(review)
            if not who or who == author:
                continue
            if not review.get("databaseId"):
                errors.append(f"{repo}#{number}: a review carried no id")
                continue
            rows.append(dict(base, **{
                "kind": "review-body",
                "id": str(review.get("databaseId")),
                "key": f"{repo}#{number}:review-body:"
                       f"{review.get('databaseId')}",
                "reviewer": who,
                "path": "",
                "created_at": str(review.get("submittedAt") or ""),
                "body": body,
                "hunk": "",
                "review_state": str(review.get("state") or ""),
                "replies": [],
                "resolved": False,
                "outcome": "",
            }))
    return rows, errors


def cmd_findings(data: Path) -> int:
    """Rebuild findings.jsonl from the fetched pull requests.

    The file is rewritten as a function of prs.jsonl; the id key keeps
    every label usable across a rebuild.
    """
    prs = _read_jsonl(data / PRS)
    rows, errors = build_findings(prs)
    path = data / FINDINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    print(f"review-loops findings: {len(rows)} findings -> {path}")
    for error in errors:
        print(f"review-loops findings: skipped: {error}", file=sys.stderr)
    return 0


# ----- label ---------------------------------------------------------------

CATEGORIES = [
    "correctness", "edge-cases", "concurrency", "error-handling",
    "security", "data-migration", "tests-missing", "tests-weak",
    "ci-gates", "docs-drift", "prose-style", "scope", "duplication",
    "architecture", "config-infra", "naming", "process", "other",
]

LABEL_SYSTEM = (
    "You read one code-review finding from a pull request and extract "
    "the reusable review lessons in it.\n"
    'Reply with JSON only: {"lessons":[{"category":C,"severity":S,'
    '"rule":R,"evidence":E}]}\n'
    f"- category: one of {CATEGORIES}\n"
    '- severity: "blocker" (merge would ship a bug or break something), '
    '"should" (real defect, not breaking), "nit"\n'
    "- rule: one imperative sentence a reviewer could check in ANY repo, "
    "general, not about this PR's names. Example: \"A retry of a "
    "non-idempotent write must carry an idempotency key.\"\n"
    "- evidence: under 20 words, what this PR got wrong.\n"
    'Return {"lessons":[]} for approvals, praise, summaries with no '
    "defect, status updates, or replies.\n"
    "A review listing several findings yields several lessons. Use "
    '"process" only for workflow rules (identity, squashing, PR '
    "description, linking issues).")


def label_prompt(finding: dict) -> str:
    """What the model reads for one finding."""
    text = (f"Repo {finding['repo']} PR #{finding['pr']}: "
            f"{finding['title']}\n"
            f"Reviewer {finding['reviewer']} "
            f"({finding.get('review_state')})")
    if finding.get("kind") == "inline":
        text += (f"\nFile {finding['path']}\nDiff context:\n"
                 f"{finding['hunk']}\n\nComment:\n"
                 f"{finding['body'][:4000]}")
        if finding.get("replies"):
            text += ("\n\nReplies:\n" + "\n".join(
                f"{r['who']}: {r['body'][:600]}"
                for r in finding["replies"][:4]))
    else:
        text += f"\nReview body:\n{finding['body'][:6000]}"
    return text


def last_json_object(text: str) -> dict:
    """The last complete JSON object in a reply.

    A thinking model interleaves prose with braces, and a greedy match
    reaches into it; the answer is the last object that decodes from
    its opening brace.
    """
    decoder = json.JSONDecoder()
    found = None
    start = 0
    while True:
        brace = text.find("{", start)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text[brace:])
            if isinstance(obj, dict):
                found = obj
            start = brace + end
        except json.JSONDecodeError:
            start = brace + 1
    if found is None:
        raise LoopError("the model replied with no JSON object")
    return found


def ask_model(base: str, model: str, system: str, user: str,
              max_tokens: int, enable_thinking: bool = False) -> object:
    """One chat-completion call.

    The endpoint and the model are the operator's arguments. Thinking
    is off by default: the labelling run paid its budget in reasoning
    text a regex then had to cut through.
    """
    body = json.dumps({
        "model": model, "temperature": 0.1, "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }).encode()
    request = urllib.request.Request(
        base.rstrip("/") + "/chat/completions", body,
        {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=600) as response:
        payload = json.load(response)
    content = (payload.get("choices") or [{}])[0]
    content = content.get("message", {}).get("content", "")
    return last_json_object(str(content))


def clean_lessons(raw: object) -> list[dict]:
    """The lessons one reply carries, malformed entries annotated in
    place.

    A reply can carry any type in any field: a lesson that fails the
    shape comes back as one entry carrying the error, and its siblings
    survive.
    """
    if not isinstance(raw, dict):
        return [{"category": "other", "severity": "nit", "rule": str(raw),
                 "evidence": "", "error": "the lessons are not an object"}]
    lessons = raw.get("lessons")
    if not isinstance(lessons, list):
        return [{"category": "other", "severity": "nit", "rule": "",
                 "evidence": "",
                 "error": f"lessons is {type(lessons).__name__}"}]
    rows = []
    for lesson in lessons:
        if not isinstance(lesson, dict):
            rows.append({"category": "other", "severity": "nit",
                         "rule": str(lesson), "evidence": "",
                         "error": "the lesson is not an object"})
            continue
        category = lesson.get("category")
        row = {
            "category": category if isinstance(category, str) else "other",
            "severity": lesson.get("severity")
            if isinstance(lesson.get("severity"), str) else "",
            "rule": lesson.get("rule")
            if isinstance(lesson.get("rule"), str) else str(lesson["rule"])
            if "rule" in lesson else "",
            "evidence": lesson.get("evidence")
            if isinstance(lesson.get("evidence"), str) else "",
        }
        bad = [name for name in ("category", "severity", "rule", "evidence")
               if not isinstance(lesson.get(name), str)]
        if bad:
            row["error"] = f"not strings: {', '.join(bad)}"
        if row["category"] not in CATEGORIES:
            if "error" not in row:
                row["error"] = f"unknown category {row['category']!r}"
            row["category"] = "other"
        rows.append(row)
    return rows


def cmd_label(data: Path, base: str, model: str, jobs: int,
              limit: int | None, enable_thinking: bool = False) -> int:
    """Label each finding, appending to lessons.jsonl.

    Resumable: a finding already in the file is skipped; a rerun labels
    only new keys.
    """
    findings = _read_jsonl(data / FINDINGS)
    done = {row.get("key") for row in _read_jsonl(data / LESSONS)}
    todo = [f for f in findings if f.get("key") not in done]
    if limit is not None:
        todo = todo[:limit]
    print(f"review-loops label: {len(todo)} findings to label")
    out = data / LESSONS

    def work(finding: dict) -> dict:
        try:
            reply = ask_model(base, model, LABEL_SYSTEM,
                              label_prompt(finding), 1500,
                              enable_thinking)
        except Exception as exc:  # noqa: BLE001 -- one finding's failure
            # is reported and retried on a rerun; nothing was written
            # for it.
            return {"key": finding["key"], "error": str(exc)[:200]}
        return {
            "key": finding["key"], "repo": finding["repo"],
            "pr": finding["pr"], "kind": finding["kind"],
            "outcome": finding.get("outcome"),
            "reviewer": finding["reviewer"],
            "lessons": clean_lessons(reply),
        }

    failed = 0
    with cf.ThreadPoolExecutor(jobs) as pool:
        for row in pool.map(work, todo):
            if "error" in row:
                failed += 1
                print(f"review-loops label: ERR {row['key']}: "
                      f"{row['error']}", file=sys.stderr)
                continue
            _append_jsonl(out, [row])
    print(f"review-loops label: {len(todo) - failed} labelled"
          f"{f', {failed} failed' if failed else ''} -> {out}")
    return 0


# ----- cluster -------------------------------------------------------------

CLUSTER_SYSTEM = (
    "You merge code-review lessons into canonical review checks.\n"
    "Input: numbered lessons, all in one category, each written about "
    "one specific change. Output JSON only:\n"
    '{"checks":[{"check": one imperative sentence a reviewer can verify '
    'in any repo, "members":[lesson numbers]}]}\n'
    "A check names the general failure mode, not the specific feature, "
    "file or value in any one lesson: \"a changed branch has a test "
    "that reaches it\", not \"the pagination test mutates rows\". "
    "Merge every lesson that the same general check would catch; a "
    "check with one member is rare. Every lesson number appears in "
    "exactly one check.")

# A chunk whose reply yields no usable group is tried this many times
# before its lessons stand alone.
GROUP_ATTEMPTS = 2


def _group(base: str, model: str, items: list, chunk: int,
           enable_thinking: bool = False,
           count_left_out: bool = False) -> tuple[list, int, int]:
    """Cluster (text, payload) pairs into (check, payloads) groups.

    A reply with no valid group is tried GROUP_ATTEMPTS times, then
    its lessons stand alone and the chunk counts failed. With
    count_left_out, the lessons that stand alone count as left out.
    """
    parts = [items[i:i + chunk] for i in range(0, len(items), chunk)]

    def group_once(part: list) -> tuple[list, set, set]:
        reply = ask_model(
            base, model, CLUSTER_SYSTEM,
            "\n".join(f"{i}. {t}" for i, (t, _) in enumerate(part)),
            16000, enable_thinking)
        checks = (reply.get("checks")
                  if isinstance(reply, dict) else None) or []
        checks = [c for c in checks if isinstance(c, dict)]
        seen: set = set()
        covered: set = set()
        groups: list = []
        for check in checks:
            members = check.get("members")
            # dict.fromkeys drops a repeat within the check; bool is
            # an int subclass, and JSON true is no lesson number.
            members = list(dict.fromkeys(
                m for m in (members if isinstance(members, list) else [])
                if isinstance(m, int) and not isinstance(m, bool)
                and 0 <= m < len(part) and m not in seen))
            seen.update(members)
            if not members:
                continue
            if isinstance(check.get("check"), str) and check["check"]:
                covered.update(members)
                groups.append((check["check"],
                               [p for i in members
                                for p in part[i][1]]))
            else:
                groups += [(part[i][0], part[i][1]) for i in members]
        return groups, seen, covered

    def one(part: list) -> tuple[list, bool, int]:
        for _attempt in range(GROUP_ATTEMPTS):
            try:
                groups, seen, covered = group_once(part)
            # Only a malformed reply is retried. A connection failure
            # raises and fails the run: standing the lessons alone over
            # a dead endpoint would report a malformed reply that never
            # happened.
            except (LoopError, json.JSONDecodeError):
                continue
            if groups:
                left = 0
                if count_left_out:
                    left = sum(len(part[i][1])
                               for i in range(len(part))
                               if i not in covered)
                return (groups + [(part[i][0], part[i][1])
                                  for i in range(len(part))
                                  if i not in seen],
                        False, left)
        return [(t, p) for t, p in part], True, 0

    with cf.ThreadPoolExecutor(3) as pool:
        results = list(pool.map(one, parts))
    groups = [g for result, _failed, _left in results for g in result]
    failed = sum(1 for _groups, failed, _left in results if failed)
    left_out = sum(left for _groups, _failed, left in results)
    return groups, failed, left_out


def cmd_cluster(data: Path, base: str, model: str, chunk: int,
                merged_before: str | None,
                enable_thinking: bool = False) -> int:
    """Merge labelled lessons into canonical checks, per category.

    `--merged-before` builds the holdout: a lesson whose pull request
    merged at or after that date is left out, so the checks describe
    only what merged before it.
    """
    findings = {f["key"]: f for f in _read_jsonl(data / FINDINGS)}
    by: dict[str, list] = collections.defaultdict(list)
    for row in _read_jsonl(data / LESSONS):
        finding = findings.get(row.get("key", ""))
        if finding is None:
            continue
        if merged_before:
            if not finding.get("merged_at") \
                    or finding["merged_at"] >= merged_before:
                continue
        for lesson in row.get("lessons", []):
            if not isinstance(lesson, dict):
                continue
            by[str(lesson.get("category", "other"))].append(
                (str(lesson.get("rule", "")),
                 [dict(repo=row.get("repo"), pr=row.get("pr"),
                       sev=lesson.get("severity"),
                       outcome=row.get("outcome"),
                       evidence=lesson.get("evidence", ""))]))
    result = {}
    failed_chunks = 0
    lessons_left_out = 0
    for category, items in sorted(by.items()):
        groups, failed, left = _group(base, model, items, chunk,
                                      enable_thinking,
                                      count_left_out=True)
        failed_chunks += failed
        lessons_left_out += left
        while len(groups) > chunk:
            before = len(groups)
            groups, failed, left = _group(base, model, groups, chunk,
                                          enable_thinking)
            failed_chunks += failed
            lessons_left_out += left
            if len(groups) >= before:
                break
        if len(groups) > 1:
            groups, failed, left = _group(
                base, model, groups, max(len(groups), 1),
                enable_thinking)
            failed_chunks += failed
            lessons_left_out += left
        checks = []
        for check, members in groups:
            prs = {(m["repo"], m["pr"]) for m in members}
            checks.append({
                "check": check, "findings": len(members),
                "prs": len(prs),
                "repos": len({p[0] for p in prs}),
                "blockers": sum(
                    1 for m in members if m["sev"] == "blocker"),
                "nits": sum(1 for m in members if m["sev"] == "nit"),
                "examples": sorted(
                    {f"{str(m['repo']).partition('/')[2]}#{m['pr']}"
                     for m in members})[:8],
                "evidence": [m["evidence"]
                             for m in members[:4]],
            })
        result[category] = sorted(
            checks, key=lambda c: (-c["prs"], -c["blockers"]))
        print(f"review-loops cluster: {category}: {len(items)} lessons "
              f"-> {len(checks)} checks", flush=True)
    path = data / CHECKS
    path.write_text(json.dumps(result, indent=1) + "\n")
    if failed_chunks or lessons_left_out:
        print(f"review-loops cluster: {failed_chunks} chunk(s) failed to "
              f"group and {lessons_left_out} lesson(s) were left out of "
              f"their checks; these lessons stand alone",
              file=sys.stderr)
    print(f"review-loops cluster: -> {path}")
    return 0


# ----- stats ---------------------------------------------------------------

def _when(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def loop_metrics(prs: list[dict]) -> dict:
    """Per repository: the reviewed-and-merged count, how many needed a
    changes-requested round, and the hours from first review to merge.

    The clock starts at the first review by somebody else: the
    implementer's own posts start nothing.
    """
    rows: dict[str, dict] = {}
    for pr in prs:
        if pr.get("state") != "MERGED" or not pr.get("mergedAt"):
            continue
        repo = str(pr.get("repo", ""))
        author = _login(pr)
        reviews = pr.get("reviews")
        nodes = (reviews.get("nodes")
                 if isinstance(reviews, dict) else None) or []
        others = [r for r in nodes if isinstance(r, dict)
                  and r.get("submittedAt")
                  and _login(r) not in ("", author)]
        if not others:
            continue
        first = min(str(r["submittedAt"]) for r in others)
        changes = [r for r in others if r.get("state") == "CHANGES_REQUESTED"]
        row = rows.setdefault(
            repo, {"repo": repo, "reviewed": 0, "looped": 0,
                   "hours_clean": [], "hours_looped": [], "late": []})
        row["reviewed"] += 1
        merged = _when(str(pr.get("mergedAt")))
        started = _when(first)
        hours = ((merged - started).total_seconds() / 3600
                 if merged and started else None)
        if changes:
            row["looped"] += 1
            if hours is not None:
                row["hours_looped"].append(hours)
        elif hours is not None:
            row["hours_clean"].append(hours)
        # A changes request after another reviewer approved.
        approved_by: dict[str, str] = {}
        for review in sorted(others, key=lambda r: str(r["submittedAt"])):
            who = _login(review)
            if review.get("state") == "APPROVED":
                approved_by.setdefault(who, str(review["submittedAt"]))
            if review.get("state") == "CHANGES_REQUESTED" and any(
                    at < str(review["submittedAt"])
                    for w, at in approved_by.items() if w != who):
                row["late"].append(str(pr.get("number", "")))
    return rows


def _changes_times(pr: dict) -> list[str]:
    author = _login(pr)
    reviews = pr.get("reviews")
    nodes = (reviews.get("nodes")
             if isinstance(reviews, dict) else None) or []
    return sorted(
        str(r["submittedAt"]) for r in nodes
        if isinstance(r, dict) and r.get("state") == "CHANGES_REQUESTED"
        and r.get("submittedAt") and _login(r) not in ("", author))


def round_table(prs: list[dict], lessons: list[dict],
                findings: list[dict]) -> dict:
    """Lesson categories by review round: which defects first passes
    miss. A finding is round N when N-1 changes-requested reviews came
    before it. Nit-severity lessons are left out, as the pipeline
    counts defects."""
    by_key = {f.get("key"): f for f in findings}
    changes: dict[tuple, list[str]] = {}
    for pr in prs:
        changes[(str(pr.get("repo", "")), str(pr.get("number", "")))] = \
            _changes_times(pr)
    by_round: dict = collections.defaultdict(collections.Counter)
    by_reviewer: dict = collections.defaultdict(collections.Counter)
    for row in lessons:
        finding = by_key.get(row.get("key", ""))
        if finding is None:
            continue
        created = str(finding.get("created_at") or "")
        times = changes.get((finding.get("repo"), finding.get("pr")), [])
        number = 1 + sum(1 for t in times if created and t < created)
        for lesson in row.get("lessons", []):
            if not isinstance(lesson, dict) \
                    or lesson.get("severity") == "nit":
                continue
            by_round[min(number, 3)][str(lesson.get("category"))] += 1
            by_reviewer[str(row.get("reviewer"))][
                str(lesson.get("category"))] += 1
    return {"by_round": {k: dict(v)
                         for k, v in sorted(by_round.items())},
            "by_reviewer": {k: dict(v)
                            for k, v in sorted(by_reviewer.items())}}


def cmd_stats(data: Path) -> int:
    """Print the loop metrics and the round table for the data
    directory."""
    prs = _read_jsonl(data / PRS)
    lessons = _read_jsonl(data / LESSONS)
    findings = _read_jsonl(data / FINDINGS)
    for row in loop_metrics(prs).values():
        clean = row["hours_clean"] or [0.0]
        looped = row["hours_looped"] or [0.0]
        print(f"== {row['repo']}: reviewed+merged {row['reviewed']}; "
              f"looped {row['looped']} "
              f"({100 * row['looped'] // max(row['reviewed'], 1)}%)")
        print(f"   hours first review->merge: median clean "
              f"{statistics.median(clean):.1f}, looped "
              f"{statistics.median(looped):.1f}")
        if row["late"]:
            print(f"   changes requested after an approval: "
                  f"prs={sorted(set(row['late']))[:15]}")
    table = round_table(prs, lessons, findings)
    print("\ncategory by round (non-nit lessons):")
    counts = sum((collections.Counter(v)
                  for v in table["by_round"].values()),
                 collections.Counter())
    for category, _ in counts.most_common():
        cells = "".join(f"{table['by_round'].get(k, {}).get(category, 0):7}"
                        for k in (1, 2, 3))
        total = sum(table["by_round"].get(k, {}).get(category, 0)
                    for k in (1, 2, 3))
        late = table["by_round"].get(2, {}).get(category, 0) \
            + table["by_round"].get(3, {}).get(category, 0)
        print(f"{category:16}{cells}  {100 * late // max(total, 1):4}%")
    print("\nby reviewer (non-nit lessons):")
    for reviewer, counts in table["by_reviewer"].items():
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        print(f"  {reviewer:16} {sum(counts.values()):5}  {top}")
    return 0

#!/usr/bin/env python3
"""Pin the review-loop pipeline: the fetch, the key, the label resume,
the holdout split and the outcome rule.

What is pinned here:

- a rerun of `fetch` asks only for pull requests closed since the last
  run, stops at the horizon, and keeps every key it already recorded;
- a finding is keyed by its GitHub id, so an edited body keeps its key
  and `findings` rebuilds without losing a label;
- `label` skips what is already labelled, and a malformed lesson comes
  back annotated in place;
- `cluster --merged-before` leaves out a pull request merged on that
  date, so the holdout holds only what merged before it;
- a chunk whose reply is the wrong shape is retried once, and a lesson
  no check names is reported as standing alone;
- the outcome rule tells fixed, pushback, resolved and open apart, and
  a pushback reply that quotes a commit sha is a pushback.

A stub gh answers the GraphQL calls, and a local HTTP server stands in
for the model endpoint.

Run directly: `python3 tests/test_review_loops.py`.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import review_loops  # noqa: E402

TOOL = REPO_ROOT / "bin" / "review-loops"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "review-loops" / "gh.json"
REPO = "example-org/tooling"


def fail(failures: list[str], msg: str, detail: str = "") -> None:
    failures.append(f"{msg}: {detail}" if detail else msg)


# ----- the stubs ----------------------------------------------------------

STUB_GH = r'''#!/usr/bin/env python3
"""A stub gh: the GraphQL pages come from a file, and the cursor picks
the page. A variable the query does not declare is a refusal, as it is
against the real API."""
import json
import os
import re
import sys

DATA = os.environ["STUB_DATA"]
ARGS = sys.argv[1:]

with open(os.path.join(DATA, "gh.log"), "a") as fh:
    fh.write(" ".join(ARGS) + "\n")

if ARGS[:2] == ["api", "graphql"]:
    query = next((a.split("=", 1)[1] for a in ARGS
                  if a.startswith("query=")), "")
    declared = set(re.findall(r"\$(\w+)", query))
    i = 0
    while i < len(ARGS):
        if ARGS[i] in ("-f", "-F") and i + 1 < len(ARGS):
            name = ARGS[i + 1].split("=", 1)[0]
            if name != "query" and name not in declared:
                print("graphql: unknown variable %r" % name,
                      file=sys.stderr)
                sys.exit(1)
            i += 2
            continue
        i += 1
    canned = json.load(open(os.path.join(DATA, "gh.json")))
    pages = canned.get("pages") or []
    cursor = next((a.split("=", 1)[1] for a in ARGS
                   if a.startswith("cursor=")), None)
    index = 0 if cursor is None else int(cursor)
    if index >= len(pages):
        print("graphql: no page at cursor %r" % cursor, file=sys.stderr)
        sys.exit(1)
    print(json.dumps(pages[index]))
    sys.exit(0)

print("[]")
'''


def write_stub_gh(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(STUB_GH)
    gh.chmod(0o755)


def graphql_calls(data_dir: Path) -> int:
    """How many GraphQL requests the stub gh served."""
    log = data_dir / "gh.log"
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text().splitlines()
               if line.startswith("api graphql"))


class ModelServer:
    """A local stand-in for the chat-completions endpoint.

    Each request is counted, and the replies are whatever the test
    queued: the content string the pipeline reads out of the choice.
    An empty queue answers with one empty lesson list.
    """

    def __init__(self, replies: list[str]):
        self.requests: list[dict] = []
        self._replies = list(replies)
        state = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 -- the stdlib's name
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                try:
                    payload = json.loads(body)
                except json.JSONDecodeError:
                    payload = {}
                state.requests.append(payload)
                if state._replies:
                    content = state._replies.pop(0)
                else:
                    content = json.dumps({"lessons": []})
                answer = json.dumps(
                    {"choices": [{"message": {"content": content}}]})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer.encode())

            def log_message(self, *_args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def __enter__(self) -> "ModelServer":
        threading.Thread(target=self._server.serve_forever,
                         daemon=True).start()
        return self

    def __exit__(self, *_args) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def base(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"


def run_tool(args: list[str], bin_dir: Path, data_dir: Path) -> dict:
    """Run the pipeline with the stub gh on PATH.

    The tool is reached through the environment, because that is how
    the fetch reaches `gh`.
    """
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["STUB_DATA"] = str(data_dir)
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT))


def fresh(tmp: Path, name: str) -> tuple[Path, Path]:
    """A stub gh directory and a data directory holding the fixture."""
    bin_dir = tmp / f"bin-{name}"
    data_dir = tmp / f"data-{name}"
    data_dir.mkdir(parents=True)
    write_stub_gh(bin_dir)
    (data_dir / "gh.json").write_text(FIXTURE.read_text())
    return bin_dir, data_dir


def keys(path: Path) -> set[str]:
    return {row["key"] for row in review_loops._read_jsonl(path)}


# ----- the cases ----------------------------------------------------------

def case_a_rerun_keeps_every_key(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "rerun")
        first = run_tool(["fetch", str(data_dir), "--repo", REPO],
                         bin_dir, data_dir)
        if first.returncode != 0:
            fail(failures, "fetch: the first run failed", first.stderr)
            return
        prs = data_dir / "prs.jsonl"
        recorded = {r["number"] for r in review_loops._read_jsonl(prs)}
        if recorded != {9, 8, 7}:
            # No limit: the walk carries every page before the horizon,
            # so a pull request behind the first page is still recorded.
            fail(failures, "fetch: the first run left pull requests "
                  "unrecorded", str(sorted(recorded)))
        before = prs.read_text()
        calls_first = graphql_calls(data_dir)
        if calls_first != 3:
            fail(failures, "fetch: the first run asked for one page too "
                  "many or too few", str(calls_first))
        second = run_tool(["fetch", str(data_dir), "--repo", REPO],
                          bin_dir, data_dir)
        if second.returncode != 0:
            fail(failures, "fetch: the rerun failed", second.stderr)
            return
        if prs.read_text() != before:
            fail(failures, "fetch: the rerun changed the recorded pull "
                  "requests")
        # The walk stops at the horizon and the history behind it stays
        # unasked.
        if graphql_calls(data_dir) - calls_first != 2:
            fail(failures, "fetch: the rerun did not stop at the horizon",
                  f"{graphql_calls(data_dir) - calls_first} pages asked")
        if "0 new" not in second.stdout or "0 refreshed" not in \
                second.stdout:
            fail(failures, "fetch: the rerun recorded something",
                  second.stdout)
        if "cursor=1" not in (data_dir / "gh.log").read_text():
            fail(failures, "fetch: the second page was asked for with a "
                  "variable the query leaves undeclared")


def case_a_rerun_fetches_only_prs_closed_since(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "since")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        prs = data_dir / "prs.jsonl"
        before = {r["number"] for r in review_loops._read_jsonl(prs)}
        # A new pull request closed after the horizon, in front of the
        # page the last run already recorded.
        new_pr = {
            "number": 10, "databaseId": 900002, "title": "New work",
            "state": "MERGED", "createdAt": "2026-12-01T00:00:00Z",
            "mergedAt": "2026-12-02T00:00:00Z",
            "closedAt": "2026-12-02T00:00:00Z",
            "updatedAt": "2026-12-02T00:00:00Z",
            "additions": 1, "deletions": 1,
            "author": {"login": "the-implementer"},
            "reviewThreads": {"nodes": []},
            "reviews": {"nodes": []},
        }
        canned = json.loads((data_dir / "gh.json").read_text())
        pulls = canned["pages"][0]["data"]["repository"]["pullRequests"]
        pulls["nodes"] = [new_pr] + pulls["nodes"]
        (data_dir / "gh.json").write_text(json.dumps(canned))
        (data_dir / "gh.log").write_text("")
        out = run_tool(["fetch", str(data_dir), "--repo", REPO],
                       bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "fetch: the incremental run failed", out.stderr)
            return
        after = {r["number"] for r in review_loops._read_jsonl(prs)}
        if after - before != {10}:
            fail(failures, "fetch: the incremental run changed more than "
                  "the new pull request", str(sorted(after - before)))
        if "1 new" not in out.stdout:
            fail(failures, "fetch: the incremental run did not report one "
                  "new pull request", out.stdout)


def case_an_edited_body_keeps_its_key(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "edited")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        out = run_tool(["findings", str(data_dir)], bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "findings: the first run failed", out.stderr)
            return
        findings = data_dir / "findings.jsonl"
        first_keys = keys(findings)
        row = review_loops._read_jsonl(findings)[0]
        # The edited comment, written back into the fetched pull request
        # the findings are built from.
        prs = review_loops._read_jsonl(data_dir / "prs.jsonl")
        prs[0]["reviewThreads"]["nodes"][0]["comments"]["nodes"][0][
            "body"] = "Edited after the fact."
        with (data_dir / "prs.jsonl").open("w") as fh:
            for pr in prs:
                fh.write(json.dumps(pr) + "\n")
        out = run_tool(["findings", str(data_dir)], bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "findings: the rebuild failed", out.stderr)
            return
        if keys(findings) != first_keys:
            fail(failures, "findings: an edited body changed a key")
        edited = next(r for r in review_loops._read_jsonl(findings)
                      if r["key"] == row["key"])
        if edited["body"] == row["body"]:
            fail(failures, "findings: the edited body did not reach the "
                  "record")


def case_label_skips_what_is_labelled(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "label")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        run_tool(["findings", str(data_dir)], bin_dir, data_dir)
        findings = data_dir / "findings.jsonl"
        total = len(review_loops._read_jsonl(findings))
        lesson = json.dumps({"lessons": [{
            "category": "correctness", "severity": "should",
            "rule": "A retry of a non-idempotent write must carry an "
                    "idempotency key.",
            "evidence": "retried with no key"}]})
        with ModelServer([lesson] * total) as server:
            args = ["label", str(data_dir), "--base", server.base,
                    "--model", "the-test-model"]
            first = run_tool(args, bin_dir, data_dir)
            if first.returncode != 0:
                fail(failures, "label: the run failed", first.stderr)
                return
            if len(server.requests) != total:
                fail(failures, "label: the run asked for the wrong "
                      "count", f"{len(server.requests)} of {total}")
            asked = len(server.requests)
            second = run_tool(args, bin_dir, data_dir)
            if second.returncode != 0:
                fail(failures, "label: the rerun failed", second.stderr)
                return
            if len(server.requests) != asked:
                fail(failures, "label: the rerun asked the model again",
                     f"{len(server.requests) - asked} requests")
        rows = review_loops._read_jsonl(data_dir / "lessons.jsonl")
        if len(rows) != total:
            fail(failures, "label: the file holds the wrong count",
                 f"{len(rows)} of {total}")


def case_a_malformed_lesson_is_annotated(failures: list[str]) -> None:
    reply = json.dumps({"lessons": [
        42,
        {"category": 5, "severity": "should", "rule": "Bound the retry.",
         "evidence": "no bound"},
        {"category": "correctness", "severity": "blocker",
         "rule": "Forward TERM to the child.", "evidence": "child left"}]})
    rows = review_loops.clean_lessons(json.loads(reply))
    if len(rows) != 3:
        fail(failures, "clean_lessons: a malformed entry lost a sibling",
             str(len(rows)))
        return
    if "error" not in rows[0]:
        fail(failures, "clean_lessons: the non-object lesson carries no "
              "error", str(rows[0]))
    if "error" not in rows[1] or rows[1]["category"] != "other":
        fail(failures, "clean_lessons: the non-string category was not "
              "annotated", str(rows[1]))
    if "error" in rows[2]:
        fail(failures, "clean_lessons: a well-formed lesson was faulted",
             str(rows[2]))


def case_the_outcome_rule_tells_them_apart(failures: list[str]) -> None:
    author = "the-implementer"

    def thread(**kw) -> dict:
        reply = kw.pop("reply", None)
        nodes = [{"author": {"login": "the-reviewer"},
                  "body": "the finding"}]
        if reply is not None:
            nodes.append({"author": {"login": author}, "body": reply})
        return dict(isResolved=kw.pop("resolved", False),
                    isOutdated=kw.pop("outdated", False),
                    comments={"nodes": nodes}, **kw)

    cases = [
        (thread(reply="Fixed in the rework."), "fixed"),
        (thread(outdated=True), "fixed"),
        (thread(reply="Won't change; it is by design."), "pushback"),
        # `already` alone is no pushback word: a fix reply may lean on
        # what the change already covers.
        (thread(reply="Fixed; the test already covers it now."), "fixed"),
        # A pushback that quotes a commit sha: the one the body-hash
        # proof of concept called "fixed".
        (thread(reply="Already handled in 4f2a91b, keeping it as is."),
         "pushback"),
        # A bare sha is no fix claim at all.
        (thread(reply="4f2a91b"), "open"),
        (thread(resolved=True), "resolved"),
        (thread(), "open"),
    ]
    for node, want in cases:
        got = review_loops.outcome(node, author)
        if got != want:
            fail(failures, "outcome: a thread read as the wrong outcome",
                 f"{got} where {want} was meant: {node}")
    stranger = thread(reply="Fixed by somebody else entirely.")
    stranger["comments"]["nodes"][-1]["author"]["login"] = "a-stranger"
    if review_loops.outcome(stranger, author) != "open":
        fail(failures, "outcome: a stranger's reply counted as the "
              "implementer's")


def case_merged_before_leaves_out_the_day_itself(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        rows = []
        lessons = []
        # Three pull requests: merged well before the date, merged on
        # the date, merged after it.
        for pr, merged, keep in ((8, "2026-11-20T00:00:00Z", True),
                                 (11, "2026-11-25T00:00:00Z", False),
                                 (9, "2026-11-30T10:00:00Z", False)):
            key = f"{REPO}#{pr}:inline:{100 + pr}"
            rows.append({"key": key, "repo": REPO, "pr": str(pr),
                         "merged_at": merged})
            lessons.append({
                "key": key, "repo": REPO, "pr": str(pr),
                "kind": "inline", "outcome": "fixed",
                "reviewer": "the-reviewer",
                "lessons": [{"category": "correctness",
                             "severity": "should",
                             "rule": "Forward TERM to the child.",
                             "evidence": "child left running"}]})
        with (data_dir / "findings.jsonl").open("w") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        with (data_dir / "lessons.jsonl").open("w") as fh:
            for row in lessons:
                fh.write(json.dumps(row) + "\n")
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        reply = json.dumps({"checks": [
            {"check": "Forward a wrapper's TERM, INT and HUP to its "
                      "child.", "members": [0]}]})
        with ModelServer([reply]) as server:
            args = ["cluster", str(data_dir), "--base", server.base,
                    "--model", "the-test-model",
                    "--merged-before", "2026-11-25"]
            out = run_tool(args, bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
            if len(server.requests) != 1:
                fail(failures, "cluster: the holdout held more than the "
                      "one before-date lesson",
                     f"{len(server.requests)} calls")
        checks = json.loads((data_dir / "checks.json").read_text())
        found = checks.get("correctness", [])
        if len(found) != 1:
            fail(failures, "cluster: the wrong number of checks",
                 str(len(found)))
            return
        if found[0]["prs"] != 1 or found[0]["examples"] != ["tooling#8"]:
            fail(failures, "cluster: a pull request outside the holdout "
                  "was clustered", str(found[0]))


def case_stats_reports_the_looped_pr(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "stats")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        run_tool(["findings", str(data_dir)], bin_dir, data_dir)
        with (data_dir / "lessons.jsonl").open("w") as fh:
            for row in review_loops._read_jsonl(
                    data_dir / "findings.jsonl"):
                fh.write(json.dumps({
                    "key": row["key"], "repo": row["repo"],
                    "pr": row["pr"], "kind": row["kind"],
                    "outcome": row.get("outcome"),
                    "reviewer": row["reviewer"],
                    "lessons": [{"category": "correctness",
                                 "severity": "should",
                                 "rule": "Forward TERM to the child.",
                                 "evidence": "child left running"}]}) + "\n")
        out = run_tool(["stats", str(data_dir)], bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "stats: the run failed", out.stderr)
            return
        if "looped 2" not in out.stdout:
            fail(failures, "stats: the looped pull requests were not "
                  "counted", out.stdout)
        if "by round" not in out.stdout:
            fail(failures, "stats: the round table was not printed",
                 out.stdout)
        # The review body lands after PR 9's changes request, and PR 8's
        # second thread after its own, so both rounds have to show it.
        row = re.search(r"^correctness(\s+\d+){3}\s+\d+%\s*$",
                        out.stdout, re.M)
        cells = [int(c) for c in row.group(0).split()[1:4]] if row else []
        if not cells or cells[0] == 0 or cells[1] == 0:
            fail(failures, "stats: the round table printed zeros",
                 row.group(0) if row else "no row")


def case_the_query_fits_the_api(failures: list[str]) -> None:
    # GitHub refuses a databaseId on PullRequestReviewThread; the key
    # names the first comment's.
    threads = re.search(r"reviewThreads\(first:\d+\)\{nodes\{"
                        r"\s*([^{]*?)comments\(", review_loops.PR_QUERY)
    if not threads:
        fail(failures, "query: the reviewThreads selection was not found")
        return
    if "databaseId" in threads.group(1):
        fail(failures, "query: the thread selection asks for a field "
              "PullRequestReviewThread lacks")
    # GitHub refuses a query whose possible node count passes 500,000:
    # the pages multiply. The query is built from these constants, so
    # the budget and the query cannot drift apart.
    budget = (review_loops.PR_PAGE * review_loops.THREAD_PAGE
              * review_loops.COMMENT_PAGE)
    if budget > 500000:
        fail(failures, "query: the page sizes multiply past GitHub's "
              "node limit", f"{budget} nodes")


def case_the_stub_refuses_an_undeclared_variable(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "undeclared")
        gh = bin_dir / "gh"
        env = dict(os.environ)
        env["STUB_DATA"] = str(data_dir)
        proc = subprocess.run(
            [str(gh), "api", "graphql",
             "-f", "query=query($x:Int){a}", "-F", "foo=1"],
            capture_output=True, text=True, env=env)
        if proc.returncode == 0:
            fail(failures, "stub gh: an undeclared variable was accepted")


def case_a_known_pr_is_refreshed_when_newer(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "refresh")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        canned = json.loads((data_dir / "gh.json").read_text())
        pulls = canned["pages"][0]["data"]["repository"]["pullRequests"]
        pr9 = pulls["nodes"][0]
        pr9["updatedAt"] = "2026-12-03T00:00:00Z"
        pr9["reviewThreads"]["nodes"][0]["comments"]["nodes"].append({
            "databaseId": 2013, "author": {"login": "the-reviewer"},
            "body": "A reply that landed after the first fetch.",
            "createdAt": "2026-12-02T00:00:00Z", "diffHunk": "",
            "pullRequestReview": None})
        (data_dir / "gh.json").write_text(json.dumps(canned))
        out = run_tool(["fetch", str(data_dir), "--repo", REPO],
                       bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "fetch: the refresh run failed", out.stderr)
            return
        if "0 new, 1 refreshed" not in out.stdout:
            fail(failures, "fetch: the newer pull request was not "
                  "refreshed", out.stdout)
        prs = review_loops._read_jsonl(data_dir / "prs.jsonl")
        pr9 = next(r for r in prs if r["number"] == 9)
        replies = pr9["reviewThreads"]["nodes"][0]["comments"]["nodes"]
        if len(replies) != 3:
            fail(failures, "fetch: the reply added after the first fetch "
                  "was lost", str(len(replies)))


def case_label_says_whether_to_think(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        finding = {
            "key": f"{REPO}#1:inline:11", "repo": REPO, "pr": "1",
            "kind": "inline", "title": "T", "pr_author": "a", "state":
            "MERGED", "merged_at": "2026-11-01T00:00:00Z", "reviewer":
            "r", "path": "p", "created_at": "2026-11-01T00:00:00Z",
            "body": "b", "hunk": "", "review_state": "COMMENTED",
            "replies": [], "resolved": False, "outcome": "open",
        }
        with (data_dir / "findings.jsonl").open("w") as fh:
            fh.write(json.dumps(finding) + "\n")
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        lesson = json.dumps({"lessons": [{"category": "correctness",
                                          "severity": "should",
                                          "rule": "r", "evidence": "e"}]})
        for flag, want in (([], False), (["--thinking"], True)):
            with ModelServer([lesson]) as server:
                out = run_tool(
                    ["label", str(data_dir), "--base", server.base,
                     "--model", "m"] + flag, bin_dir, data_dir)
                if out.returncode != 0:
                    fail(failures, "label: the run failed", out.stderr)
                    return
                if not server.requests:
                    fail(failures, "label: the model was not asked")
                    return
                ask = server.requests[0]
                kwargs = ask.get("chat_template_kwargs", {})
                if kwargs.get("enable_thinking") is not want:
                    fail(failures, "label: the thinking flag did not "
                          "reach the request", str(ask))
            # A fresh labelling per flag, so both runs ask.
            (data_dir / "lessons.jsonl").unlink()
            write_stub_gh(bin_dir)


def case_a_failed_write_keeps_the_corpus(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "write")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        prs = data_dir / "prs.jsonl"
        state = data_dir / "state.json"
        before_prs, before_state = prs.read_text(), state.read_text()
        # The write itself dies: the move over the corpus raises, after
        # the pages were read.
        saved = {k: os.environ.get(k) for k in ("PATH", "STUB_DATA")}
        os.environ["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
        os.environ["STUB_DATA"] = str(data_dir)
        import unittest.mock as mock
        try:
            with mock.patch("review_loops.os.replace",
                            side_effect=OSError("disk gone")) as moved:
                review_loops.cmd_fetch(data_dir, REPO)
        except OSError:
            pass
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if not moved.called:
            fail(failures, "fetch: the corpus was written without a "
                  "move over it")
            return
        if prs.read_text() != before_prs \
                or state.read_text() != before_state:
            fail(failures, "fetch: a failed write still moved the corpus")
            return
        # The next run still finds every pull request.
        out = run_tool(["fetch", str(data_dir), "--repo", REPO],
                       bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "fetch: the run after the failure failed",
                 out.stderr)
            return
        numbers = {r["number"] for r in
                   review_loops._read_jsonl(prs)}
        if numbers != {9, 8, 7}:
            fail(failures, "fetch: the corpus lost a pull request",
                 str(sorted(numbers)))


def write_cluster_data(data_dir: Path, rows: list[tuple],
                       lessons: list[dict]) -> None:
    """findings.jsonl and lessons.jsonl for a cluster run.

    `rows` are (pr, merged_at) pairs, keyed `inline:1000 + pr`."""
    with (data_dir / "findings.jsonl").open("w") as fh:
        for pr, merged in rows:
            fh.write(json.dumps({
                "key": f"{REPO}#{pr}:inline:{1000 + pr}",
                "repo": REPO, "pr": str(pr), "merged_at": merged}) + "\n")
    with (data_dir / "lessons.jsonl").open("w") as fh:
        for row in lessons:
            fh.write(json.dumps(row) + "\n")


def lesson_row(pr: int, **extra) -> dict:
    return dict({
        "key": f"{REPO}#{pr}:inline:{1000 + pr}", "repo": REPO,
        "pr": str(pr), "kind": "inline", "outcome": "fixed",
        "reviewer": "the-reviewer",
        "lessons": [{"category": "correctness", "severity": "should",
                     "rule": "Forward TERM to the child.",
                     "evidence": "child left running"}]}, **extra)


def case_a_check_without_text_keeps_its_members(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        reply = json.dumps({"checks": [{"check": 5,
                                        "members": [0, 1]}]})
        with ModelServer([reply]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
        checks = json.loads((data_dir / "checks.json").read_text())
        found = checks.get("correctness", [])
        if len(found) != 2:
            # The members were marked seen; the fallback has to give
            # each its own single-member check anyway.
            fail(failures, "cluster: a textless check lost its lessons",
                 f"{len(found)} checks")
        if sorted(c["prs"] for c in found) != [1, 1]:
            fail(failures, "cluster: the fallback merged the lessons",
                 str(found))


def case_an_unreachable_endpoint_fails_the_run(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z")],
                           [lesson_row(8)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # A port nothing listens on. A shut-down server would still
        # hold its socket, and a connection to it would hang.
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
        probe.close()
        dead = f"http://127.0.0.1:{dead_port}/v1"
        out = run_tool(["cluster", str(data_dir), "--base", dead,
                        "--model", "m"], bin_dir, data_dir)
        if out.returncode == 0:
            fail(failures, "cluster: an unreachable endpoint read as a "
                  "malformed reply", out.stdout + out.stderr)
            return
        if (data_dir / "checks.json").exists():
            fail(failures, "cluster: checks were written over a dead "
                  "endpoint")
        if "no JSON object" in out.stderr:
            fail(failures, "cluster: the connection failure was blamed "
                  "on the reply", out.stderr)


def case_a_chunk_without_json_stands_alone(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # Both attempts at the chunk answer with no JSON object, so
        # the chunk is retried once and then stands alone; the closing
        # merge pass over the two stand-alones fails the same way.
        with ModelServer(["not json at all", "not json at all"]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: a failed chunk failed the run",
                     out.stderr)
                return
            if "2 chunk(s) failed to group" not in out.stderr:
                fail(failures, "cluster: the failed chunk was not "
                      "reported", out.stderr)
        if not (data_dir / "checks.json").exists():
            fail(failures, "cluster: no checks were written")
            return
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if len(found) != 2:
            fail(failures, "cluster: the failed chunk lost its lesson",
                 f"{len(found)} checks")


def case_a_wrong_shape_reply_is_retried(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # A check object with no "checks" wrapper parses but yields
        # no usable group.
        wrong = json.dumps({"check": "Forward TERM to the child.",
                            "members": [0, 1]})
        good = json.dumps({"checks": [{"check": "Forward TERM to the "
                                                "child.",
                                       "members": [0, 1]}]})
        with ModelServer([wrong, good]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the retried run failed",
                     out.stderr)
                return
            if "failed to group" in out.stderr:
                fail(failures, "cluster: the retry was counted failed",
                     out.stderr)
            if len(server.requests) != 2:
                fail(failures, "cluster: the chunk was not retried once",
                     f"{len(server.requests)} calls")
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if len(found) != 1 or found[0]["findings"] != 2:
            fail(failures, "cluster: the retried chunk was not grouped",
                 str(found))


def case_a_wrong_shape_reply_twice_stands_alone(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        wrong = json.dumps({"check": "Forward TERM to the child.",
                            "members": [0, 1]})
        with ModelServer([wrong, wrong, wrong, wrong]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: a failed chunk failed the run",
                     out.stderr)
                return
            if "failed to group" not in out.stderr:
                fail(failures, "cluster: the failed chunk was not "
                      "reported", out.stderr)
            if len(server.requests) != 2 * review_loops.GROUP_ATTEMPTS:
                # The chunk is tried GROUP_ATTEMPTS times, and the
                # closing merge pass over its two stand-alones the
                # same.
                fail(failures, "cluster: the chunk was not retried exactly "
                      "GROUP_ATTEMPTS times",
                     f"{len(server.requests)} calls")
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if len(found) != 2:
            fail(failures, "cluster: the twice-failed chunk lost its "
                 "lessons", f"{len(found)} checks")


def case_a_reply_that_leaves_lessons_out_is_reported(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        wrong_shape = json.dumps({"check": "Forward TERM to the child.",
                                  "members": [0, 1]})
        # A valid reply that names only the first lesson: the second
        # stands alone and the summary must say so.
        partial = json.dumps({"checks": [{"check": "Forward TERM to the "
                                            "child.",
                                           "members": [0]}]})
        # The closing merge pass over the grouped check and its
        # stand-alone lesson answers wrong-shape, so the stand-alone
        # lesson stays one.
        with ModelServer([partial, wrong_shape, wrong_shape]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
            if "1 lesson(s) were left out" not in out.stderr:
                fail(failures, "cluster: the left-out lesson was not "
                      "reported", out.stderr)
            if "failed to group" not in out.stderr:
                fail(failures, "cluster: the merge pass failure was not "
                      "reported", out.stderr)
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if len(found) != 2:
            fail(failures, "cluster: the left-out lesson lost its check",
                 f"{len(found)} checks")


def case_a_merge_pass_leaves_a_check_out_unchanging_the_count(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # The category pass covers both lessons; the closing merge
        # pass over the two formed checks names only the first. The
        # left-out count comes from the category pass alone, so the
        # printed count is unchanged.
        split = json.dumps({"checks": [
            {"check": "Forward TERM to the child.", "members": [0]},
            {"check": "Name the general failure mode.",
             "members": [1]}]})
        partial = json.dumps({"checks": [{"check": "Forward TERM to the "
                                            "child.",
                                           "members": [0]}]})
        with ModelServer([split, partial]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
            if "left out" in out.stderr:
                fail(failures, "cluster: the merge pass counted a check "
                      "as a left-out lesson", out.stderr)
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if len(found) != 2:
            fail(failures, "cluster: the merge pass lost the left-out "
                 "check", f"{len(found)} checks")


def case_a_repeated_member_groups_its_lesson_once(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # Lesson 0 named twice in one check: it must group once, not
        # twice.
        reply = json.dumps({"checks": [{"check": "Forward TERM to the "
                                            "child.",
                                           "members": [0, 0]}]})
        with ModelServer([reply]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        grouped = [c for c in found if c["examples"] == ["tooling#8"]]
        if len(grouped) != 1 or grouped[0]["findings"] != 1:
            fail(failures, "cluster: a repeated member grouped its "
                 "lesson twice", str(found))


def case_a_bool_member_is_not_a_lesson_number(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # JSON true is an int subclass in Python: alone it must not
        # read as lesson 1. Its lesson text differs from the reply's
        # so a grouped check is tellable from a stand-alone one.
        reply = '{"checks": [{"check": "Guard the child process.", '
        reply += '"members": [true]}]}'
        with ModelServer([reply]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
        found = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if any(c["check"] == "Guard the child process." for c in found):
            fail(failures, "cluster: a bool member read as a lesson "
                 "number", str(found))


def case_a_textless_check_counts_its_members_as_left_out(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        write_cluster_data(data_dir, [(8, "2026-11-20T00:00:00Z"),
                                      (9, "2026-11-21T00:00:00Z")],
                           [lesson_row(8), lesson_row(9)])
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        # The members stand alone as lessons; they count as left out.
        reply = json.dumps({"checks": [{"check": 5, "members": [0, 1]}]})
        with ModelServer([reply]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m", "--chunk", "2"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the run failed", out.stderr)
                return
            if "2 lesson(s) were left out" not in out.stderr:
                fail(failures, "cluster: the textless check's members "
                      "were not counted left out", out.stderr)


def case_the_gate_selects_every_file_the_suite_reads(
        failures: list[str]) -> None:
    import tomllib
    gate_path = REPO_ROOT / "gates.d" / "review-loops-tests.toml"
    with gate_path.open("rb") as fh:
        gates = tomllib.load(fh)
    when = next((g["when"] for g in gates.get("gates", [])
                 if g.get("name") == "review-loops tests"), None)
    if when is None:
        fail(failures, "gate: no 'review-loops tests' gate")
        return
    pattern = re.compile(when)
    for path in (TOOL, REPO_ROOT / "lib" / "review_loops.py",
                 REPO_ROOT / "lib" / "review_threads.py",
                 Path(__file__).resolve(), FIXTURE):
        if not pattern.search(str(path.relative_to(REPO_ROOT))):
            fail(failures, "gate: the when pattern skips a file the "
                  "suite reads", str(path))


def pr_record(number: int, *, state: str, merged: str | None,
              thread_id: int) -> dict:
    """One fetched pull request holding one reviewer thread."""
    return {
        "number": number, "title": f"PR {number}", "state": state,
        "createdAt": "2026-11-18T00:00:00Z",
        "mergedAt": merged, "closedAt": merged or "2026-11-22T00:00:00Z",
        "updatedAt": "2026-11-23T00:00:00Z",
        "author": {"login": "the-implementer"},
        "reviewThreads": {"nodes": [{
            "isResolved": False, "isOutdated": False, "path": "p",
            "line": 1, "originalLine": 1,
            "comments": {"nodes": [
                {"databaseId": thread_id,
                 "author": {"login": "the-reviewer"},
                 "body": "A finding.", "createdAt":
                 "2026-11-19T00:00:00Z", "diffHunk": "@@",
                 "pullRequestReview": {"state": "CHANGES_REQUESTED"}}]}}]},
        "reviews": {"nodes": []},
        "repo": REPO,
    }


def case_the_holdout_drops_what_it_cannot_date(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        # A pull request merged before the date, one closed without
        # merging (no merge time to date it by), and a lesson whose
        # pull request the findings leave out.
        prs = [pr_record(8, state="MERGED", merged="2026-11-20T00:00:00Z",
                         thread_id=1101),
               pr_record(12, state="CLOSED", merged=None, thread_id=1201)]
        with (data_dir / "prs.jsonl").open("w") as fh:
            for pr in prs:
                fh.write(json.dumps(pr) + "\n")
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        out = run_tool(["findings", str(data_dir)], bin_dir, data_dir)
        if out.returncode != 0:
            fail(failures, "findings: the run failed", out.stderr)
            return
        found = review_loops._read_jsonl(data_dir / "findings.jsonl")
        rows = []
        for finding in found:
            rows.append({
                "key": finding["key"], "repo": REPO,
                "pr": finding["pr"], "kind": "inline", "outcome": "fixed",
                "reviewer": "the-reviewer",
                "lessons": [{"category": "correctness",
                             "severity": "should",
                             "rule": "Forward TERM to the child.",
                             "evidence": "child left running"}]})
        rows.append({
            "key": f"{REPO}#99:inline:9999", "repo": REPO, "pr": "99",
            "kind": "inline", "outcome": "fixed",
            "reviewer": "the-reviewer",
            "lessons": [{"category": "correctness", "severity": "should",
                         "rule": "Forward TERM to the child.",
                         "evidence": "child left running"}]})
        with (data_dir / "lessons.jsonl").open("w") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        reply = json.dumps({"checks": [
            {"check": "Forward TERM to the child.", "members": [0]}]})
        with ModelServer([reply]) as server:
            out = run_tool(["cluster", str(data_dir), "--base",
                            server.base, "--model", "m",
                            "--merged-before", "2026-11-25"],
                           bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "cluster: the holdout run failed",
                     out.stderr)
                return
            if len(server.requests) != 1:
                fail(failures, "cluster: the holdout held more than the "
                      "one datable lesson", f"{len(server.requests)} calls")
        checks = json.loads(
            (data_dir / "checks.json").read_text()).get("correctness", [])
        if len(checks) != 1 or checks[0]["prs"] != 1 \
                or checks[0]["examples"] != ["tooling#8"]:
            fail(failures, "cluster: an undatable lesson was clustered",
                 str(checks))


def case_the_round_table_counts_exactly(failures: list[str]) -> None:
    reviews = {"nodes": [
        {"databaseId": 1, "author": {"login": "the-reviewer"},
         "state": "CHANGES_REQUESTED",
         "submittedAt": "2026-11-20T10:00:00Z", "body": ""},
        {"databaseId": 2, "author": {"login": "the-reviewer"},
         "state": "CHANGES_REQUESTED",
         "submittedAt": "2026-11-20T20:00:00Z", "body": ""}]}
    prs = [{"repo": REPO, "number": 20, "author": {"login": "a"},
            "reviews": reviews}]
    findings, lessons = [], []
    for pr, at, sev in ((1, "2026-11-20T09:00:00Z", "should"),
                        (2, "2026-11-20T15:00:00Z", "should"),
                        (3, "2026-11-20T23:00:00Z", "should"),
                        (4, "2026-11-20T16:00:00Z", "nit")):
        key = f"{REPO}#20:inline:{pr}"
        findings.append({"key": key, "repo": REPO, "pr": "20",
                         "created_at": at})
        lessons.append({
            "key": key, "repo": REPO, "pr": "20", "kind": "inline",
            "outcome": "open", "reviewer": "the-reviewer",
            "lessons": [{"category": "correctness", "severity": sev,
                         "rule": "r", "evidence": "e"}]})
    table = review_loops.round_table(prs, lessons, findings)
    if table["by_round"] != {1: {"correctness": 1},
                             2: {"correctness": 1},
                             3: {"correctness": 1}}:
        fail(failures, "round_table: the rounds were miscounted",
             str(table["by_round"]))


def case_an_idless_finding_is_skipped(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "idless")
        run_tool(["fetch", str(data_dir), "--repo", REPO],
                 bin_dir, data_dir)
        prs = review_loops._read_jsonl(data_dir / "prs.jsonl")
        pr9 = next(r for r in prs if r["number"] == 9)
        pr9["reviewThreads"]["nodes"].append({
            "isResolved": False, "isOutdated": False,
            "path": "bin/tool", "line": 50, "originalLine": 50,
            "comments": {"nodes": [
                {"author": {"login": "the-reviewer"},
                 "body": "A comment with no id at all.",
                 "createdAt": "2026-11-29T03:00:00Z",
                 "diffHunk": "@@", "pullRequestReview":
                     {"state": "COMMENTED"}}]}})
        pr9["reviews"]["nodes"].append({
            "author": {"login": "the-reviewer"}, "state": "COMMENTED",
            "submittedAt": "2026-11-29T04:00:00Z",
            "body": "A long review body that says something a finding "
                    "would key, but it carries no id either, so it is "
                    "skipped and reported like the idless thread "
                    "above."})
        rows, errors = review_loops.build_findings(prs)
        # PR 9's two threads sit on one path: a path-built key would
        # collide here.
        tool_keys = [r["key"] for r in rows
                     if r["path"] == "bin/tool" and r["pr"] == "9"]
        if len(tool_keys) != len(set(tool_keys)):
            fail(failures, "findings: two threads on one path share a "
                  "key", str(tool_keys))
        if not errors or any("no id" not in error for error in errors):
            fail(failures, "findings: the idless thread was skipped "
                  "silently", str(errors))
        if not any("review carried no id" in error for error in errors):
            fail(failures, "findings: the idless review was skipped "
                  "silently", str(errors))
        if len(rows) != 5:
            fail(failures, "findings: the idless thread became a "
                  "record", str(len(rows)))


def case_a_half_written_line_keeps_the_next_record(
        failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        path = Path(tmp_name) / "lessons.jsonl"
        path.write_text('{"key": "half')
        review_loops._append_jsonl(path, [{"key": "whole"}])
        lines = path.read_text().splitlines()
        if len(lines) != 2:
            fail(failures, "append: the next record landed on the "
                  "half-written line", str(lines))
            return
        if json.loads(lines[1])["key"] != "whole":
            fail(failures, "append: the next record was mangled",
                 lines[1])


def case_label_keeps_the_lessons_end_to_end(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        data_dir = Path(tmp_name) / "data"
        data_dir.mkdir()
        finding = {
            "key": f"{REPO}#1:inline:11", "repo": REPO, "pr": "1",
            "kind": "inline", "title": "T", "pr_author": "a", "state":
            "MERGED", "merged_at": "2026-11-01T00:00:00Z", "reviewer":
            "r", "path": "p", "created_at": "2026-11-01T00:00:00Z",
            "body": "b", "hunk": "", "review_state": "COMMENTED",
            "replies": [], "resolved": False, "outcome": "open",
        }
        with (data_dir / "findings.jsonl").open("w") as fh:
            fh.write(json.dumps(finding) + "\n")
        bin_dir = Path(tmp_name) / "bin"
        write_stub_gh(bin_dir)
        reply = ('thinking about \"a brace \" and {"noise": [1, 2]} '
                 'before the answer {"lessons": [{"category": '
                 '"correctness", "severity": "should", "rule": '
                 '"Forward TERM to the child.", "evidence": '
                 '"child left"}]} trailing')
        with ModelServer([reply]) as server:
            out = run_tool(["label", str(data_dir), "--base", server.base,
                            "--model", "m"], bin_dir, data_dir)
            if out.returncode != 0:
                fail(failures, "label: the run failed", out.stderr)
                return
        rows = review_loops._read_jsonl(data_dir / "lessons.jsonl")
        if len(rows) != 1 or len(rows[0].get("lessons", [])) != 1:
            fail(failures, "label: the lesson row was lost",
                 str(rows))
            return
        lesson = rows[0]["lessons"][0]
        if lesson.get("category") != "correctness" \
                or lesson.get("severity") != "should" \
                or lesson.get("rule") != "Forward TERM to the child.":
            # A reply handed to the lesson cleaner as a list stores a
            # single `other`/`nit` placeholder instead.
            fail(failures, "label: the lesson came back mangled",
                 str(lesson))
        if "error" in lesson:
            fail(failures, "label: a well-formed lesson was faulted",
                 str(lesson))


def case_the_reply_json_is_the_last_object(failures: list[str]) -> None:
    thinking = ('thinking about {"a": 1} and braces { then the answer '
                '{"lessons": [{"category": "correctness"}]} trailing')
    got = review_loops.last_json_object(thinking)
    if "lessons" not in got:
        fail(failures, "ask_model: the greedy match reached into the "
              "reasoning text", str(got))
    try:
        review_loops.last_json_object("no object anywhere")
        fail(failures, "ask_model: an object-free reply was accepted")
    except review_loops.LoopError:
        pass


def case_fetch_reports_a_page_cap(failures: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp_name:
        bin_dir, data_dir = fresh(Path(tmp_name), "cap")
        comments = [{"databaseId": 3000 + i,
                     "author": {"login": "the-reviewer"},
                     "body": "c", "createdAt": "2026-11-19T00:00:00Z",
                     "diffHunk": "@@",
                     "pullRequestReview": None} for i in range(60)]
        pr = {"number": 14, "databaseId": 900014, "title": "Wide",
              "state": "MERGED", "createdAt": "2026-11-18T00:00:00Z",
              "mergedAt": "2026-11-19T00:00:00Z",
              "closedAt": "2026-11-19T00:00:00Z",
              "updatedAt": "2026-11-19T00:00:00Z",
              "additions": 1, "deletions": 1,
              "author": {"login": "the-implementer"},
              "reviewThreads": {"nodes": [
                  {"isResolved": False, "isOutdated": False,
                   "path": "p", "line": 1, "originalLine": 1,
                   "comments": {"nodes": comments}}]},
              "reviews": {"nodes": []}}
        page = {"data": {"repository": {"pullRequests": {
            "pageInfo": {"hasNextPage": False}, "nodes": [pr]}}}}
        (data_dir / "gh.json").write_text(
            json.dumps({"pages": [page]}))
        out = run_tool(["fetch", str(data_dir), "--repo", REPO],
                       bin_dir, data_dir)
        if "possibly truncated" not in out.stdout or "14" not in \
                out.stdout:
            fail(failures, "fetch: a connection at its page cap was "
                  "not reported", out.stdout)


CASES = (
    case_the_query_fits_the_api,
    case_a_rerun_keeps_every_key,
    case_a_rerun_fetches_only_prs_closed_since,
    case_an_edited_body_keeps_its_key,
    case_label_skips_what_is_labelled,
    case_a_malformed_lesson_is_annotated,
    case_the_outcome_rule_tells_them_apart,
    case_merged_before_leaves_out_the_day_itself,
    case_stats_reports_the_looped_pr,
    case_a_failed_write_keeps_the_corpus,
    case_label_keeps_the_lessons_end_to_end,
    case_a_check_without_text_keeps_its_members,
    case_a_chunk_without_json_stands_alone,
    case_a_wrong_shape_reply_is_retried,
    case_a_wrong_shape_reply_twice_stands_alone,
    case_a_reply_that_leaves_lessons_out_is_reported,
    case_a_merge_pass_leaves_a_check_out_unchanging_the_count,
    case_a_repeated_member_groups_its_lesson_once,
    case_a_bool_member_is_not_a_lesson_number,
    case_a_textless_check_counts_its_members_as_left_out,
    case_the_gate_selects_every_file_the_suite_reads,
    case_an_unreachable_endpoint_fails_the_run,
    case_the_holdout_drops_what_it_cannot_date,
    case_the_round_table_counts_exactly,
    case_an_idless_finding_is_skipped,
    case_a_half_written_line_keeps_the_next_record,
    case_the_reply_json_is_the_last_object,
    case_fetch_reports_a_page_cap,
    case_the_stub_refuses_an_undeclared_variable,
    case_a_known_pr_is_refreshed_when_newer,
    case_label_says_whether_to_think,
)


def main() -> int:
    failures: list[str] = []
    for case in CASES:
        try:
            case(failures)
        except Exception as exc:  # noqa: BLE001
            fail(failures, f"{case.__name__} raised",
                 f"{type(exc).__name__}: {exc}")
    if failures:
        print("FAIL:")
        for item in failures:
            print(" -", item)
        return 1
    print("PASS the review-loop pipeline: one fetch keyed by GitHub id, "
          "a resumable label, a holdout split before a date, and an "
          "outcome rule a pushback quoting a sha cannot fool")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Pin lane-metrics on fixture leases, session logs, proxy records and PRs.

Each fixture carries a trap the one-off measurement fell into or nearly
did: `usage.jsonl`'s `time` is when a request arrived, z.AI's request ids
and reset times are UTC+8, Pi retries 1302 but stops on 1308, and the
first-pass verdict is the owner's first review, not the merge state.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import lane  # noqa: E402
from roles_fixture import roles_file  # noqa: E402

TOOL = REPO_ROOT / "bin" / "lane-metrics"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "lane-metrics"
WINDOW = ["--since", "2026-11-29T03:00Z", "--until", "2026-11-29T04:00Z"]
PATHS = ["--pi-sessions", str(FIXTURES / "pi-sessions"),
         "--claude-sessions", str(FIXTURES / "claude-sessions"),
         "--usage", str(FIXTURES / "usage.jsonl")]
FILES = ["--leases", str(FIXTURES / "leases.json"),
         "--prs", str(FIXTURES / "prs.json")]


def run(tmp: Path, args: list[str], env: dict | None = None
        ) -> subprocess.CompletedProcess:
    roles = tmp / "roles.toml"
    if not roles.exists():
        roles_file(roles)
    base = {**os.environ, "ROLES_CONFIG": str(roles),
            "LANE_CONFIG": str(tmp / "absent.toml")}
    return subprocess.run([sys.executable, str(TOOL), *args],
                          capture_output=True, text=True,
                          env={**base, **(env or {})}, timeout=60)


def report(tmp: Path, args: list[str], env: dict | None = None,
           failures: list | None = None, name: str = "") -> dict:
    done = run(tmp, [*args, "--json"], env)
    if done.returncode != 0:
        if failures is not None:
            failures.append(f"{name}: exit {done.returncode}: "
                            f"{done.stderr.strip()}")
        return {}
    return json.loads(done.stdout)


def check(failures: list, name: str, got, want) -> None:
    if got != want:
        failures.append(f"{name}: {got!r}, not {want!r}")


def by_lease(rows: list[dict]) -> dict:
    return {row["lease"]: row for row in rows}


# ----- the cases ----------------------------------------------------------------

def test_leases(tmp: Path) -> list[str]:
    """The batch is the profile's leases created in the window."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, "--profile", "fast", *FILES, *PATHS],
                 failures=failures, name="leases")
    check(failures, "leases: ids", [l["id"] for l in out.get("leases", [])],
          [1, 2, 3, 4])
    return failures


def test_pi_session(tmp: Path) -> list[str]:
    """A Pi log: turns, errors by code, the longest retry streak, peak
    context as input + cache read, waiting past two minutes, the tool mix
    and the closing `==>` line, inside the window only."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, *FILES, *PATHS], failures=failures,
                 name="pi")
    row = by_lease(out.get("sessions", [])).get(1, {})
    for key, want in (("turns", 8), ("errors", {"1302": 3, "1308": 1}),
                      ("max_retry_streak", 2), ("peak_context", 11000),
                      ("waiting_min", 51), ("test_only_turns", 1),
                      ("polling_turns", 1), ("test_runs", 1),
                      ("ended_arrow", True),
                      ("tool_calls", {"bash": 4}),
                      ("tokens", {"input": 3600, "output": 380,
                                  "cache_read": 29500})):
        check(failures, f"pi: {key}", row.get(key), want)
    return failures


def test_claude_session(tmp: Path) -> list[str]:
    """A Claude log: a response split across records is one turn and its
    usage counts once, as the dashboard counts it; the z.AI columns stay
    empty."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, *FILES, *PATHS], failures=failures,
                 name="claude")
    row = by_lease(out.get("sessions", [])).get(2, {})
    log = lane.claude_session_log("/wt/repo-102",
                                  "0123456789abcdef0123456789abcdef",
                                  str(FIXTURES / "claude-sessions"))
    os.environ["XDG_STATE_HOME"] = str(tmp / "state")
    dashboard = lane.log_progress(log, 0, 0.0, lane._count_claude_log)
    check(failures, "claude: turns as the dashboard", row.get("turns"),
          dashboard["turns"])
    check(failures, "claude: tokens as the dashboard", row.get("tokens"),
          dashboard["tokens"])
    check(failures, "claude: tool calls as the dashboard",
          row.get("tool_calls"), dashboard["tool_calls"])
    for key, want in (("turns", 3), ("peak_context", 951),
                      ("test_only_turns", 1), ("polling_turns", 1),
                      ("test_runs", 2), ("ended_arrow", True),
                      ("errors", None), ("max_retry_streak", None)):
        check(failures, f"claude: {key}", row.get(key), want)
    return failures


def test_usage(tmp: Path) -> list[str]:
    """`time` is when a request arrived, so a 429 sent while a long request
    runs is at one in flight; the file's completion order changes nothing,
    and another model's records and unreadable lines stay out."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, *FILES, *PATHS], failures=failures,
                 name="usage")
    usage = out.get("usage", {})
    check(failures, "usage: models", sorted(usage), ["glm-x"])
    glm = usage.get("glm-x", {})
    check(failures, "usage: requests", glm.get("requests"), 4)
    check(failures, "usage: in flight", glm.get("in_flight"),
          [{"in_flight": 0, "requests": 1, "429": 1, "rate_429": 100.0},
           {"in_flight": 1, "requests": 3, "429": 1, "rate_429": 33.3}])
    check(failures, "usage: unreadable", out.get("unreadable_usage_lines"), 2)
    series = glm.get("series") or [{}]
    check(failures, "usage: latency p50", series[0].get("latency_p50"), 10.0)
    check(failures, "usage: output per second",
          series[0].get("output_per_s"), 3.0)
    return failures


def test_quota_window(tmp: Path) -> list[str]:
    """The first 1308 is placed by its request id, read as UTC+8, ahead of
    the proxy's own 1308 eight seconds later; the reset is UTC+8 too."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, *FILES, *PATHS], failures=failures,
                 name="quota")
    quota = out.get("usage", {}).get("glm-x", {}).get("quota", {})
    check(failures, "quota", quota, {
        "first_request": "2026-11-29T03:57:00Z",
        "first_quota_error": "2026-11-29T03:57:22Z", "code": "1308",
        "minutes": 0, "requests_before": 3,
        "reset": "2026-11-29T07:22:19Z"})
    return failures


def test_first_pass(tmp: Path) -> list[str]:
    """The first-pass verdict is the owner's first APPROVED or
    CHANGES_REQUESTED: a merged PR the owner first sent back is not an
    approval, and a merged PR the owner never judged is not judged."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, *FILES, *PATHS], failures=failures,
                 name="first pass")
    rows = by_lease(out.get("pr_rows", []))
    check(failures, "first pass: merged, sent back",
          rows.get(1, {}).get("first_pass"), "CHANGES_REQUESTED")
    check(failures, "first pass: its commit",
          rows.get(1, {}).get("first_pass_commit"), "c1")
    check(failures, "first pass: merged, never judged",
          rows.get(3, {}).get("first_pass"), None)
    check(failures, "first pass: owner from roles",
          rows.get(1, {}).get("owner"), "the-owner")
    check(failures, "first pass: by size",
          [(b["size"], b["prs"], b["first_pass_approved"],
            b["first_pass_judged"]) for b in out.get("by_size", [])],
          [("<150", 1, 0, 1), ("150-300", 1, 1, 1), (">300", 1, 0, 0)])
    other = report(tmp, [*WINDOW, *FILES, *PATHS, "--owner", "someone-else"],
                   failures=failures, name="first pass --owner")
    check(failures, "first pass: --owner",
          by_lease(other.get("pr_rows", [])).get(3, {}).get("first_pass"),
          "APPROVED")
    return failures


def test_malformed_pr(tmp: Path) -> list[str]:
    """A PR record with fields of the wrong type comes back noted in its
    place, and its readable review still counts."""
    failures: list[str] = []
    out = report(tmp, [*WINDOW, *FILES, *PATHS], failures=failures,
                 name="malformed")
    row = by_lease(out.get("pr_rows", [])).get(4, {})
    check(failures, "malformed: lines", row.get("lines"), None)
    check(failures, "malformed: files", row.get("files"), None)
    check(failures, "malformed: verdict", row.get("first_pass"), "APPROVED")
    note = row.get("note") or ""
    for part in ("add is '12'", "files is True", "is unreadable"):
        if part not in note:
            failures.append(f"malformed: the note {note!r} lacks {part!r}")
    check(failures, "malformed: rows", len(out.get("pr_rows", [])), 4)
    return failures


def stub_gh(tmp: Path) -> Path:
    """A `gh` answering from files: `pr_<n>.json` for a view, and the
    comment pages for the API; a missing file is a failure."""
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"""#!/usr/bin/env python3
import re, sys
from pathlib import Path
data = Path({str(tmp / 'gh')!r})
args = sys.argv[1:]
if args[:2] == ["pr", "view"]:
    path = data / f"pr_{{args[2]}}.json"
else:
    path = data / f"comments_{{re.search(r'pulls/(\\d+)', args[-1]).group(1)}}.json"
if not path.is_file():
    sys.exit("gh: not found")
sys.stdout.write(path.read_text())
""")
    gh.chmod(0o755)
    data = tmp / "gh"
    data.mkdir()
    (data / "pr_11.json").write_text(json.dumps({
        "state": "MERGED", "createdAt": "2026-11-29T03:20:00Z",
        "mergedAt": "2026-11-29T03:50:00Z", "additions": 100,
        "deletions": 20, "changedFiles": 2, "commits": [{}, {}],
        "reviews": [
            {"author": {"login": "the-owner"}, "state": "COMMENTED",
             "submittedAt": "2026-11-29T03:25:00Z", "commit": {"oid": "c0"}},
            "not a review",
            {"author": 7, "state": ["APPROVED"], "submittedAt": None},
            {"author": {"login": "the-owner"}, "state": "CHANGES_REQUESTED",
             "submittedAt": "2026-11-29T03:30:00Z", "commit": {"oid": "c1"}},
        ]}))
    (data / "comments_11.json").write_text(json.dumps([[{}, {}], [{}]]))
    return bin_dir


def test_gh(tmp: Path) -> list[str]:
    """Read from GitHub, each PR becomes a record `--prs` reads back the
    same; a malformed review is noted, and a PR gh cannot read is noted
    without stopping the others."""
    failures: list[str] = []
    bin_dir = stub_gh(tmp)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    out = report(tmp, [*WINDOW, "--leases", str(FIXTURES / "leases.json"),
                       *PATHS], env, failures, "gh")
    rows = by_lease(out.get("pr_rows", []))
    check(failures, "gh: rows", sorted(rows), [1, 2, 3, 4])
    first = rows.get(1, {})
    for key, want in (("lines", 120), ("commits", 2), ("inline", 3),
                      ("first_pass", "CHANGES_REQUESTED"),
                      ("first_pass_commit", "c1"), ("to_merge_min", 50)):
        check(failures, f"gh: {key}", first.get(key), want)
    if "unreadable" not in (first.get("note") or ""):
        failures.append(f"gh: the malformed review is not noted: "
                        f"{first.get('note')!r}")
    if "not found" not in (rows.get(2, {}).get("note") or ""):
        failures.append(f"gh: the failed read is not noted: "
                        f"{rows.get(2, {}).get('note')!r}")
    saved = tmp / "saved.json"
    saved.write_text(json.dumps(out))
    again = report(tmp, [*WINDOW, "--leases", str(saved), "--prs",
                         str(saved), *PATHS], failures=failures,
                   name="gh rerun")
    check(failures, "gh: a rerun from the saved report",
          again.get("pr_rows"), out.get("pr_rows"))
    return failures


class KeeperStub(BaseHTTPRequestHandler):
    leases: list = []

    def do_GET(self):  # noqa: N802 -- the handler's own name
        if self.headers.get("Authorization") != "Bearer reader":
            self.send_response(401)
            self.end_headers()
            return
        ended = [l for l in self.leases if l["id"] != 2]
        live = [l for l in self.leases if l["id"] == 2]
        body = {"leases": ended} if self.path.startswith("/api/history") \
            else {"leases": live}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def test_keeper(tmp: Path) -> list[str]:
    """Without `--leases`, the leases are the keeper's ended and live ones,
    and the log paths come from `[metrics]` in the lane settings."""
    failures: list[str] = []
    KeeperStub.leases = json.loads((FIXTURES / "leases.json").read_text())
    server = ThreadingHTTPServer(("127.0.0.1", 0), KeeperStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        token = tmp / "token"
        token.write_text("reader\n")
        token.chmod(0o600)
        config = tmp / "lanes.toml"
        config.write_text(f"""tmux_session = "lanes"
[pools]
fast = 2
[profiles.fast]
pool = "fast"
cost = 1
model = "glm-x"
[harnesses.pi]
launch = "pi --session {{session}}"
[keeper]
url = "http://127.0.0.1:{server.server_address[1]}"
token_file = "{token}"
[metrics]
pi_sessions = "{FIXTURES / 'pi-sessions'}"
claude_sessions = "{FIXTURES / 'claude-sessions'}"
usage = "{FIXTURES / 'usage.jsonl'}"
""")
        out = report(tmp, [*WINDOW, "--profile", "fast", "--prs",
                           str(FIXTURES / "prs.json")],
                     {"LANE_CONFIG": str(config)}, failures, "keeper")
    finally:
        server.shutdown()
    check(failures, "keeper: leases", [l["id"] for l in out.get("leases", [])],
          [1, 2, 3, 4])
    check(failures, "keeper: pi log from [metrics]",
          by_lease(out.get("sessions", [])).get(1, {}).get("turns"), 8)
    check(failures, "keeper: usage from [metrics]",
          out.get("usage", {}).get("glm-x", {}).get("requests"), 4)
    return failures


def test_text(tmp: Path) -> list[str]:
    """The tables print without `--json`."""
    failures: list[str] = []
    done = run(tmp, [*WINDOW, *FILES, *PATHS])
    if done.returncode != 0:
        return [f"text: exit {done.returncode}: {done.stderr.strip()}"]
    for title in ("Sessions", "glm-x: in flight at send vs 429",
                  "glm-x: quota window", "Pull requests",
                  "Outcome by diff size"):
        if title not in done.stdout:
            failures.append(f"text: no {title!r} table")
    return failures


CASES = [
    ("leases", test_leases),
    ("pi-session", test_pi_session),
    ("claude-session", test_claude_session),
    ("usage", test_usage),
    ("quota-window", test_quota_window),
    ("first-pass", test_first_pass),
    ("malformed-pr", test_malformed_pr),
    ("gh", test_gh),
    ("keeper", test_keeper),
    ("text", test_text),
]


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as t:
        for name, case in CASES:
            directory = Path(t) / name
            directory.mkdir()
            failures.extend(case(directory))
    if failures:
        print("FAIL:")
        for failure in failures:
            print(" -", failure)
        return 1
    print(f"PASS {len(CASES)} lane-metrics cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())

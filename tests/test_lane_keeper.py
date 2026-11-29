#!/usr/bin/env python3
"""Pin the lane keeper: one owner for the record, and a dashboard that shows it.

The record is what every lane is counted by, so the tool that writes it
must not be the lane. The service owns the database, and a token's role
decides what a request may do: a reader asks, a reporter says what a
lane's pane shows, a writer changes the record.

The claim's own rules stay where they were, so two callers racing for
the last unit of a pool still get one winner, and a claim for an issue
that is already leased is refused and names the holder.

Every case starts the service on 127.0.0.1 with port 0, in a thread, and
talks to it over loopback with urllib.
"""
import hashlib
import json
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import lane  # noqa: E402
import lane_keeper  # noqa: E402

# The tokens the cases use. The settings hold their digests.
TOKENS = {"writer": "writer-token", "reporter": "reporter-token",
          "reader": "reader-token"}

# The repository the lanes are for.
REPO = "stickythistle/tooling"

# The moment the windowed history is read at. A case that reads a
# window pins it, so the window it reads is the one it wrote down and
# not the wall clock's.
NOW = 1_700_000_000.0


def digest(token: str) -> str:
    """The digest the settings hold for a token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class World:
    """One case's service: the settings, the record and the server."""

    def __init__(self, tmp: Path, pool_size: int = 1, tls: bool = False):
        self.tmp = tmp
        self.db = tmp / "lanes.db"
        self.config = tmp / "lane-keeper.toml"
        self.cert = tmp / "cert.pem"
        self.key = tmp / "key.pem"
        if tls:
            self.cert, self.key = make_cert(tmp)
        self.write_config(pool_size, tls)
        self.settings = lane_keeper.load_settings(self.config)
        # The moment the record is read at. A case that reads a window
        # pins it, so the service reads the moment the case wrote down.
        self.now = None
        self.keeper = lane_keeper.Keeper(self.settings, clock=self._moment)
        self.server = lane_keeper.make_server(self.settings, self.keeper)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                        daemon=True)
        self.thread.start()

    def _moment(self) -> float:
        """The moment the case pinned, or the wall clock's."""
        return time.time() if self.now is None else self.now

    def write_config(self, pool_size: int, tls: bool) -> None:
        """The settings file."""
        lines = [f"database = \"{self.db}\"", "",
                 "[listen]", "host = \"127.0.0.1\"", "port = 0", "",
                 "[pools]",
                 f"minimax = {pool_size}", "", "[profiles.minimax]",
                 "pool = \"minimax\"", "cost = 1", "model = \"MiniMax\"", "",
                 "[profiles.big]",
                 "pool = \"minimax\"", f"cost = {pool_size + 1}",
                 "model = \"Big\"", ""]
        for role, token in TOKENS.items():
            lines.append("[[tokens]]")
            lines.append(f"role = \"{role}\"")
            lines.append(f"sha256 = \"{digest(token)}\"")
            lines.append("")
        if tls:
            lines.append("[tls]")
            lines.append(f"cert = \"{self.cert}\"")
            lines.append(f"key = \"{self.key}\"")
            lines.append("")
        self.config.write_text("\n".join(lines))

    def close(self) -> None:
        """Stop the server."""
        self.server.shutdown()
        self.server.server_close()

    def call(self, path: str, token: str | None = None, method: str = "GET",
             body: dict | None = None, scheme: str = "http",
             context: ssl.SSLContext | None = None,
             port: int | None = None) -> tuple[int, str]:
        """One request, and the answer."""
        url = f"{scheme}://127.0.0.1:{port or self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30,
                                        context=context) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def claim_body(self, issue: int = 5, window: str | None = None,
                   repo: str = REPO, **extra) -> dict:
        """What a claim asks for."""
        body = {
            "repo": repo,
            "issue": issue,
            "harness": "hermes",
            "profile": "minimax",
            "branch": f"lane/{issue}",
            "base": "origin/main",
            "worktree": str(self.tmp / "wt" / f"tooling-{issue}"),
            "clone": str(self.tmp / "clone"),
            "tmux_session": "0",
            "window": window or f"tooling-{issue}",
            "session": "coord-a",
            "harness_session": "abc123",
        }
        body.update(extra)
        return body

    def claim(self, issue: int = 5, **extra) -> tuple[int, str]:
        """A claim, as the writer makes it."""
        return self.call("/api/claim", token=TOKENS["writer"], method="POST",
                         body=self.claim_body(issue, **extra))


# ----- the cases ------------------------------------------------------------

def test_no_token(world: World) -> list[str]:
    """A request without a token, or with an unknown one, is 401."""
    failures = []
    endpoints = [("/", "GET", None),
                 ("/api/now", "GET", None),
                 ("/api/history", "GET", None),
                 ("/api/claim", "POST", world.claim_body()),
                 ("/api/lease/1/state", "POST", {"state": "idle"})]
    for path, method, body in endpoints:
        for token in (None, "a-token-nobody-has"):
            status, answer = world.call(path, token=token, method=method,
                                        body=body)
            if status != 401:
                failures.append(f"no token: {method} {path} with the token "
                                f"{token!r} answered {status}, not 401: "
                                f"{answer[:120]!r}")
    return failures


def test_reader(world: World) -> list[str]:
    """A reader may ask, and may not change."""
    failures = []
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"reader: GET /api/now answered {status}, not 200: "
                        f"{answer[:120]!r}")
    status, answer = world.call("/api/claim", token=TOKENS["reader"],
                                method="POST", body=world.claim_body())
    if status != 403:
        failures.append(f"reader: POST /api/claim answered {status}, not 403: "
                        f"{answer[:120]!r}")
    status, answer = world.call("/api/lease/1/release", token=TOKENS["reader"],
                                method="POST", body={})
    if status != 403:
        failures.append(f"reader: POST a release answered {status}, not 403: "
                        f"{answer[:120]!r}")
    return failures


def test_reporter(world: World) -> list[str]:
    """A reporter says what a lane's pane shows, and nothing else."""
    failures = []
    status, answer = world.claim()
    if status != 200:
        return [f"reporter: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]

    status, answer = world.call(f"/api/lease/{lease}/state",
                                token=TOKENS["reporter"], method="POST",
                                body={"state": "idle"})
    if status != 200:
        failures.append(f"reporter: the state of a live lease answered "
                        f"{status}, not 200: {answer[:120]!r}")

    status, answer = world.call(f"/api/lease/{lease}/release",
                                token=TOKENS["writer"], method="POST", body={})
    if status != 200:
        failures.append(f"reporter: the release answered {status}, not 200: "
                        f"{answer[:120]!r}")

    status, answer = world.call(f"/api/lease/{lease}/state",
                                token=TOKENS["reporter"], method="POST",
                                body={"state": "idle"})
    if status != 409:
        failures.append(f"reporter: the state of a released lease answered "
                        f"{status}, not 409: {answer[:120]!r}")

    status, answer = world.call("/api/claim", token=TOKENS["reporter"],
                                method="POST", body=world.claim_body(issue=6))
    if status != 403:
        failures.append(f"reporter: POST /api/claim answered {status}, not "
                        f"403: {answer[:120]!r}")
    return failures


def test_race(world: World) -> list[str]:
    """Two claims for the last unit of a pool: one wins, one is refused."""
    failures = []
    answers = []
    lock = threading.Lock()

    def claim(issue: int) -> None:
        status, answer = world.claim(issue)
        with lock:
            answers.append((status, answer))

    threads = [threading.Thread(target=claim, args=(issue,))
               for issue in (5, 6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    statuses = sorted(status for status, _ in answers)
    if statuses != [200, 409]:
        failures.append(f"race: the two claims answered {statuses}, not one "
                        f"200 and one 409")
        return failures
    refused = [answer for status, answer in answers if status == 409]
    payload = json.loads(refused[0])
    if payload.get("key") != "pool":
        failures.append(f"race: the refusal does not name the pool: {payload!r}")
    if "detail" not in payload:
        failures.append(f"race: the refusal carries no detail: {payload!r}")
    return failures


def test_same_issue(world: World) -> list[str]:
    """A claim for an issue that is leased is refused, and names the holder."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"same issue: the first claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    status, answer = world.claim(issue=5, window="tooling-5-again",
                                 worktree=str(world.tmp / "wt" / "again"))
    if status != 409:
        failures.append(f"same issue: the second claim answered {status}, not "
                        f"409: {answer[:120]!r}")
        return failures
    payload = json.loads(answer)
    if payload.get("key") != "lease":
        failures.append(f"same issue: the refusal does not name the lease: "
                        f"{payload!r}")
    if str(lease) not in payload.get("detail", ""):
        failures.append(f"same issue: the refusal does not name the holder: "
                        f"{payload!r}")
    return failures


def test_default_branch(world: World) -> list[str]:
    """A claim that names no branch gets the one the record names."""
    failures = []
    body = world.claim_body(issue=5)
    body.pop("branch")
    status, answer = world.call("/api/claim", token=TOKENS["writer"],
                                method="POST", body=body)
    if status != 200:
        failures.append(f"default branch: the claim answered {status}, not "
                        f"200: {answer[:120]!r}")
        return failures
    payload = json.loads(answer)
    if not payload.get("branch"):
        failures.append(f"default branch: the claim names no branch: "
                        f"{payload!r}")
    return failures


def test_history(world: World) -> list[str]:
    """A finished lane is history: its outcome, its pull request, and when."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"history: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    status, answer = world.call(f"/api/lease/{lease}/finish",
                                token=TOKENS["writer"], method="POST",
                                body={"outcome": "merged", "pr": 12,
                                      "pr_state": "MERGED"})
    if status != 200:
        failures.append(f"history: the finish answered {status}, not 200: "
                        f"{answer[:120]!r}")
    status, answer = world.call("/api/history", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"history: GET /api/history answered {status}, not "
                        f"200: {answer!r}")
        return failures
    records = json.loads(answer)["leases"]
    if len(records) != 1:
        failures.append(f"history: the history holds {len(records)} leases, "
                        f"not one: {records!r}")
        return failures
    record = records[0]
    if record.get("outcome") != "merged":
        failures.append(f"history: the lease does not read as merged: "
                        f"{record!r}")
    if record.get("pr") != 12:
        failures.append(f"history: the lease records no pull request: "
                        f"{record!r}")
    if record.get("pr_state") != "MERGED":
        failures.append(f"history: the lease records no pull request state: "
                        f"{record!r}")
    if not record.get("finished_at"):
        failures.append(f"history: the lease records no finishing time: "
                        f"{record!r}")
    # A lane that ends twice keeps the ending it was given.
    status, answer = world.call(f"/api/lease/{lease}/finish",
                                token=TOKENS["writer"], method="POST",
                                body={"outcome": "abandoned", "pr": 13,
                                      "pr_state": "CLOSED"})
    if status != 200:
        failures.append(f"history: the second finish answered {status}, not "
                        f"200: {answer[:120]!r}")
    records = json.loads(world.call("/api/history", token=TOKENS["reader"])[1])["leases"]
    if records and records[0].get("outcome") != "merged":
        failures.append(f"history: the second ending replaced the first: "
                        f"{records[0]!r}")
    return failures


def history_of(page: str) -> str:
    """The history part of a page."""
    start = page.find('<section id="history">')
    if start < 0:
        return ""
    end = page.find("</section>", start)
    return page[start:end]


def finished_lane(world: World, lease_id: int, issue: int,
                  finished_at: float) -> int:
    """A lane that ended at the moment the case wrote down."""
    conn = lane.open_db(world.db)
    conn.execute(
        "INSERT INTO leases (id, repo, issue, harness, profile, model, "
        "pool, cost, branch, base, worktree, clone, tmux_session, window, "
        "session, state, state_since, created_at, finished_at, outcome) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (lease_id, REPO, issue, "hermes", "minimax", "MiniMax", "minimax", 1,
         f"lane/{issue}", "origin/main", str(world.tmp / "wt" / str(issue)),
         str(world.tmp / "clone"), "0", f"tooling-{issue}", "coord-a",
         lane.RELEASED, finished_at, finished_at - 100.0, finished_at,
         "merged"))
    conn.close()
    return lease_id


def test_history_window(world: World) -> list[str]:
    """The history shows the last seven days, and `?days` widens the window.

    The lanes carry the finishing times this case wrote down, and the
    service reads the clock this case gave it, so the window it reads is
    the one written down and not the wall clock's.
    """
    failures = []
    world.now = NOW
    old = finished_lane(world, 901, 101, NOW - 8 * 86400)
    recent = finished_lane(world, 902, 102, NOW - 6 * 86400)

    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"history window: GET / answered {status}, not 200: "
                f"{page[:120]!r}"]
    history = history_of(page)
    if "History · last 7 days</h2>" not in history:
        failures.append("history window: the page does not name the window: "
                        f"{history[:120]!r}")
    if f">{old}</td>" in history:
        failures.append("history window: a lane that ended 8 days ago is on "
                        "the default page")
    if f">{recent}</td>" not in history:
        failures.append("history window: a lane that ended 6 days ago is "
                        "missing from the default page")

    status, page = world.call("/?days=14", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"history window: GET /?days=14 answered {status}, "
                        f"not 200: {page[:120]!r}")
    else:
        history = history_of(page)
        if "History · last 14 days</h2>" not in history:
            failures.append("history window: the page does not name the "
                            f"window: {history[:120]!r}")
        if f">{old}</td>" not in history:
            failures.append("history window: a lane that ended 8 days ago is "
                            "missing from a 14 day window")

    status, page = world.call("/?days=1", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"history window: GET /?days=1 answered {status}, not "
                        f"200: {page[:120]!r}")
    elif "History · last 1 day</h2>" not in history_of(page):
        failures.append("history window: a window of one day does not read as "
                        f"one day: {history_of(page)[:120]!r}")

    # The JSON history reaches every finished lane, the window and all.
    status, answer = world.call("/api/history", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"history window: GET /api/history answered {status}, "
                        f"not 200: {answer[:120]!r}")
    else:
        ids = [lease["id"] for lease in json.loads(answer)["leases"]]
        if old not in ids:
            failures.append("history window: the JSON history lost a lane "
                            f"that ended 8 days ago: {ids}")

    # A days the service cannot read is refused the way a limit is.
    status, answer = world.call("/?days=seven", token=TOKENS["reader"])
    if status != 400:
        failures.append(f"history window: GET /?days=seven answered {status}, "
                        f"not 400: {answer[:120]!r}")
    status, answer = world.call("/?limit=seven", token=TOKENS["reader"])
    if status != 400:
        failures.append(f"history window: GET /?limit=seven answered {status}, "
                        f"not 400: {answer[:120]!r}")

    # A days out of range is bounded, the way a limit is.
    status, page = world.call("/?days=0", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"history window: GET /?days=0 answered {status}, not "
                        f"200: {page[:120]!r}")
    elif "History · last 1 day</h2>" not in history_of(page):
        failures.append("history window: ?days=0 is not bounded to one day: "
                        f"{history_of(page)[:120]!r}")
    status, page = world.call("/?days=1000", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"history window: GET /?days=1000 answered {status}, "
                        f"not 200: {page[:120]!r}")
    elif "History · last 365 days</h2>" not in history_of(page):
        failures.append("history window: ?days=1000 is not bounded to 365 "
                        f"days: {history_of(page)[:120]!r}")
    return failures


def test_dashboard(world: World) -> list[str]:
    """The dashboard shows both sections, and escapes what the record holds."""
    failures = []
    status, answer = world.claim(issue=5,
                                 window="<script>alert(1)</script>")
    if status != 200:
        return [f"dashboard: the claim failed: {answer!r}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"dashboard: GET / answered {status}, not 200: "
                        f"{page[:120]!r}")
        return failures
    for section in ("id=\"now\"", "id=\"history\""):
        if section not in page:
            failures.append(f"dashboard: the page has no {section} section")
    if "&lt;script&gt;" not in page:
        failures.append("dashboard: the window name is not escaped")
    if "<script>alert" in page:
        failures.append("dashboard: the page carries the window name's own "
                        "script tag")
    if "http-equiv=\"refresh\"" not in page:
        failures.append("dashboard: the page does not refresh itself")
    if "<link rel=\"icon\" href=\"data:image/svg+xml," not in page:
        failures.append("dashboard: the page has no inline favicon")
    if "<title>1 live · lanes</title>" not in page:
        failures.append("dashboard: the title carries no live count: "
                         f"{page[:200]!r}")
    if "class=\"pill s-busy\"" not in page:
        failures.append("dashboard: a busy lease wears no state class")
    # A single response, no external resource: anything the page pulls in
    # is a request the stdlib server never made.
    for tag in ("src=\"http", "stylesheet", "<script"):
        if tag in page:
            failures.append(f"dashboard: the page asks for {tag!r}")
    # The page changes nothing: a write on it is refused.
    status, answer = world.call("/", token=TOKENS["writer"], method="POST",
                                body={})
    if status != 405:
        failures.append(f"dashboard: POST / answered {status}, not 405: "
                        f"{answer[:120]!r}")
    return failures


def now_of(page: str) -> str:
    """The now part of a page."""
    start = page.find('<section id="now">')
    if start < 0:
        return ""
    end = page.find("</section>", start)
    return page[start:end]


def test_progress_cells(world: World) -> list[str]:
    """The stats a reporter sends show as cells, and outlive the lease.

    A live lane carries a progress cell, a finished lane its final
    numbers, and a lane whose sources said nothing carries a dash.
    """
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"progress cells: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    stats = {"commits": 3, "files": 2, "inserted": 120, "deleted": 8,
             "turns": 41, "tool_calls": {"bash": 20, "edit": 5},
             "last_tool": "bash", "last_tool_age": 120,
             "tokens": {"input": 900, "output": 300, "cache_read": 100},
             "context_fill": 18,
             "checks": {"pass": 5, "fail": 1, "pending": 0, "skipped": 2}}
    status, answer = world.call(f"/api/lease/{lease}/state",
                                token=TOKENS["reporter"], method="POST",
                                body={"state": "idle", "stats": stats})
    if status != 200:
        failures.append(f"progress cells: the state answered {status}, not "
                        f"200: {answer[:120]!r}")
    status, answer = world.call(f"/api/lease/{lease}", token=TOKENS["reader"])
    record = json.loads(answer)
    if record.get("stats") != stats:
        failures.append(f"progress cells: the lease holds no stats object: "
                        f"{record.get('stats')!r}")
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"progress cells: GET / answered {status}, not 200: "
                        f"{page[:120]!r}")
        return failures
    live = now_of(page)
    for part in ("3 commits", "+120/−8", "41 turns", "ctx 18%",
                 "checks 5/6 (1 failing) 2 skipped", "last: bash 2m"):
        if part not in live:
            failures.append(f"progress cells: the live cell does not show "
                            f"{part!r}")
    status, answer = world.call(f"/api/lease/{lease}/finish",
                                token=TOKENS["writer"], method="POST",
                                body={"outcome": "merged", "pr": 12,
                                      "pr_state": "MERGED"})
    if status != 200:
        failures.append(f"progress cells: the finish answered {status}, not "
                        f"200: {answer[:120]!r}")
    status, page = world.call("/", token=TOKENS["reader"])
    history = history_of(page)
    for part in ("3 commits", "41 turns", "1,300 tokens"):
        if part not in history:
            failures.append(f"progress cells: the final cell does not show "
                            f"{part!r}")
    # A lane whose sources said nothing carries a dash, not a blank.
    status, answer = world.claim(issue=6)
    if status == 200:
        second = json.loads(answer)["lease"]
        world.call(f"/api/lease/{second}/state", token=TOKENS["reporter"],
                   method="POST", body={"state": "busy"})
        status, page = world.call("/", token=TOKENS["reader"])
        if '<span class="muted">-</span>' not in now_of(page):
            failures.append("progress cells: a lane with no stats shows no "
                            "dash")
    return failures


def test_stats_refusal(world: World) -> list[str]:
    """A stat the endpoint cannot read is refused, and an old row renders.

    The reporter is the only writer of the stats, but the page is read
    by everybody: a value that fails the rule never reaches the record,
    and a row from before it still renders as dashes.
    """
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"stats refusal: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    path = f"/api/lease/{lease}/state"
    good = {"commits": 3, "turns": 41, "last_tool": "bash",
            "last_tool_age": 120, "tokens": {"input": 900, "output": 300,
                                             "cache_read": 100},
            "checks": {"pass": 5, "fail": 1, "pending": 0, "skipped": 0}}
    for name, stats in (
            ("a string count", {**good, "commits": "three"}),
            ("a negative count", {**good, "turns": -1}),
            ("a long tool name", {**good, "last_tool": "x" * 65}),
            ("a string check", {**good, "checks": {"pass": "lots"}}),
            ("an unknown token", {**good, "tokens": {"input": 1, "spend": 2}}),
            ("a boolean", {**good, "files": True}),
            ("not an object", [3, "commits"])):
        status, answer = world.call(path, token=TOKENS["reporter"],
                                    method="POST",
                                    body={"state": "idle", "stats": stats})
        if status != 400:
            failures.append(f"stats refusal: {name} was answered {status}, "
                            f"not 400: {answer[:120]!r}")
        elif "stats" not in answer:
            failures.append(f"stats refusal: {name} was refused without "
                            f"naming the field: {answer[:120]!r}")
    status, answer = world.call(path, token=TOKENS["reporter"], method="POST",
                                body={"state": "idle", "stats": good})
    if status != 200:
        failures.append(f"stats refusal: the stats that hold were answered "
                        f"{status}, not 200: {answer[:120]!r}")
    # A row written before the rule still renders: a non-count value
    # shows as a dash, and the page answers.
    conn = sqlite3.connect(f"file:{world.db}?mode=rw", uri=True, timeout=30)
    conn.execute("UPDATE leases SET stats = ? WHERE id = ?",
                 (json.dumps({"commits": "three", "turns": "many",
                              "last_tool": 7,
                              "tokens": {"input": "x", "output": 1,
                                         "cache_read": 1},
                              "checks": {"pass": "lots", "fail": 1,
                                         "pending": 0, "skipped": 0}}),
                  lease))
    conn.close()
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"stats refusal: GET / answered {status}, not 200: "
                        f"{page[:120]!r}")
    elif "three" in page or "many" in page:
        failures.append("stats refusal: the page renders a value that is "
                        "not a count")
    return failures


def test_tls(world: World) -> list[str]:
    """With a certificate and a key, the service answers HTTPS."""
    failures = []
    cert, key = world.cert, world.key
    settings = replace(lane_keeper.load_settings(world.config),
                       cert=cert, key=key)
    server = lane_keeper.make_server(settings)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        context = ssl.create_default_context(cafile=str(cert))
        request = urllib.request.Request(
            f"https://127.0.0.1:{port}/api/now", method="GET")
        request.add_header("Authorization", f"Bearer {TOKENS['reader']}")
        with urllib.request.urlopen(request, timeout=30,
                                    context=context) as response:
            status = response.status
            body = response.read().decode("utf-8")
        if status != 200:
            failures.append(f"tls: the answer over HTTPS was {status}, not 200")
        if "leases" not in body:
            failures.append(f"tls: the answer over HTTPS is not the record: "
                            f"{body!r}")
    except Exception as exc:  # noqa: BLE001 -- the case reports it
        failures.append(f"tls: the service did not answer over HTTPS: {exc}")
    finally:
        server.shutdown()
        server.server_close()
    return failures


def make_cert(tmp: Path) -> tuple[Path, Path]:
    """A certificate and a key for 127.0.0.1, made by openssl."""
    if shutil.which("openssl") is None:
        raise RuntimeError("openssl is not on PATH")
    cert = tmp / "tls-cert.pem"
    key = tmp / "tls-key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True)
    return cert, key


MAIN_SCHEMA = """
CREATE TABLE leases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    harness TEXT NOT NULL,
    profile TEXT NOT NULL,
    model TEXT NOT NULL,
    pool TEXT NOT NULL,
    cost INTEGER NOT NULL,
    branch TEXT NOT NULL,
    base TEXT NOT NULL,
    base_sha TEXT NOT NULL DEFAULT '',
    worktree TEXT NOT NULL,
    clone TEXT NOT NULL,
    tmux_session TEXT NOT NULL,
    window TEXT NOT NULL,
    window_opened_at REAL NOT NULL DEFAULT 0,
    session TEXT NOT NULL,
    harness_session TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    state_since REAL NOT NULL,
    created_at REAL NOT NULL,
    finished_at REAL,
    outcome TEXT,
    pr INTEGER,
    pr_state TEXT
);
CREATE INDEX IF NOT EXISTS leases_by_state ON leases(state);
CREATE INDEX IF NOT EXISTS leases_by_pool ON leases(pool);
"""


def main_database(path: Path) -> None:
    """A database as the record was before it grew a queue.

    The tables and the columns are the ones it had then: the migration
    has to add what it grew since, and every row in it has to stay
    readable.
    """
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.executescript(MAIN_SCHEMA)
    for number, state in ((1, "busy"), (2, "released")):
        conn.execute(
            "INSERT INTO leases (id, repo, issue, harness, profile, model, "
            "pool, cost, branch, base, worktree, clone, tmux_session, "
            "window, session, harness_session, state, state_since, "
            "created_at, finished_at, outcome) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (number, REPO, 100 + number, "hermes", "minimax", "MiniMax",
             "minimax", 1, f"lane/{100 + number}-{number}", "origin/main",
             f"/wt/tooling-{100 + number}", "/clone", "0",
             f"tooling-{100 + number}", "coord-a", "abc123", state, 1.0, 1.0,
             2.0 if state == "released" else None,
             "released" if state == "released" else None))
    conn.close()


def old_database(path: Path, count: int = 2) -> None:
    """A database from before the keeper owned the record.

    It carries the columns it had then: the ones the record grew since
    are missing, and the import has to fill them.
    """
    conn = lane.open_db(path)
    for number in range(1, count + 1):
        conn.execute(
            "INSERT INTO leases (id, repo, issue, harness, profile, model, "
            "pool, cost, branch, base, worktree, clone, tmux_session, "
            "window, session, state, state_since, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (number, REPO, 100 + number, "hermes", "minimax", "MiniMax",
             "minimax", 1, f"lane/{100 + number}-{number}", "origin/main",
             f"/wt/tooling-{100 + number}", "/clone", "0",
             f"tooling-{100 + number}", "coord-a", "released", 1.0, 1.0))
    conn.execute("ALTER TABLE leases DROP COLUMN window_opened_at")
    conn.execute("ALTER TABLE leases DROP COLUMN harness_session")
    conn.close()


def test_import(world: World) -> list[str]:
    """An old database is imported once, and the ids are kept.

    The history the old database holds continues where it left off: a
    lease keeps its number, so the record is one record and not two.
    """
    failures = []
    old = world.tmp / "old-lanes.db"
    old_database(old)
    command = [str(REPO_ROOT / "bin" / "lane-keeper"), "--config",
               str(world.config), "--import", str(old)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        return [f"import: the import failed: {result.stderr.strip()!r}"]
    status, answer = world.call("/api/history", token=TOKENS["reader"])
    if status != 200:
        return [f"import: the history answered {status}, not 200: {answer!r}"]
    records = {record["id"]: record
               for record in json.loads(answer)["leases"]}
    for number in (1, 2):
        if number not in records:
            failures.append(f"import: lease {number} did not come across: "
                            f"{records}")
        elif records[number].get("issue") != 100 + number:
            failures.append(f"import: lease {number} carries another "
                            f"issue: {records[number]}")
        elif records[number].get("harness_session") != "":
            failures.append(f"import: lease {number} carries a session id "
                            f"the old database did not have: {records[number]}")
    again = subprocess.run(command, capture_output=True, text=True)
    if again.returncode == 0:
        failures.append("import: a second import was allowed")
    elif "already" not in again.stderr:
        failures.append("import: the refusal did not say why: "
                        f"{again.stderr.strip()!r}")
    return failures


def test_single_lease(world: World) -> list[str]:
    """One lease is read on its own, and a lease that is gone says so."""
    failures = []
    status, answer = world.claim()
    if status != 200:
        return [f"single lease: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    status, answer = world.call(f"/api/lease/{lease}", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"single lease: the read answered {status}, not 200: "
                        f"{answer[:120]!r}")
    elif json.loads(answer).get("id") != lease:
        failures.append("single lease: the answer is not the lease: "
                        f"{answer[:120]!r}")
    status, answer = world.call("/api/lease/9999", token=TOKENS["reader"])
    if status != 404:
        failures.append(f"single lease: a lease that is gone answered "
                        f"{status}, not 404: {answer[:120]!r}")
    return failures


def test_state_pr(world: World) -> list[str]:
    """The state a reporter sends carries the pull request with it.

    The keeper cannot reach the forge, so the reporter is the only one
    that can say which pull request a lane carries.
    """
    failures = []
    status, answer = world.claim()
    if status != 200:
        return [f"state pr: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    status, answer = world.call(f"/api/lease/{lease}/state",
                                token=TOKENS["reporter"], method="POST",
                                body={"state": "idle", "pr": 12,
                                      "pr_state": "MERGED"})
    if status != 200:
        failures.append(f"state pr: the state answered {status}, not 200: "
                        f"{answer[:120]!r}")
    status, answer = world.call(f"/api/lease/{lease}", token=TOKENS["reader"])
    record = json.loads(answer)
    if record.get("pr") != 12:
        failures.append(f"state pr: the lease records no pull request: "
                        f"{record!r}")
    if record.get("pr_state") != "MERGED":
        failures.append(f"state pr: the lease records no pull request "
                        f"state: {record!r}")
    return failures


def queue_body(world: World, issue: int, percent: int = 100) -> dict:
    """What an enqueue asks the keeper for."""
    body = world.claim_body(issue=issue)
    body["queue_percent"] = percent
    return body


def hold_place(world: World, issue: int) -> int:
    """A lease that holds a place, written into the record.

    A lane that stopped long ago still holds its issue: it took no unit
    with it, and the request waiting for that issue cannot start.
    """
    conn = sqlite3.connect(world.db, isolation_level=None, timeout=30)
    cursor = conn.execute(
        "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
        "cost, branch, base, worktree, clone, tmux_session, window, "
        "session, state, state_since, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (REPO, issue, "hermes", "minimax", "MiniMax", "minimax", 1,
         f"lane/{issue}", "origin/main", f"/wt/tooling-{issue}", "/clone",
         "0", f"tooling-{issue}", "coord-a", "stopped", time.time() - 3600,
         time.time()))
    lease = int(cursor.lastrowid)
    conn.close()
    return lease


def test_queue(world: World) -> list[str]:
    """A pool that is full takes a request, and the release that frees the
    unit promotes it."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"queue: the claim failed: {answer!r}"]
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 6))
    if status != 200:
        return [f"queue: the enqueue failed: {answer!r}"]
    payload = json.loads(answer)
    if payload.get("status") != "queued":
        failures.append(f"queue: the request was not recorded: {answer!r}")
    elif payload.get("position") != 1:
        failures.append(f"queue: the request has no position: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    waiting = json.loads(answer).get("queue") or []
    if len(waiting) != 1 or waiting[0].get("issue") != 6:
        failures.append(f"queue: the request is not in the record: {answer!r}")
    # a plain claim is refused while a request waits for the unit
    status, answer = world.call("/api/claim", token=TOKENS["writer"],
                                method="POST", body=world.claim_body(issue=7))
    if status != 409:
        failures.append(f"queue: a plain claim took the unit a request was "
                        f"waiting for: {answer!r}")
    elif json.loads(answer).get("key") != "queue":
        failures.append(f"queue: the refusal does not name the queue: "
                        f"{answer!r}")
    # the release promotes the request, and the lease holds the unit
    status, answer = world.call("/api/lease/1/release", token=TOKENS["writer"],
                                method="POST", body={})
    if status != 200:
        failures.append(f"queue: the release failed: {answer!r}")
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1:
        failures.append(f"queue: the release did not promote the request: "
                        f"{answer!r}")
    elif promoted[0].get("state") != "starting":
        failures.append(f"queue: the promoted lease is not starting: "
                        f"{answer!r}")
    elif promoted[0].get("issue") != 6:
        failures.append(f"queue: another request was promoted: {answer!r}")
    status, answer = world.call("/api/claim", token=TOKENS["writer"],
                                method="POST", body=world.claim_body(issue=7))
    if status != 409:
        failures.append(f"queue: a claim took the unit of a starting lease: "
                        f"{answer!r}")
    return failures


def test_queue_depth(world: World) -> list[str]:
    """The queue holds as many requests as the pool has units, and refuses
    the one past it."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"queue depth: the claim failed: {answer!r}"]
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 6))
    if status != 200:
        failures.append(f"queue depth: the enqueue failed: {answer!r}")
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 7))
    if status != 409:
        failures.append(f"queue depth: a request past the depth was "
                        f"accepted: {answer!r}")
    elif "request" not in json.loads(answer).get("detail", ""):
        failures.append(f"queue depth: the refusal names no holder: "
                        f"{answer!r}")
    return failures


def test_queue_percent(world: World) -> list[str]:
    """The depth is a percentage of the pool, rounded down."""
    failures = []
    for issue in range(5, 9):
        status, answer = world.claim(issue=issue)
        if status != 200:
            return [f"queue percent: the claim failed: {answer!r}"]
    accepted = 0
    for issue in range(9, 13):
        status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                    method="POST",
                                    body=queue_body(world, issue, 50))
        if status == 200:
            accepted += 1
            continue
        break
    if accepted != 2:
        failures.append(f"queue percent: the queue held {accepted} requests, "
                        f"not two")
    return failures


def test_queue_order(world: World) -> list[str]:
    """The requests start in the order they were queued."""
    failures = []
    for issue in (5, 6):
        status, answer = world.claim(issue=issue)
        if status != 200:
            return [f"queue order: the claim failed: {answer!r}"]
    for issue in (7, 8):
        status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                    method="POST",
                                    body=queue_body(world, issue))
        if status != 200:
            failures.append(f"queue order: the enqueue failed: {answer!r}")
    # the pool is full: nothing is promoted until a unit is free
    status, answer = world.call("/api/promote", token=TOKENS["writer"],
                                method="POST", body={})
    promoted = json.loads(answer).get("leases") or []
    if promoted:
        failures.append(f"queue order: a request was promoted with no unit "
                        f"free: {answer!r}")
    # the release that frees a unit promotes the oldest request
    status, answer = world.call("/api/lease/1/release", token=TOKENS["writer"],
                                method="POST", body={})
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1 or promoted[0].get("issue") != 7:
        failures.append(f"queue order: the wrong request was promoted: "
                        f"{answer!r}")
    status, answer = world.call("/api/lease/2/release", token=TOKENS["writer"],
                                method="POST", body={})
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1 or promoted[0].get("issue") != 8:
        failures.append(f"queue order: the second request did not start: "
                        f"{answer!r}")
    return failures


def test_dequeue(world: World) -> list[str]:
    """A writer removes a request, waiting or failed."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"dequeue: the claim failed: {answer!r}"]
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 6))
    if status != 200:
        return [f"dequeue: the enqueue failed: {answer!r}"]
    request = json.loads(answer).get("queue")
    status, answer = world.call(f"/api/queue/{request}/dequeue",
                                token=TOKENS["writer"], method="POST",
                                body={})
    if status != 200:
        failures.append(f"dequeue: the removal failed: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    if json.loads(answer).get("queue"):
        failures.append(f"dequeue: the request is still waiting: {answer!r}")
    # a request that is gone says so
    status, answer = world.call(f"/api/queue/{request}/dequeue",
                                token=TOKENS["writer"], method="POST",
                                body={})
    if status != 409:
        failures.append(f"dequeue: a request that is gone was removed: "
                        f"{answer!r}")
    return failures


def test_dashboard_queue(world: World) -> list[str]:
    """The page shows the requests waiting, beside the pool bars."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"dashboard queue: the claim failed: {answer!r}"]
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 6))
    if status != 200:
        return [f"dashboard queue: the enqueue failed: {answer!r}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"dashboard queue: the page answered {status}: "
                        f"{page[:120]!r}")
        return failures
    if "tooling-6" not in page and f"{REPO}#6" not in page:
        failures.append("dashboard queue: the page shows no waiting request")
    if "coord-a" not in page:
        failures.append("dashboard queue: the page shows no session")
    return failures


def test_migration(world: World) -> list[str]:
    """A database from before the queue is brought up to date, and every
    row in it stays readable."""
    failures = []
    old = world.tmp / "old-lanes.db"
    main_database(old)
    settings = replace(lane_keeper.load_settings(world.config), database=old)
    server = lane_keeper.make_server(settings)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, answer = world.call("/api/history", token=TOKENS["reader"],
                                    port=port)
        if status != 200:
            failures.append(f"migration: the history answered {status}: "
                            f"{answer[:120]!r}")
            return failures
        records = json.loads(answer)["leases"]
        if len(records) != 1 or records[0].get("issue") != 102:
            failures.append(f"migration: the history does not hold the old "
                            f"row: {records!r}")
        status, answer = world.call("/api/now", token=TOKENS["reader"],
                                    port=port)
        if status != 200:
            failures.append(f"migration: the now answered {status}: "
                            f"{answer[:120]!r}")
            return failures
        leases = json.loads(answer)["leases"]
        if len(leases) != 1 or leases[0].get("issue") != 101:
            failures.append(f"migration: the live row did not come through: "
                            f"{leases!r}")
        # the queue works on the database the migration brought up to date
        status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                    method="POST",
                                    body=queue_body(world, 7), port=port)
        if status != 200:
            failures.append(f"migration: the queue refused the old "
                            f"database: {answer[:120]!r}")
    finally:
        server.shutdown()
        server.server_close()
    return failures


def test_promotion_refusal(world: World) -> list[str]:
    """A request whose place is taken is marked failed, and the next
    request starts.

    The keeper refuses a claim for a place a waiting request holds, so
    the lease that takes one is a lease the record already held. The
    test writes it.
    """
    failures = []
    for issue in (5, 8):
        status, answer = world.claim(issue=issue)
        if status != 200:
            return [f"promotion refusal: the claim failed: {answer!r}"]
    for issue in (6, 7):
        status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                    method="POST",
                                    body=queue_body(world, issue))
        if status != 200:
            failures.append(f"promotion refusal: the enqueue failed: "
                            f"{answer!r}")
    holder = hold_place(world, 6)
    status, answer = world.call("/api/lease/1/release", token=TOKENS["writer"],
                                method="POST", body={})
    if status != 200:
        failures.append(f"promotion refusal: the release failed: {answer!r}")
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1 or promoted[0].get("issue") != 7:
        failures.append(f"promotion refusal: the next request did not "
                        f"start: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    failed = json.loads(answer).get("failed") or []
    if len(failed) != 1:
        failures.append(f"promotion refusal: the request was not marked "
                        f"failed: {answer!r}")
    elif failed[0].get("issue") != 6:
        failures.append(f"promotion refusal: another request was marked "
                        f"failed: {failed!r}")
    elif str(holder) not in failed[0].get("detail", ""):
        failures.append(f"promotion refusal: the failure names no holder: "
                        f"{failed!r}")
    return failures


def test_impossible_request(world: World) -> list[str]:
    """A request that can never fit in the pool is marked failed, and the
    next request starts."""
    failures = []
    for issue in (5, 8):
        status, answer = world.claim(issue=issue)
        if status != 200:
            return [f"impossible request: the claim failed: {answer!r}"]
    body = queue_body(world, 6)
    body["profile"] = "big"
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=body)
    if status != 200:
        failures.append(f"impossible request: the enqueue failed: {answer!r}")
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 7))
    if status != 200:
        failures.append(f"impossible request: the second enqueue failed: "
                        f"{answer!r}")
    status, answer = world.call("/api/lease/1/release", token=TOKENS["writer"],
                                method="POST", body={})
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1 or promoted[0].get("issue") != 7:
        failures.append(f"impossible request: the next request did not "
                        f"start: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    failed = json.loads(answer).get("failed") or []
    if len(failed) != 1:
        failures.append(f"impossible request: the request was not marked "
                        f"failed: {answer!r}")
    else:
        detail = failed[0].get("detail", "")
        if "3" not in detail or "2" not in detail:
            failures.append(f"impossible request: the failure names no cost "
                            f"and size: {failed!r}")
    return failures


def test_fail_takes_the_lease_with_it(world: World) -> list[str]:
    """A failed start takes its lease with it, and a retry changes
    nothing.

    The dispatcher that dies between the two writes leaves no request
    pointing at a lease that is gone.
    """
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"fail with lease: the claim failed: {answer!r}"]
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 6))
    if status != 200:
        return [f"fail with lease: the enqueue failed: {answer!r}"]
    request = json.loads(answer)["queue"]
    status, answer = world.call("/api/lease/1/release", token=TOKENS["writer"],
                                method="POST", body={})
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1:
        return [f"fail with lease: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    # the dispatcher takes the lease before it starts it
    status, answer = world.call(f"/api/lease/{lease}/start",
                                token=TOKENS["writer"], method="POST", body={})
    if status != 200:
        return [f"fail with lease: the take failed: {answer!r}"]
    body = {"detail": "the start did not work", "lease": lease}
    status, answer = world.call(f"/api/queue/{request}/fail",
                                token=TOKENS["writer"], method="POST",
                                body=body)
    if status != 200:
        failures.append(f"fail with lease: the failure was refused: "
                        f"{answer!r}")
    status, answer = world.call(f"/api/lease/{lease}", token=TOKENS["reader"])
    if status != 404:
        failures.append(f"fail with lease: the lease survived: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    failed = json.loads(answer).get("failed") or []
    if len(failed) != 1 or failed[0].get("issue") != 6:
        failures.append(f"fail with lease: the request was not failed: "
                        f"{answer!r}")
    # the same call again: the lease is gone and the request is failed,
    # and the answer is still a success
    status, answer = world.call(f"/api/queue/{request}/fail",
                                token=TOKENS["writer"], method="POST",
                                body=body)
    if status != 200:
        failures.append(f"fail with lease: the retry was refused: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    failed = json.loads(answer).get("failed") or []
    if len(failed) != 1:
        failures.append(f"fail with lease: the retry changed the record: "
                        f"{answer!r}")
    return failures


def test_fail_after_resume(world: World) -> list[str]:
    """A late failure report leaves a resumed lane's lease alone:
    a resume re-takes the unit under the stopped lease's id, and the
    report that arrives after it must not free the lease again.
    """
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"fail after resume: the claim failed: {answer!r}"]
    status, answer = world.call("/api/queue", token=TOKENS["writer"],
                                method="POST", body=queue_body(world, 6))
    if status != 200:
        return [f"fail after resume: the enqueue failed: {answer!r}"]
    request = json.loads(answer)["queue"]
    status, answer = world.call("/api/lease/1/release", token=TOKENS["writer"],
                                method="POST", body={})
    promoted = json.loads(answer).get("promoted") or []
    if len(promoted) != 1:
        return [f"fail after resume: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = world.call(f"/api/lease/{lease}/start",
                                token=TOKENS["writer"], method="POST", body={})
    if status != 200:
        return [f"fail after resume: the take failed: {answer!r}"]
    # cut short: interrupted stops the lease, resume re-takes it
    status, answer = world.call(f"/api/lease/{lease}/interrupted",
                                token=TOKENS["writer"], method="POST", body={})
    if status != 200 or not json.loads(answer).get("stopped"):
        return [f"fail after resume: the interruption failed: {answer!r}"]
    status, answer = world.call(f"/api/lease/{lease}/resume",
                                token=TOKENS["writer"], method="POST", body={})
    if status != 200:
        return [f"fail after resume: the resume failed: {answer!r}"]
    # the delayed failure report
    body = {"detail": "the start did not work", "lease": lease}
    status, answer = world.call(f"/api/queue/{request}/fail",
                                token=TOKENS["writer"], method="POST",
                                body=body)
    if status != 200:
        failures.append(f"fail after resume: the failure was refused: "
                        f"{answer!r}")
    status, answer = world.call(f"/api/lease/{lease}", token=TOKENS["reader"])
    if status != 200:
        failures.append(f"fail after resume: the resumed lease is gone: "
                        f"{answer!r}")
    elif json.loads(answer).get("state") != "busy":
        failures.append(f"fail after resume: the resumed lease is not busy: "
                        f"{answer!r}")
    # the unit stays held
    status, answer = world.call("/api/claim", token=TOKENS["writer"],
                                method="POST", body=world.claim_body(issue=7))
    if status != 409:
        failures.append(f"fail after resume: a claim took the unit of the "
                        f"resumed lease: {answer!r}")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    failed = json.loads(answer).get("failed") or []
    if len(failed) != 1 or failed[0].get("issue") != 6:
        failures.append(f"fail after resume: the request was not failed: "
                        f"{answer!r}")
    return failures


CASES = [
    ("no-token", test_no_token, 1),
    ("reader", test_reader, 1),
    ("reporter", test_reporter, 1),
    ("race", test_race, 1),
    ("same-issue", test_same_issue, 2),
    ("default-branch", test_default_branch, 1),
    ("history", test_history, 1),
    ("history-window", test_history_window, 1),
    ("dashboard", test_dashboard, 1),
    ("progress-cells", test_progress_cells, 2),
    ("stats-refusal", test_stats_refusal, 1),
    ("tls", test_tls, 1),
    ("import", test_import, 1),
    ("single-lease", test_single_lease, 1),
    ("state-pr", test_state_pr, 1),
    ("queue", test_queue, 1),
    ("queue-depth", test_queue_depth, 1),
    ("queue-percent", test_queue_percent, 4),
    ("queue-order", test_queue_order, 2),
    ("dequeue", test_dequeue, 1),
    ("dashboard-queue", test_dashboard_queue, 1),
    ("migration", test_migration, 1),
    ("promotion-refusal", test_promotion_refusal, 2),
    ("impossible-request", test_impossible_request, 2),
    ("fail-with-lease", test_fail_takes_the_lease_with_it, 1),
    ("fail-after-resume", test_fail_after_resume, 1),
]


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        for name, case, pool_size in CASES:
            directory = tmp / name
            directory.mkdir()
            world = World(directory, pool_size=pool_size, tls=(name == "tls"))
            try:
                failures.extend(case(world))
            except AssertionError as exc:
                failures.append(f"{name}: unexpected assertion error: {exc}")
            finally:
                world.close()
    if failures:
        print("FAIL:")
        for failure in failures:
            print(" -", failure)
        return 1
    print(f"PASS {len(CASES)} lane keeper cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())

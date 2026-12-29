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
talks to it over loopback with urllib. The event stream cases hold a
plain socket instead: a stream runs until one side ends it, and a case
reads what has arrived up to that moment.
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import socket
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


class Stream:
    """One open `/api/events` read, held open on a plain socket.

    A stream runs until the keeper or the case ends it, so a case reads
    what has come and waits for the rest. urllib hands back a buffered
    file that a timeout strands mid-read, so the splitting happens here,
    off a byte buffer that survives the wait.
    """

    def __init__(self, world: World, token: str | None = None):
        self.sock = socket.create_connection(("127.0.0.1", world.port),
                                             timeout=10)
        request = (f"GET /api/events HTTP/1.1\r\n"
                   f"Host: 127.0.0.1:{world.port}\r\n"
                   # A case ends by closing the socket, which a keeper
                   # still waiting for the next request logs as a reset.
                   # This says there won't be one to wait for.
                   "Connection: close\r\n")
        if token:
            request += f"Authorization: Bearer {token}\r\n"
        self.sock.sendall((request + "\r\n").encode())
        self.buf = b""
        self.eof = False
        while b"\r\n\r\n" not in self.buf:
            self._recv(10)
        head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            self.headers[name.strip().lower()] = value.strip().lower()

    def _recv(self, timeout: float) -> bool:
        """One read off the socket, False when nothing came in time."""
        self.sock.settimeout(timeout)
        try:
            chunk = self.sock.recv(4096)
        except OSError:
            return False
        if not chunk:
            self.eof = True
            return False
        self.buf += chunk
        return True

    def message(self, timeout: float) -> str | None:
        """The next event or comment, None if none came within `timeout`."""
        deadline = time.monotonic() + timeout
        while b"\n\n" not in self.buf:
            left = deadline - time.monotonic()
            if self.eof or not self._recv(max(0.01, left)):
                return None
        head, _, self.buf = self.buf.partition(b"\n\n")
        return head.decode("latin-1")

    def change(self, timeout: float, above: int = -1) -> int | None:
        """The version of the next change event past `above`.

        A tick event repeats the version already sent, so waiting for one
        past a number is how a case tells a write from the tick.
        """
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            message = self.message(left)
            if message is None:
                return None
            if "event: change" in message:
                version = int(message.split("data:", 1)[1].split("\n")[0])
                if version > above:
                    return version

    def kinds(self, timeout: float) -> list[str]:
        """What came down the stream, in the order it came."""
        seen = []
        deadline = time.monotonic() + timeout
        while deadline > time.monotonic():
            message = self.message(max(0.01, deadline - time.monotonic()))
            if message is None:
                break
            seen.append("change" if "event: change" in message else "comment")
        return seen

    def text(self, timeout: float = 2.0) -> str:
        """What came after the headers, up to the length they promised."""
        deadline = time.monotonic() + timeout
        length = int(self.headers.get("content-length") or 0)
        while len(self.buf) < length and not self.eof:
            left = deadline - time.monotonic()
            if left <= 0 or not self._recv(left):
                break
        return self.buf.decode("utf-8", "replace")

    def wait_eof(self, timeout: float) -> bool:
        """Whether the keeper closed the stream within `timeout`."""
        deadline = time.monotonic() + timeout
        while not self.eof and deadline > time.monotonic():
            self.message(max(0.01, deadline - time.monotonic()))
        return self.eof

    def close(self) -> None:
        """Hang up, as a closed tab does."""
        self.sock.close()


@contextlib.contextmanager
def stream_limits(tick: float = 0.3, keepalive: float = 0.1,
                  lifetime: float = 2.0, cap: int = 2):
    """The stream's timings, shrunk to what a case may wait for.

    The slots are rebuilt from the cap: they were filled once, at import,
    from the number the module shipped with.
    """
    names = ("STREAM_TICK_SECONDS", "STREAM_KEEPALIVE_SECONDS",
             "STREAM_LIFETIME_SECONDS", "MAX_STREAMS")
    saved = {name: getattr(lane_keeper, name) for name in names}
    saved["STREAM_SLOTS"] = lane_keeper.STREAM_SLOTS
    for name, value in zip(names, (tick, keepalive, lifetime, cap)):
        setattr(lane_keeper, name, value)
    lane_keeper.STREAM_SLOTS = threading.BoundedSemaphore(cap)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(lane_keeper, name, value)


@contextlib.contextmanager
def error_stream():
    """What the service wrote to the error stream while the block ran.

    The service answers on its own threads and prints to `sys.stderr`,
    which it looks up as it prints, so the swap catches them.
    """
    saved, sys.stderr = sys.stderr, io.StringIO()
    try:
        yield sys.stderr
    finally:
        sys.stderr = saved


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


def test_browser_login(world: World) -> list[str]:
    """A browser opens the dashboard with the token as a Basic password.

    A browser sends no bearer token by itself; it asks for a password
    only when the 401 says how.
    """
    failures = []

    def basic(path: str, pair: str) -> tuple[int, str]:
        request = urllib.request.Request(f"http://127.0.0.1:{world.port}{path}")
        encoded = base64.b64encode(pair.encode("utf-8")).decode("ascii")
        request.add_header("Authorization", f"Basic {encoded}")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    try:
        urllib.request.urlopen(f"http://127.0.0.1:{world.port}/", timeout=30)
        failures.append("browser login: the dashboard answered without a token")
    except urllib.error.HTTPError as exc:
        if not (exc.headers.get("WWW-Authenticate") or "").startswith("Basic"):
            failures.append("browser login: the 401 does not ask for Basic: "
                            f"{exc.headers.get('WWW-Authenticate')!r}")
    status, page = basic("/", f"anyone:{TOKENS['reader']}")
    if status != 200 or "<html" not in page.lower():
        failures.append(f"browser login: the reader's password answered "
                        f"{status}: {page[:120]!r}")
    for pair in ("anyone:a-token-nobody-has", "anyone:", TOKENS["reader"]):
        status, _ = basic("/", pair)
        if status != 401:
            failures.append(f"browser login: {pair!r} answered {status}, "
                            "not 401")
    request = urllib.request.Request(f"http://127.0.0.1:{world.port}/")
    request.add_header("Authorization", "Basic !!not-base64!!")
    try:
        urllib.request.urlopen(request, timeout=30)
        failures.append("browser login: a malformed header was let in")
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            failures.append(f"browser login: a malformed header answered "
                            f"{exc.code}, not 401")
    return failures


def test_basic_never_writes(world: World) -> list[str]:
    """A Basic credential reads and never writes, whatever token it holds.

    A browser attaches a cached Basic credential to a cross-site form
    POST too, and a `text/plain` form can carry a JSON body.
    """
    failures = []
    url = f"http://127.0.0.1:{world.port}/api/claim"
    body = json.dumps(world.claim_body()).encode("utf-8")
    encoded = base64.b64encode(
        f"anyone:{TOKENS['writer']}".encode("utf-8")).decode("ascii")
    for scheme in ("Basic", "basic", "bAsIc"):
        request = urllib.request.Request(url, method="POST", data=body)
        request.add_header("Content-Type", "text/plain")
        request.add_header("Authorization", f"{scheme} {encoded}")
        try:
            urllib.request.urlopen(request, timeout=30)
            failures.append(f"basic write: {scheme} with the writer token "
                            "could claim")
        except urllib.error.HTTPError as exc:
            if exc.code != 403:
                failures.append(f"basic write: {scheme} answered {exc.code}, "
                                "not 403")
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    if status != 200 or json.loads(answer).get("leases"):
        failures.append(f"basic write: the record changed: {answer[:200]!r}")
    status, answer = world.call("/api/claim", token=TOKENS["writer"],
                                method="POST", body=world.claim_body())
    if status != 200:
        failures.append(f"basic write: the bearer writer could not claim: "
                        f"{status} {answer[:120]!r}")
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


def test_release_race(world: World) -> list[str]:
    """A state post that races a release never writes over the ending.

    The release lands from a second connection after the keeper has
    read the lease and before it writes: with the read and the write in
    one transaction the release waits for the post, and whatever the
    release left stands.
    """
    failures = []
    status, answer = world.claim()
    if status != 200:
        return [f"release race: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    stats = {"commits": 3, "turns": 41, "last_tool": "bash",
             "last_tool_age": 120, "tokens": {"input": 900, "output": 300,
                                              "cache_read": 100},
             "checks": {"pass": 5, "fail": 1, "pending": 0, "skipped": 0}}
    landed = threading.Event()

    def release():
        # A short timeout, so a wait for the post's transaction cannot
        # hang the case.
        other = sqlite3.connect(world.db, isolation_level=None, timeout=5)
        other.execute("PRAGMA busy_timeout = 5000")
        other.execute("BEGIN IMMEDIATE")
        other.execute(
            "UPDATE leases SET state = 'released', outcome = 'released', "
            "pr = NULL, pr_state = NULL, stats = NULL WHERE id = ?", (lease,))
        other.execute("COMMIT")
        other.close()
        landed.set()

    read = lane_keeper.Handler._lease

    def injected(self, conn, lease_id):
        row = read(self, conn, lease_id)
        threading.Thread(target=release, daemon=True).start()
        # Without a transaction the release lands here, between the
        # read and the write; with one it waits for the post.
        deadline = time.monotonic() + 1.5
        while not landed.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        return row

    lane_keeper.Handler._lease = injected
    try:
        status, answer = world.call(
            f"/api/lease/{lease}/state", token=TOKENS["reporter"],
            method="POST", body={"state": "idle", "pr": 12,
                                  "pr_state": "MERGED", "stats": stats})
    finally:
        lane_keeper.Handler._lease = read
        landed.wait(5)
    if status not in (200, 409):
        failures.append(f"release race: the state post answered {status}, "
                        f"not 200 or 409: {answer[:120]!r}")
    status, answer = world.call(f"/api/lease/{lease}",
                                token=TOKENS["reader"])
    record = json.loads(answer)
    if record.get("state") != "released" or record.get("outcome") != "released":
        failures.append(f"release race: the lease does not read released: "
                        f"{record.get('state')!r}/{record.get('outcome')!r}")
    if record.get("pr") is not None or record.get("pr_state") is not None:
        failures.append(f"release race: the post wrote its pull request over "
                        f"the release: {record.get('pr')!r}")
    if record.get("stats") is not None:
        failures.append("release race: the post wrote its stats over the "
                        "release")
    status, answer = world.claim(issue=6)
    if status != 200:
        failures.append(f"release race: the released lease still held its "
                        f"pool unit: {answer[:120]!r}")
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
    # is a request the stdlib server never made. The page's own script is
    # inline, so only one asking for a file of its own counts.
    for tag in ("src=\"http", "stylesheet", "<script src"):
        if tag in page:
            failures.append(f"dashboard: the page asks for {tag!r}")
    # The page changes nothing: a write on it is refused.
    status, answer = world.call("/", token=TOKENS["writer"], method="POST",
                                body={})
    if status != 405:
        failures.append(f"dashboard: POST / answered {status}, not 405: "
                        f"{answer[:120]!r}")
    return failures


def test_dashboard_live(world: World) -> list[str]:
    """The page follows the stream, and a browser with scripting off
    keeps reloading the whole page.

    Swapping the two sections in place keeps the scroll position and any
    open `<details>`, which a whole reload loses.
    """
    failures = []
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"live page: GET / answered {status}: {page[:120]!r}"]
    if ("<p class=\"muted\">The current lane record. Display only.</p>"
            not in page):
        failures.append(f"live page: the page opens with {page[:200]!r}")
    where = page.find("http-equiv=\"refresh\"")
    start = page.find("<noscript>")
    stop = page.find("</noscript>")
    if page.count("http-equiv=\"refresh\"") != 1 or not start < where < stop:
        failures.append("live page: the refresh is not the one inside "
                        "`<noscript>`, for a browser with no script")
    for wanted in ('new EventSource("api/events")',
                   'location.pathname + location.search',
                   'cache: "no-store"', "DOMParser",
                   'id="now"', 'id="history"'):
        if wanted not in page:
            failures.append(f"live page: the page holds no {wanted}")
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
    stats = {"commits": 3, "turns": 41, "last_tool": "bash",
             "last_tool_age": 120, "tokens": {"input": 900, "output": 300,
                                              "cache_read": 100},
             "checks": {"pass": 5, "fail": 1, "pending": 0, "skipped": 0}}
    status, answer = world.call(f"/api/lease/{lease}/state",
                                token=TOKENS["reporter"], method="POST",
                                body={"state": "idle", "pr": 12,
                                      "pr_state": "MERGED", "stats": stats})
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
    if record.get("state") != "idle":
        failures.append(f"state pr: the lease records no state: {record!r}")
    if record.get("stats") != stats:
        failures.append(f"state pr: the lease records no stats: "
                        f"{record.get('stats')!r}")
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


# ----- the provider quota ---------------------------------------------------

# What the reporter posts: two windows of one pool, and the row a failed
# fetch leaves in place of a number.
QUOTA_ROWS = [
    {"pool": "minimax", "window": "5h", "used_percent": 41.0,
     "resets_at": NOW + 3600, "fetched_at": NOW},
    {"pool": "minimax", "window": "week", "used_percent": 97.5,
     "resets_at": NOW + 6 * 86400, "fetched_at": NOW},
]

QUOTA_ERROR = {"pool": "minimax", "error": "http_401", "fetched_at": NOW}

# `json.loads` reads both, and the page cannot render either: the
# reporter's `json.loads` on a provider answer writes them as easily as
# a number, and a reporter token may post them directly.
INF = float("inf")
NAN = float("nan")


def post_quota(world: World, snapshots: list,
               token: str | None = None) -> tuple[int, str]:
    """What the reporter posts, and the answer."""
    return world.call("/api/quota", token=token or TOKENS["reporter"],
                      method="POST", body={"snapshots": snapshots})


def quota_of(world: World) -> list[dict]:
    """The rows the keeper answers with."""
    status, answer = world.call("/api/now", token=TOKENS["reader"])
    if status != 200:
        return []
    return list(json.loads(answer).get("quotas") or [])


class OneAnswer:
    """A provider that answers every request with one body.

    The case that runs the reporter's own fetch needs a socket to answer,
    and the real endpoint is never asked.
    """

    def __init__(self, body: object):
        class Serve(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: object, **_k: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 -- http.server contract
                raw = json.dumps(body).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def reporter_rows(tmp: Path, answer: object) -> list[dict]:
    """The rows the reporter's own fetch posts for one z.AI answer.

    The reporter's normalization and the keeper's validator are two files
    no other case puts together, and a disagreement between them costs
    every pool in the post.
    """
    plan = tmp / "plan.env"
    plan.write_text('ZAI_PLAN_API_KEY="test-key-zai-plan-window"\n')
    provider = OneAnswer(answer)
    saved = os.environ.get("LANE_QUOTA_ZAI_URL")
    os.environ["LANE_QUOTA_ZAI_URL"] = f"{provider.url}/limit"
    try:
        return lane.fetch_quota(
            lane.Quota("glm", "zai", plan, "ZAI_PLAN_API_KEY"), time.time())
    finally:
        if saved is None:
            os.environ.pop("LANE_QUOTA_ZAI_URL", None)
        else:
            os.environ["LANE_QUOTA_ZAI_URL"] = saved
        provider.close()


def test_quota_reporter_round_trip(world: World) -> list[str]:
    """The rows the reporter really posts pass the keeper's validator.

    A z.AI answer with one pair off the table and one malformed entry
    normalizes to two error rows for one pool, which is one more than the
    table keys: the keeper's 400 then costs the other pool its numbers.
    """
    failures = []
    body = {"code": 0, "data": {"level": "Pro", "limits": [
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 78.0,
         "nextResetTime": 1_770_000_000_000},
        {"type": "CREDIT_LIMIT", "unit": 9, "number": 2, "percentage": 50.0,
         "nextResetTime": 1_770_100_000_000},
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1,
         "percentage": "most", "nextResetTime": 1_770_200_000_000}]}}
    rows = reporter_rows(world.tmp, body)
    if len(rows) != 2:
        failures.append(f"round trip: the reporter posts {rows!r} rather "
                        "than a window row and one error row")
    status, answer = post_quota(world, rows + [
        {"pool": "minimax", "window": "week", "used_percent": 10.0,
         "resets_at": NOW + 86400, "fetched_at": NOW}])
    if status != 200:
        return [f"round trip: the post answered {status}: {answer[:160]!r}"]
    kept = quota_of(world)
    errors = [row for row in kept if row.get("error")]
    if len(errors) != 1 or errors[0].get("pool") != "glm":
        failures.append(f"round trip: {errors!r} rather than one error row "
                        "for glm")
    if len(kept) != 3:
        failures.append(f"round trip: the keeper holds {kept!r} rather than "
                        "the 5h row, one error row and the other pool")
    if not any(row.get("pool") == "glm" and row.get("window") == "5h"
               for row in kept):
        failures.append(f"round trip: no 5h row beside the error: {kept!r}")
    return failures


def test_keeper_file_layout(world: World) -> list[str]:
    """The keeper's two library files import with nothing else on the path.

    The installer ships `lane_keeper.py` and `lane.py` as a pair, and a
    module-level import of a third file under `lib/` is a
    `ModuleNotFoundError` on the keeper's first start.
    """
    failures = []
    layout = world.tmp / "layout"
    layout.mkdir()
    for name in ("lane.py", "lane_keeper.py"):
        shutil.copy(REPO_ROOT / "lib" / name, layout / name)
    probe = ("import lane, lane_keeper;"
             " print('imported', lane.read_env.__name__,"
             " lane_keeper.REPORTER)")
    answer = subprocess.run([sys.executable, "-E", "-c", probe],
                            cwd=str(layout), capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin",
                                 "HOME": str(world.tmp)})
    if answer.returncode != 0:
        failures.append(f"keeper layout: the pair did not import on its "
                        f"own: {answer.stderr.strip()[:300]!r}")
    if "imported read_env reporter" not in answer.stdout:
        failures.append(f"keeper layout: the probe said {answer.stdout!r}")
    return failures


def test_quota_snapshot(world: World) -> list[str]:
    """The keeper holds the latest snapshot per pool.

    A pool's rows are replaced together, so a failed fetch costs the
    numbers it could not read: an error row and last hour's number, side
    by side, would read as two plans.
    """
    failures = []
    status, answer = post_quota(world, QUOTA_ROWS)
    if status != 200:
        failures.append(f"quota: a valid snapshot answered {status}: "
                        f"{answer[:160]!r}")
    rows = quota_of(world)
    if len(rows) != 2:
        failures.append(f"quota: the keeper holds {rows!r}, not two rows")
    for want in QUOTA_ROWS:
        got = next((row for row in rows
                    if row.get("window") == want["window"]), None)
        if got != want:
            failures.append(f"quota: {want['window']} reads {got!r}, not "
                            f"{want!r}")

    # A second fetch naming another pool leaves the first alone.
    status, answer = post_quota(world, [{"pool": "glm", "window": "week",
                                           "used_percent": 10.0,
                                           "resets_at": NOW + 86400,
                                           "fetched_at": NOW}])
    if status != 200:
        failures.append(f"quota: the second snapshot answered {status}")
    rows = quota_of(world)
    if len(rows) != 3:
        failures.append(f"quota: a pool the post did not name was replaced: "
                        f"{rows!r}")

    # An error row replaces its pool's numbers, whole.
    status, answer = post_quota(world, [QUOTA_ERROR])
    if status != 200:
        failures.append(f"quota: the error row answered {status}: "
                        f"{answer[:160]!r}")
    kept = [row for row in quota_of(world) if row.get("pool") == "minimax"]
    if kept != [QUOTA_ERROR]:
        failures.append(f"quota: minimax reads {kept!r} rather than the "
                        "error row alone")

    # An empty post names no pool, so it replaces nothing.
    status, answer = post_quota(world, [])
    if status != 200 or len(quota_of(world)) != 2:
        failures.append(f"quota: an empty post answered {status} and left "
                        f"{quota_of(world)!r}")
    return failures


def test_quota_refusal(world: World) -> list[str]:
    """A snapshot the keeper cannot read is refused, and says which field.

    The page draws a bar from `used_percent` and ages a row by
    `fetched_at`, so a value of another type is a bar nobody can be
    trusted to read.
    """
    failures = []
    good = dict(QUOTA_ROWS[0])
    # The refusals that concern the reset time name it, and say what
    # was wrong with it.
    reset_refusals = {
        "no resets_at": "quota.resets_at: missing",
        "a reset time that is a string": "quota.resets_at: 'soon'",
        "an empty reset time": "quota.resets_at: ''",
        "a reset time that is false": "quota.resets_at: False",
        "a negative reset time": "quota.resets_at: -1",
    }
    for name, snapshot in (
            ("no pool", {k: v for k, v in good.items() if k != "pool"}),
            ("a pool that is not a name",
             {**good, "pool": 7}),
            ("a pool too long", {**good, "pool": "p" * 65}),
            ("no fetched_at", {k: v for k, v in good.items()
                               if k != "fetched_at"}),
            ("a fetched_at that is a string",
             {**good, "fetched_at": "five minutes ago"}),
            ("a negative fetched_at", {**good, "fetched_at": -1}),
            ("no window and no error",
             {k: v for k, v in good.items() if k != "window"}),
            ("a window nobody mapped", {**good, "window": "monthly"}),
            ("no used_percent", {k: v for k, v in good.items()
                                 if k != "used_percent"}),
            ("a percent above 100", {**good, "used_percent": 100.5}),
            ("a percent below zero", {**good, "used_percent": -0.5}),
            ("a percent that is a string", {**good, "used_percent": "41"}),
            ("no resets_at", {k: v for k, v in good.items()
                              if k != "resets_at"}),
            ("a reset time that is a string", {**good, "resets_at": "soon"}),
            ("an empty reset time", {**good, "resets_at": ""}),
            ("a reset time that is false", {**good, "resets_at": False}),
            ("a negative reset time", {**good, "resets_at": -1}),
            ("a reset time of Infinity", {**good, "resets_at": INF}),
            ("a reset time that is NaN", {**good, "resets_at": NAN}),
            ("a reset time past the calendar",
             {**good, "resets_at": 1e18}),
            ("a fetched_at of Infinity", {**good, "fetched_at": INF}),
            ("a fetched_at that is NaN", {**good, "fetched_at": NAN}),
            ("a fetched_at past the calendar", {**good, "fetched_at": 1e18}),
            ("a percent that is NaN", {**good, "used_percent": NAN}),
            # A whole number this large converts to no float: both
            # `math.isfinite` and `float` raise, and 500 is the answer.
            ("a reset time of four hundred digits",
             {**good, "resets_at": 10 ** 400}),
            ("an error with a window",
             {"pool": "glm", "error": "timeout", "window": "5h",
              "fetched_at": NOW}),
            ("an error that is a sentence",
             {"pool": "glm", "error": "the key was refused",
              "fetched_at": NOW}),
            ("a snapshot that is not an object", "minimax 41%")):
        status, answer = post_quota(world, [snapshot])
        if status != 400:
            failures.append(f"quota refusal ({name}): answered {status}, not "
                            f"400: {answer[:120]!r}")
        elif "quota" not in answer:
            failures.append(f"quota refusal ({name}): refused without naming "
                            f"the field: {answer[:120]!r}")
        elif name in reset_refusals and reset_refusals[name] not in answer:
            failures.append(f"quota refusal ({name}): the refusal read "
                            f"{answer[:120]!r} rather than naming the reset "
                            "time")
        # The page renders what the record holds, and an unrenderable
        # time that reached it would take the dashboard down for every
        # reader, not just the one that posted it.
        rendered, _body = world.call("/", token=TOKENS["reader"])
        if rendered != 200:
            failures.append(f"quota refusal ({name}): GET / answered "
                            f"{rendered} after the refused post")
    for name, body in (("snapshots that is not a list",
                        {"snapshots": {"pool": "minimax"}}),
                       ("no snapshots at all", {})):
        status, answer = world.call("/api/quota", token=TOKENS["reporter"],
                                    method="POST", body=body)
        if status != 400:
            failures.append(f"quota refusal ({name}): answered {status}, not "
                            "400")
    # A window named twice is two rows for one bar, and the page has
    # nothing to say about which one to read.
    status, answer = post_quota(world, [good, dict(good)])
    if status != 400:
        failures.append(f"quota refusal (a window named twice): answered "
                        f"{status}, not 400")
    if quota_of(world):
        failures.append("quota refusal: a refused snapshot reached the record")
    return failures


def test_quota_role(world: World) -> list[str]:
    """A reporter may post the quota, and nothing else new.

    The quota is the second thing only the agent host can read, so it is
    the second thing a reporter is allowed to write. Every path near it --
    a lease by its id, a quota by a pool -- stays shut.
    """
    failures = []
    status, answer = post_quota(world, QUOTA_ROWS)
    if status != 200:
        failures.append(f"quota role: the reporter's post answered {status}: "
                        f"{answer[:120]!r}")
    for path in ("/api/lease/1", "/api/lease/1/release", "/api/quota/minimax",
                 "/api/quota/1/state", "/api/claim", "/api/promote"):
        status, answer = world.call(path, token=TOKENS["reporter"],
                                    method="POST", body={"snapshots": []})
        if status != 403:
            failures.append(f"quota role: POST {path} answered {status}, not "
                            f"403: {answer[:120]!r}")
    status, answer = post_quota(world, QUOTA_ROWS, token=TOKENS["reader"])
    if status != 403:
        failures.append(f"quota role: a reader's post answered {status}, not "
                        "403")
    status, answer = world.call("/api/quota", token=None, method="POST",
                                body={"snapshots": []})
    if status != 401:
        failures.append(f"quota role: an untokened post answered {status}, "
                        "not 401")
    return failures


def test_quota_dashboard(world: World) -> list[str]:
    """The page shows each pool's windows, and what it cannot show.

    A fresh row is a bar of the pool bar's own colours, a stale row says
    when it stopped being read, and a failed fetch says its key. A pool
    with no rows is a pool nobody configured, and it shows none.
    """
    failures = []
    # Two more pools: one with a window and a failed fetch, one with a
    # stale row. The pool the case names nothing for keeps its bar and
    # draws no row under it.
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, "glm": 2, "logan": 2, "deep": 2})
    world.now = NOW
    row_class = 'class="pool quota"'
    fresh = {"pool": "minimax", "window": "5h", "used_percent": 41.0,
             "resets_at": NOW + 3600, "fetched_at": NOW}
    high = {"pool": "minimax", "window": "week", "used_percent": 97.5,
            "resets_at": NOW + 6 * 86400, "fetched_at": NOW}
    full = {"pool": "glm", "window": "week", "used_percent": 100.0,
            "resets_at": NOW + 60, "fetched_at": NOW}
    failed = {"pool": "glm", "error": "no_key", "fetched_at": NOW}
    stale = {"pool": "logan", "window": "5h", "used_percent": 20.0,
             "resets_at": NOW + 3600, "fetched_at": NOW - 901}
    # A pool whose only row is an error from twenty minutes ago: a
    # reporter that died leaves its last failure behind, and an error row
    # is a snapshot like any other.
    old_error = {"pool": "deep", "error": "timeout", "fetched_at": NOW - 1200}
    # A window that rounded up to 100 would be called full by a plan that
    # still has a tenth of itself left.
    near = {"pool": "logan", "window": "week", "used_percent": 99.7,
            "resets_at": NOW + 6 * 86400, "fetched_at": NOW}
    status, answer = post_quota(world, [fresh, high, full, failed, stale,
                                          near, old_error])
    if status != 200:
        return [f"quota page: the post answered {status}: {answer[:160]!r}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"quota page: GET / answered {status}"]
    now = now_of(page)
    if row_class not in now:
        return [f"quota page: the page draws no quota row: {now[:200]!r}"]
    reset = time.strftime("%a %H:%M", time.localtime(fresh["resets_at"]))
    if f"41% ok · resets {reset}" not in now:
        failures.append("quota page: the fresh row names neither its percent "
                        f"nor its reset: {now[:400]!r}")
    if 'class="usage-bar"' not in now:
        failures.append("quota page: the fresh row draws no bar of its own")
    if 'role="meter"' not in now:
        failures.append("quota page: the usage bar carries no meter role")
    if 'aria-valuenow="41"' not in now:
        failures.append("quota page: the usage bar carries no aria-valuenow")
    if 'style="width:41%"' not in now:
        failures.append("quota page: the usage bar carries no fill width")
    vals = re.findall(r'aria-valuenow="(\d+)"', now)
    for v in ("41", "97", "99", "100"):
        if v not in vals:
            failures.append(f"quota page: aria-valuenow {v} missing")
    for row in now.split('<div class="pool quota">')[1:]:
        row = row.split('</div>')[0]
        if 'aria-valuenow="97"' in row:
            if 'status-critical' not in row:
                failures.append("quota page: 97.5% has no status-critical")
            if '97% critical' not in row:
                failures.append("quota page: 97.5% has no '97% critical'")
        elif 'aria-valuenow="100"' in row:
            if 'status-critical' not in row:
                failures.append("quota page: 100% has no status-critical")
            if '100% critical' not in row:
                failures.append("quota page: 100% has no '100% critical'")
    since = time.strftime("%H:%M", time.localtime(stale["fetched_at"]))
    if f"stale since {since}" not in now:
        failures.append(f"quota page: a row {NOW - stale['fetched_at']:,.0f}s "
                        "old is drawn as a fresh one")
    if "no_key" not in now:
        failures.append("quota page: a failed fetch shows no key")
    aged = time.strftime("%H:%M", time.localtime(old_error["fetched_at"]))
    if f"stale since {aged} timeout" not in now:
        failures.append("quota page: an error row from twenty minutes ago "
                        "reads as current")
    for line in now.split("<div " + row_class + ">")[1:]:
        line = line.split("</div>")[0]
        if ("stale since" in line or "no_key" in line) \
                and 'class="usage-bar"' in line:
            failures.append(f"quota page: a row with no number draws a bar "
                            f"anyway: {line[:160]!r}")
    if "99%" not in now or "100% critical" not in now:
        failures.append(f"quota page: a window at 99.7 is not floored to 99 "
                        "while the one at 100 still reads 100")
    drawn = now.count(row_class)
    if drawn != 7:
        failures.append(f"quota page: {drawn} quota rows drawn, not seven")
    # The pool the settings define and no fetch named is a pool with no
    # quota, not a pool with an empty one.
    if "glm" not in now or "minimax" not in now:
        failures.append("quota page: a pool bar is gone")
    return failures


def test_quota_window_without_a_reset(world: World) -> list[str]:
    """A window that has not started names no reset time, and draws no tick.

    z.AI leaves the reset time out of a window it has not begun, and the
    keeper takes the row as it is: a percent, and nothing to say when
    the window rolls over.
    """
    failures = []
    world.now = NOW
    world.keeper.settings = replace(
        world.settings, pools={**world.settings.pools, "idle": 2})
    idle = {"pool": "idle", "window": "5h", "used_percent": 0.0,
            "resets_at": None, "fetched_at": NOW}
    started = {"pool": "idle", "window": "week", "used_percent": 41.0,
               "resets_at": NOW + 6 * 86400, "fetched_at": NOW}
    status, answer = post_quota(world, [idle, started])
    if status != 200:
        return [f"quota idle: the post answered {status}: {answer[:160]!r}"]
    row = next((row for row in quota_of(world)
                if row.get("window") == "5h"), None)
    if row is None or row.get("resets_at") is not None \
            or row.get("used_percent") != 0.0:
        failures.append(f"quota idle: the keeper holds {row!r} rather than a "
                        "5h row with no reset time")
    # A reset time that is present and unusable is still refused.
    status, answer = post_quota(world, [{"pool": "idle", "window": "5h",
                                          "used_percent": 0.0,
                                          "resets_at": "soon",
                                          "fetched_at": NOW}])
    if status != 400:
        failures.append(f"quota idle: a reset time that is a string answered "
                        f"{status}, not 400: {answer[:120]!r}")
    elif "quota.resets_at" not in answer:
        failures.append(f"quota idle: the refusal did not name the field: "
                        f"{answer[:120]!r}")
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"quota idle: GET / answered {status}"]
    now = now_of(page)
    rows = [line.split("</div>")[0]
            for line in now.split('<div class="pool quota">')[1:]]
    idle = [row for row in rows if 'aria-valuenow="0"' in row]
    started = [row for row in rows if 'aria-valuenow="41"' in row]
    if len(idle) != 1 or len(started) != 1:
        failures.append(f"quota idle: the page draws {len(idle)} rows at 0% "
                        f"and {len(started)} at 41%: {now[:400]!r}")
    for row in idle:
        if "0% ok" not in row:
            failures.append(f"quota idle: the idle row reads {row[:160]!r} "
                            "rather than 0% ok")
        if "resets" in row:
            failures.append(f"quota idle: the idle row names a reset time: "
                            f"{row[:160]!r}")
        if 'class="tick"' in row:
            failures.append(f"quota idle: the idle row draws a tick: "
                            f"{row[:160]!r}")
    for row in started:
        if "resets" not in row:
            failures.append(f"quota idle: the started row names no reset "
                            f"time: {row[:160]!r}")
    return failures


def test_quota_pool_of_its_own(world: World) -> list[str]:
    """A quota for no pool stands on its own, and goes when it goes stale.

    The coordinator's plan is drawn under its own name, and a plan
    nobody reads any more is dropped whole. A lane pool's own rows keep
    their stale marking.
    """
    failures = []
    world.now = NOW
    fresh = {"pool": "claude", "window": "5h", "used_percent": 11.0,
             "resets_at": NOW + 3600, "fetched_at": NOW}
    stale = {"pool": "claude", "window": "week", "used_percent": 24.0,
             "resets_at": NOW + 6 * 86400, "fetched_at": NOW - 901}
    lane_stale = {"pool": "minimax", "window": "5h", "used_percent": 20.0,
                  "resets_at": NOW + 3600, "fetched_at": NOW - 901}
    status, answer = post_quota(world, [fresh, stale, lane_stale])
    if status != 200:
        return [f"quota own pool: the post answered {status}: "
                f"{answer[:160]!r}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"quota own pool: GET / answered {status}"]
    now = now_of(page)
    if "claude" not in now:
        failures.append(f"quota own pool: the plan of its own is not drawn: "
                        f"{now[:400]!r}")
    if 'aria-valuenow="11"' not in now:
        failures.append(f"quota own pool: the fresh row draws no bar: "
                        f"{now[:400]!r}")
    if 'aria-valuenow="24"' in now:
        failures.append("quota own pool: a stale row of its own is drawn")
    since = time.strftime("%H:%M", time.localtime(lane_stale["fetched_at"]))
    if f"stale since {since}" not in now:
        failures.append("quota own pool: a stale row of a lane's pool no "
                        "longer reads stale")
    # A plan of its own that goes stale goes with its name.
    status, answer = post_quota(world, [stale])
    if status != 200:
        failures.append(f"quota own pool: the second post answered {status}")
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return failures + [f"quota own pool: GET / answered {status}"]
    now = now_of(page)
    if "claude" in now:
        failures.append(f"quota own pool: the name of a stale plan is drawn: "
                        f"{now[:400]!r}")
    if 'aria-valuenow="24"' in now:
        failures.append("quota own pool: a stale row of its own is drawn")
    return failures


def test_quota_pool_of_its_own_drawing(world: World) -> list[str]:
    """A quota naming no lane pool is drawn after the pools.

    The name is text, and it is the pool's own: a name with a `<` in it
    is escaped like any other.
    """
    failures = []
    world.now = NOW
    rows = [{"pool": "a<b", "window": "5h", "used_percent": 11.0,
             "resets_at": NOW + 3600, "fetched_at": NOW},
            {"pool": "claude", "window": "5h", "used_percent": 24.0,
             "resets_at": NOW + 3600, "fetched_at": NOW}]
    status, answer = post_quota(world, rows)
    if status != 200:
        return [f"quota own pool drawing: the post answered {status}: "
                f"{answer[:160]!r}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"quota own pool drawing: GET / answered {status}"]
    now = now_of(page)
    if "a&lt;b" not in now:
        failures.append(f"quota own pool drawing: the name is not escaped: "
                        f"{now[:400]!r}")
    if "a<b" in now:
        failures.append("quota own pool drawing: the raw name is drawn")
    last_pool = now.rindex('aria-label="minimax:')
    for marker in (f'aria-label="a&lt;b', f'aria-label="claude',
                   'class="pool quota"'):
        if marker not in now:
            failures.append(f"quota own pool drawing: {marker!r} is not "
                            f"drawn: {now[:400]!r}")
            continue
        if now.index(marker) < last_pool:
            failures.append(f"quota own pool drawing: {marker!r} is drawn "
                            "before the pools")
    return failures


def test_quota_dashboard_unconfigured(world: World) -> list[str]:
    """A pool with no quota rows draws no row."""
    failures = []
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"quota unconfigured: GET / answered {status}"]
    if 'class="pool quota"' in page:
        failures.append("quota unconfigured: the page draws a quota row for "
                        "nothing")
    if "minimax" not in page:
        failures.append("quota unconfigured: the pool bar is gone")
    return failures


# ----- the live stream -------------------------------------------------------

def test_events_roles(world: World) -> list[str]:
    """Every role may watch the record; a request naming no token may not."""
    failures = []
    # Room for the streams a closed page leaves behind until the keeper
    # next writes to them.
    with stream_limits(cap=6):
        for role in ("writer", "reporter", "reader"):
            stream = Stream(world, token=TOKENS[role])
            if stream.status != 200:
                failures.append(f"events role: a {role} stream answered "
                                f"{stream.status}, not 200")
            for header, want in (("content-type", "text/event-stream"),
                                 ("cache-control", "no-store"),
                                 ("x-accel-buffering", "no"),
                                 ("connection", "close")):
                if stream.headers.get(header) != want:
                    said = stream.headers.get(header)
                    failures.append(f"events role: the {role} stream says "
                                    f"{header}: {said!r}, not {want!r}")
            if "content-length" in stream.headers:
                failures.append("events role: the stream answers with a "
                                "length, so nothing reaches the page before "
                                "the end")
            stream.close()
        silent = Stream(world)
        if silent.status != 401:
            failures.append(f"events role: a stream with no token answered "
                            f"{silent.status}, not 401")
        silent.close()
    return failures


def test_events_change(world: World) -> list[str]:
    """A write that lands reaches an open page before the tick."""
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"events change: the claim failed: {answer!r}"]
    lease = json.loads(answer)["lease"]
    with stream_limits():
        before = world.keeper.version
        stream = Stream(world, token=TOKENS["reader"])
        status, answer = world.call(f"/api/lease/{lease}/state",
                                    token=TOKENS["reporter"], method="POST",
                                    body={"state": "idle"})
        if status != 200:
            return [f"events change: the state post answered {status}: "
                    f"{answer[:120]!r}"]
        version = stream.change(2.0, above=before)
        if version is None:
            failures.append(f"events change: no change event past {before} "
                            "arrived within 2 s of a post that landed")
        stream.close()
    return failures


def test_events_refused(world: World) -> list[str]:
    """A write that changed nothing wakes no page.

    The stream stays live through the wait, so the case tells a refused
    write from a stream nobody is answering: the comments keep coming,
    and no event does. The tick is set well past the wait for the same
    reason.
    """
    failures = []
    status, answer = world.claim(issue=5)
    if status != 200:
        return [f"events refused: the claim failed: {answer!r}"]
    ended = json.loads(answer)["lease"]
    status, answer = world.call(f"/api/lease/{ended}/release",
                                token=TOKENS["writer"], method="POST",
                                body={})
    if status != 200:
        return [f"events refused: the release answered {status}: "
                f"{answer[:120]!r}"]
    status, answer = world.claim(issue=6)
    if status != 200:
        return [f"events refused: the second claim failed: {answer!r}"]
    live = json.loads(answer)["lease"]
    with stream_limits(tick=30.0):
        before = world.keeper.version
        stream = Stream(world, token=TOKENS["reader"])
        for lease, body, want in ((ended, {"state": "idle"}, 409),
                                  (live, {"state": "idle",
                                          "stats": "not a table"}, 400)):
            status, answer = world.call(f"/api/lease/{lease}/state",
                                        token=TOKENS["reporter"],
                                        method="POST", body=body)
            if status != want:
                return [f"events refused: {body} on lease {lease} answered "
                        f"{status}, not {want}: {answer[:120]!r}"]
        kinds = stream.kinds(1.0)
        if "change" in kinds:
            failures.append(f"events refused: a refused write sent "
                            f"{kinds.count('change')} change events")
        if "comment" not in kinds:
            failures.append(f"events refused: the stream said nothing at all, "
                            f"so the wait proved nothing: {kinds}")
        if world.keeper.version != before:
            failures.append(f"events refused: the version moved from "
                            f"{before} to {world.keeper.version}")
        stream.close()
    return failures


def test_events_tick(world: World) -> list[str]:
    """With no writes at all the ages on the page still move.

    The tick is the event; the comments are what holds the connection
    between them, so the first thing down a quiet stream is a comment.
    """
    failures = []
    with stream_limits():
        stream = Stream(world, token=TOKENS["reader"])
        kinds = stream.kinds(1.5)
        if kinds[:1] != ["comment"]:
            failures.append(f"events tick: a quiet stream opened with "
                            f"{kinds[:1]}, not a comment")
        if kinds.count("change") < 2:
            failures.append(f"events tick: 1.5 s of a 0.3 s tick gave "
                            f"{kinds.count('change')} events: {kinds}")
        stream.close()
    return failures


def test_events_lifetime(world: World) -> list[str]:
    """A stream ends by itself, so an abandoned tab costs a thread for at
    most the lifetime and not for as long as the tab is unread.
    """
    failures = []
    with stream_limits(lifetime=1.0):
        opened = time.monotonic()
        stream = Stream(world, token=TOKENS["reader"])
        if stream.status != 200:
            return [f"events lifetime: the stream answered {stream.status}"]
        held = stream.wait_eof(5.0)
        elapsed = time.monotonic() - opened
        if not held:
            failures.append("events lifetime: the stream outlived 5 s of a "
                            "1 s lifetime")
        elif not 0.5 <= elapsed <= 3.0:
            failures.append(f"events lifetime: a 1 s lifetime closed after "
                            f"{elapsed:.2f} s")
        stream.close()
    return failures


def test_events_capacity(world: World) -> list[str]:
    """Past the cap a stream is refused, and closing one frees its slot."""
    failures = []
    with stream_limits(cap=2):
        open_streams = [Stream(world, token=TOKENS["reader"])
                        for _ in range(2)]
        refused = Stream(world, token=TOKENS["reader"])
        if refused.status != 503:
            failures.append(f"events cap: a third stream answered "
                            f"{refused.status}, not 503")
        else:
            try:
                key = json.loads(refused.text()).get("key")
            except json.JSONDecodeError:
                key = None
            if key != "streams":
                failures.append(f"events cap: the refusal came with the key "
                                f"{key!r}, not 'streams'")
        refused.close()
        open_streams[0].close()
        if not _waits_for_slot(world, seconds=3.0):
            failures.append("events cap: closing a stream did not free its "
                            "slot")
        for stream in open_streams:
            stream.close()
    return failures


def test_events_disconnect(world: World) -> list[str]:
    """A page that goes away mid-stream ends quietly and gives its slot back.

    Both slots are taken before either page closes, so a slot coming back
    can only come from a write that found the connection gone.
    """
    failures = []
    with stream_limits(cap=2):
        streams = [Stream(world, token=TOKENS["reader"]) for _ in range(2)]
        full = Stream(world, token=TOKENS["reader"])
        if full.status != 503:
            failures.append(f"events disconnect: a third stream answered "
                            f"{full.status}, not 503")
        full.close()
        with error_stream() as logged:
            for stream in streams:
                stream.close()
            freed = _waits_for_slot(world, seconds=3.0)
            written = logged.getvalue()
        if not freed:
            failures.append("events disconnect: closing both streams left "
                            "no slot for a new one")
        for mark in ("Traceback", "lane-keeper:"):
            if mark in written:
                failures.append(f"events disconnect: the log carries "
                                f"{mark!r}: {written[:300]!r}")
    return failures


def _waits_for_slot(world: World, seconds: float) -> bool:
    """Whether a stream can be opened before `seconds` pass.

    A closed page gives its slot back when the keeper next writes to it,
    which is some time before the case can ask.
    """
    deadline = time.monotonic() + seconds
    while True:
        stream = Stream(world, token=TOKENS["reader"])
        if stream.status == 200:
            stream.close()
            return True
        stream.close()
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


# ----- lane slots and usage meters -----------------------------------------


def test_slot_squares(world: World) -> list[str]:
    """Four squares for size 4 with used 3, three of them filled."""
    failures = []
    # The minimax pool has size 1 in the default config.
    # We need a bigger pool to test multiple squares.
    world.keeper.settings = replace(
        world.settings, pools={**world.settings.pools, "big": 4})
    # Write a lease that uses 3 units of big.
    conn = sqlite3.connect(world.db, isolation_level=None, timeout=30)
    conn.execute(
        "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
        "cost, branch, base, worktree, clone, tmux_session, window, "
        "session, state, state_since, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (REPO, 999, "hermes", "big", "Big", "big", 3,
         "lane/999", "origin/main", "/wt/tooling-999", "/clone",
         "0", "tooling-999", "coord-a", "busy", time.time(), time.time()))
    conn.close()
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"slot squares: GET / answered {status}"]
    now = now_of(page)
    # Count slots in the big pool row only.
    for line in now.split("<div class=\"pool\""):
        if '"big"' in line or 'name">big' in line:
            slots = re.findall(r'class="slot(?: slot-filled)?"', line)
            if len(slots) != 4:
                failures.append(f"slot squares: {len(slots)} slots in big, "
                                f"not 4: {line[:200]!r}")
            filled = line.count('class="slot slot-filled"')
            if filled != 3:
                failures.append(f"slot squares: {filled} filled in big, "
                                f"not 3: {line[:200]!r}")
            if "3 / 4" not in line:
                failures.append(f"slot squares: '3 / 4' not in big row: "
                                f"{line[:200]!r}")
            break
    return failures


def test_full_pool_no_warning(world: World) -> list[str]:
    """A full pool's row draws what a half pool's row draws: the same
    markup apart from the counts, and no rule paints its row or a slot
    in it with anything but the accent."""
    failures = []
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, "full": 2, "half": 2})
    conn = sqlite3.connect(world.db, isolation_level=None, timeout=30)
    for issue in (801, 802):
        conn.execute(
            "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
            "cost, branch, base, worktree, clone, tmux_session, window, "
            "session, state, state_since, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (REPO, issue, "hermes", "full", "Full", "full", 1,
             f"lane/{issue}", "origin/main", f"/wt/tooling-{issue}", "/clone",
             "0", f"tooling-{issue}", "coord-a", "busy", time.time(),
             time.time()))
    conn.execute(
        "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
        "cost, branch, base, worktree, clone, tmux_session, window, "
        "session, state, state_since, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (REPO, 803, "hermes", "half", "Half", "half", 1,
         "lane/803", "origin/main", "/wt/tooling-803", "/clone",
         "0", "tooling-803", "coord-a", "busy", time.time(), time.time()))
    conn.close()
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"full pool: GET / answered {status}"]
    now = now_of(page)
    rows = {}
    for line in now.split('<div class="pool'):
        # Only the pool row itself: the quota rows and tables follow it.
        div_end = line.find("></div>")
        if div_end < 0:
            continue
        div = line[:div_end + 6]
        for name in ("full", "half"):
            if f'<span class="name">{name}</span>' in div:
                rows[name] = div
    if set(rows) != {"full", "half"}:
        return [f"full pool: could not find full and half rows: "
                f"{sorted(rows)}"]
    for name, div in rows.items():
        if 'style=' in div:
            failures.append(f"full pool: the {name} row carries an "
                            f"inline style: {div!r}")
    # With the names, counts and aria labels masked, what is left is the
    # markup the two rows draw. It may differ only in the filled state:
    # every square of the full row filled, one of the half row's.
    def masked(div: str) -> str:
        div = re.sub(r'aria-label="[^"]*"', '', div)
        return re.sub(r'>([^<]+)<', '><', div)

    full_row = masked(rows["full"])
    half_row = masked(rows["half"])
    bare = lambda m: m.replace('class="slot slot-filled"', 'class="slot"')
    if bare(full_row) != bare(half_row):
        failures.append(
            f"full pool: the rows differ beyond the filled state: "
            f"{full_row!r} vs {half_row!r}")
    if full_row.count('class="slot slot-filled"') != 2:
        failures.append(f"full pool: the full row is not fully filled: "
                        f"{full_row!r}")
    if half_row.count('class="slot slot-filled"') != 1:
        failures.append(f"full pool: the half row is not half filled: "
                        f"{half_row!r}")
    # Every rule that selects the row or a slot in it draws only the
    # accent, however the colour is spelled or in which property it sits.
    accents = {"#2b5fd9", "#7ea6ff"}
    # Words that shape a row or a slot without spelling a colour.
    plain = {"inline", "block", "flex", "center", "solid", "dashed",
             "dotted", "none", "transparent", "currentcolor", "inherit",
             "initial", "unset", "revert", "important"}
    row_classes = {"pool"}
    for div in rows.values():
        for match in re.findall(r'class="([^"]+)"', div):
            row_classes.update(match.split())
    style = page.split('<style>')[1].split('</style>')[0]
    for sel, decls in re.findall(r'([^{}]+)\{([^{}]*)\}', style):
        # A :has() clause may still match the row, so read past it; a
        # class the rows never carry makes the rule inert and it is
        # skipped.
        while ":has(" in sel:
            sel = re.sub(r":has\([^()]*\)", '', sel)
        classes = set(re.findall(r'\.([\w-]+)', sel))
        if not classes & {"pool", "slot", "slot-filled"}:
            continue
        if not classes <= row_classes:
            continue
        for _, value in re.findall(r'([\w-]+)\s*:\s*([^;]+)', decls):
            value = value.lower()
            bad = next((h for h in re.findall(r'#[0-9a-f]{3,8}', value)
                        if h not in accents), None)
            if bad is None and re.search(r'\brgba?\(|\bhsla?\(', value):
                bad = "an rgb()/hsl() colour"
            words = set(re.findall(
                r'[a-z]{2,}',
                re.sub(r'#[0-9a-f]{3,8}|[\d.]+[a-z%]*', ' ', value)))
            if bad is None and words - plain:
                bad = sorted(words - plain)[0]
            if bad:
                failures.append(
                    f"full pool: {sel.strip()} draws {bad} on the row "
                    f"or a slot: {{{value.strip()}}}")
    return failures


def test_waiting_count(world: World) -> list[str]:
    """The pool with queued requests shows +N waiting; other pools show
    nothing. The text is normal colour; only the dot is amber."""
    failures = []
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, "wait": 2, "other": 1},
        profiles={**world.settings.profiles,
                  "wait": lane.Profile(name="wait", pool="wait",
                                       cost=1, model="Wait"),
                  "other": lane.Profile(name="other", pool="other",
                                        cost=1, model="Other")})
    # Fill the wait pool with 2 leases.
    conn = sqlite3.connect(world.db, isolation_level=None, timeout=30)
    for issue in (810, 811):
        conn.execute(
            "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
            "cost, branch, base, worktree, clone, tmux_session, window, "
            "session, state, state_since, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (REPO, issue, "hermes", "wait", "Wait", "wait", 1,
             f"lane/{issue}", "origin/main", f"/wt/tooling-{issue}", "/clone",
             "0", f"tooling-{issue}", "coord-a", "busy", time.time(),
             time.time()))
    # Fill the other pool with 1 lease.
    conn.execute(
        "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
        "cost, branch, base, worktree, clone, tmux_session, window, "
        "session, state, state_since, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (REPO, 814, "hermes", "other", "Other", "other", 1,
         "lane/814", "origin/main", "/wt/tooling-814", "/clone",
         "0", "tooling-814", "coord-a", "busy", time.time(), time.time()))
    conn.close()
    # Add two requests for the wait pool and one for the other pool.
    for issue in (812, 813):
        body = world.claim_body(issue=issue)
        body["profile"] = "wait"
        body["queue_percent"] = 100
        status, answer = world.call("/api/queue",
                                    token=TOKENS["writer"], method="POST",
                                    body=body)
        if status != 200:
            failures.append(f"waiting: enqueue {issue} failed: {answer!r}")
    # Add one request for the other pool.
    body = world.claim_body(issue=815)
    body["profile"] = "other"
    body["queue_percent"] = 100
    status, answer = world.call("/api/queue",
                                token=TOKENS["writer"], method="POST",
                                body=body)
    if status != 200:
        failures.append(f"waiting: enqueue 815 failed: {answer!r}")
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"waiting: GET / answered {status}"]
    now = now_of(page)
    # The wait pool should show +2 waiting, not +3 (which would include
    # a hypothetical request for another pool).
    if "+2 waiting" not in now:
        failures.append(f"waiting: '+2 waiting' not found: {now[:500]!r}")
    # The waiting class is what gives the count its amber dot.
    if 'class="waiting"' not in now:
        failures.append(f"waiting: no waiting class: {now[:500]!r}")
    return failures


def test_slot_zero_size(world: World) -> list[str]:
    """size 0 renders as 0 / 0 with no squares."""
    failures = []
    world.keeper.settings = replace(
        world.settings, pools={**world.settings.pools, "empty": 0})
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"zero size: GET / answered {status}"]
    now = now_of(page)
    if "0 / 0" not in now:
        failures.append(f"zero size: '0 / 0' not found: {now[:200]!r}")
    if 'class="slot"' in now and "empty" in now:
        # Make sure we're not matching slots from other pools
        for line in now.split("<div class=\"pool\""):
            if '"empty"' in line or 'name">empty' in line:
                if 'class="slot"' in line:
                    failures.append(f"zero size: empty pool has slots: "
                                    f"{line[:200]!r}")
    return failures


def test_aria_label(world: World) -> list[str]:
    """The aria-label text is exact."""
    failures = []
    world.keeper.settings = replace(
        world.settings, pools={**world.settings.pools, "aria": 3})
    # Use 2 units.
    conn = sqlite3.connect(world.db, isolation_level=None, timeout=30)
    for issue in (820, 821):
        conn.execute(
            "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
            "cost, branch, base, worktree, clone, tmux_session, window, "
            "session, state, state_since, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (REPO, issue, "hermes", "aria", "Aria", "aria", 1,
             f"lane/{issue}", "origin/main", f"/wt/tooling-{issue}", "/clone",
             "0", f"tooling-{issue}", "coord-a", "busy", time.time(),
             time.time()))
    conn.close()
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"aria label: GET / answered {status}"]
    now = now_of(page)
    expected = 'aria-label="aria: 2 of 3 units taken, 0 waiting"'
    if expected not in now:
        failures.append(f"aria label: expected {expected!r} not found: "
                        f"{now[:500]!r}")
    return failures


def test_meter_status(world: World) -> list[str]:
    """The status at 69.9, 70, 89.9, 90 and 100."""
    failures = []
    world.now = NOW
    # Each pool needs a unique name since window must be unique per pool.
    pools = {"m69": 1, "m70": 1, "m89": 1, "m90": 1, "m100": 1}
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, **pools})
    quotas = [
        {"pool": "m69", "window": "5h", "used_percent": 69.9,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        {"pool": "m70", "window": "5h", "used_percent": 70.0,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        {"pool": "m89", "window": "5h", "used_percent": 89.9,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        {"pool": "m90", "window": "5h", "used_percent": 90.0,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        {"pool": "m100", "window": "5h", "used_percent": 100.0,
         "resets_at": NOW + 3600, "fetched_at": NOW},
    ]
    status, _ = post_quota(world, quotas)
    if status != 200:
        return [f"meter status: post answered {status}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"meter status: GET / answered {status}"]
    now = now_of(page)
    vals = re.findall(r'aria-valuenow="(\d+)"', now)
    for v in ("69", "70", "89", "90", "100"):
        if v not in vals:
            failures.append(f"meter status: aria-valuenow {v} missing")
    for row in now.split('<div class="pool quota">')[1:]:
        row = row.split('</div>')[0]
        if 'aria-valuenow="69"' in row:
            if 'status-ok' not in row:
                failures.append(f"meter status: 69% has no status-ok")
            if '69% ok' not in row:
                failures.append(f"meter status: 69% has no '69% ok'")
        elif 'aria-valuenow="70"' in row:
            if 'status-warning' not in row:
                failures.append(f"meter status: 70% has no status-warning")
            if '70% warning' not in row:
                failures.append(f"meter status: 70% has no '70% warning'")
        elif 'aria-valuenow="89"' in row:
            if 'status-warning' not in row:
                failures.append(f"meter status: 89% has no status-warning")
            if '89% warning' not in row:
                failures.append(f"meter status: 89% has no '89% warning'")
        elif 'aria-valuenow="90"' in row:
            if 'status-critical' not in row:
                failures.append(f"meter status: 90% has no status-critical")
            if '90% critical' not in row:
                failures.append(f"meter status: 90% has no '90% critical'")
        elif 'aria-valuenow="100"' in row:
            if 'status-critical' not in row:
                failures.append(f"meter status: 100% has no status-critical")
            if '100% critical' not in row:
                failures.append(f"meter status: 100% has no '100% critical'")
    return failures


def test_meter_tick(world: World) -> list[str]:
    """The elapsed tick sits at 50 % for both a 5-hour and a week window,
    clamps to 0 % and 100 % at the boundaries, and is absent when there
    is no resets_at."""
    failures = []
    world.now = NOW
    pools = {"tick5": 1, "tickw": 1, "tickp": 1, "tickf": 1, "tickn": 1}
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, **pools})
    # Post the quotas through the API. A window with no reset time is
    # one that has not started, and it draws no tick.
    api_quotas = [
        {"pool": "tick5", "window": "5h", "used_percent": 50.0,
         "resets_at": NOW + 2.5 * 3600, "fetched_at": NOW},
        {"pool": "tickw", "window": "week", "used_percent": 50.0,
         "resets_at": NOW + 3.5 * 86400, "fetched_at": NOW},
        {"pool": "tickp", "window": "5h", "used_percent": 30.0,
         "resets_at": NOW - 3600, "fetched_at": NOW},
        {"pool": "tickf", "window": "5h", "used_percent": 30.0,
         "resets_at": NOW + 10 * 3600, "fetched_at": NOW},
        {"pool": "tickn", "window": "5h", "used_percent": 30.0,
         "resets_at": None, "fetched_at": NOW},
    ]
    status, _ = post_quota(world, api_quotas)
    if status != 200:
        return [f"meter tick: post answered {status}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"meter tick: GET / answered {status}"]
    now = now_of(page)
    # Middle of 5h: 50%
    if 'style="left:50.0%"' not in now:
        failures.append(f"meter tick: 50% tick not found: {now[:500]!r}")
    # Middle of week: 50%
    if now.count('style="left:50.0%"') < 2:
        failures.append(f"meter tick: expected two 50% ticks: {now[:500]!r}")
    # Past resets_at: should have 100%
    if 'style="left:100.0%"' not in now:
        failures.append(f"meter tick: 100% clamp not found: {now[:500]!r}")
    # Future past length: should have 0%
    if 'style="left:0.0%"' not in now:
        failures.append(f"meter tick: 0% clamp not found: {now[:500]!r}")
    # No resets_at: no tick at all
    tick_count = now.count('class="tick"')
    if tick_count != 4:
        failures.append(f"meter tick: {tick_count} ticks, expected 4: "
                        f"{now[:500]!r}")
    # The row with no reset time is the only one that draws no tick, and
    # it still carries its percent.
    rows = [line.split("</div>")[0]
            for line in now.split('<div class="pool quota">')[1:]]
    idle = [row for row in rows if 'class="tick"' not in row]
    if len(idle) != 1:
        failures.append(f"meter tick: {len(idle)} rows draw no tick, not "
                        f"one: {now[:400]!r}")
    elif 'aria-valuenow="30"' not in idle[0]:
        failures.append(f"meter tick: the row with no reset time carries no "
                        f"percent: {idle[0][:160]!r}")
    return failures


def test_meter_aria_valuenow(world: World) -> list[str]:
    """aria-valuenow is right for various percents."""
    failures = []
    world.now = NOW
    pools = {"av0": 1, "av50": 1, "av100": 1}
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, **pools})
    quotas = [
        {"pool": "av0", "window": "5h", "used_percent": 0.0,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        {"pool": "av50", "window": "5h", "used_percent": 50.5,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        {"pool": "av100", "window": "5h", "used_percent": 100.0,
         "resets_at": NOW + 3600, "fetched_at": NOW},
    ]
    status, _ = post_quota(world, quotas)
    if status != 200:
        return [f"meter aria: post answered {status}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"meter aria: GET / answered {status}"]
    now = now_of(page)
    if 'aria-valuenow="0"' not in now:
        failures.append(f"meter aria: 0% not found: {now[:300]!r}")
    if 'aria-valuenow="50"' not in now:
        failures.append(f"meter aria: 50% not found: {now[:300]!r}")
    if 'aria-valuenow="100"' not in now:
        failures.append(f"meter aria: 100% not found: {now[:300]!r}")
    return failures


def test_meter_no_bar_for_stale(world: World) -> list[str]:
    """Stale and error rows have no bar."""
    failures = []
    world.now = NOW
    pools = {"ns0": 1, "ns1": 1, "ns2": 1}
    world.keeper.settings = replace(
        world.settings,
        pools={**world.settings.pools, **pools})
    quotas = [
        # Fresh row with bar
        {"pool": "ns0", "window": "5h", "used_percent": 50.0,
         "resets_at": NOW + 3600, "fetched_at": NOW},
        # Error row: no bar
        {"pool": "ns1", "error": "timeout", "fetched_at": NOW},
        # Stale row: no bar
        {"pool": "ns2", "window": "5h", "used_percent": 30.0,
         "resets_at": NOW + 3600, "fetched_at": NOW - 901},
    ]
    status, _ = post_quota(world, quotas)
    if status != 200:
        return [f"meter stale: post answered {status}"]
    status, page = world.call("/", token=TOKENS["reader"])
    if status != 200:
        return [f"meter stale: GET / answered {status}"]
    now = now_of(page)
    # Error and stale rows should not have usage-bar
    error_stale = now.split("<div class=\"pool quota\">")
    for segment in error_stale:
        if "timeout" in segment or "stale since" in segment:
            if 'class="usage-bar"' in segment:
                failures.append(f"meter stale: error/stale row has bar: "
                                f"{segment[:200]!r}")
    return failures


CASES = [
    ("no-token", test_no_token, 1),
    ("browser-login", test_browser_login, 1),
    ("basic-never-writes", test_basic_never_writes, 1),
    ("reader", test_reader, 1),
    ("reporter", test_reporter, 1),
    ("release-race", test_release_race, 1),
    ("race", test_race, 1),
    ("same-issue", test_same_issue, 2),
    ("default-branch", test_default_branch, 1),
    ("history", test_history, 1),
    ("history-window", test_history_window, 1),
    ("dashboard", test_dashboard, 1),
    ("dashboard-live", test_dashboard_live, 1),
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
    ("quota-snapshot", test_quota_snapshot, 1),
    ("quota-round-trip", test_quota_reporter_round_trip, 1),
    ("keeper-layout", test_keeper_file_layout, 1),
    ("quota-refusal", test_quota_refusal, 1),
    ("quota-role", test_quota_role, 1),
    ("quota-dashboard", test_quota_dashboard, 1),
    ("quota-idle", test_quota_window_without_a_reset, 1),
    ("quota-own-pool", test_quota_pool_of_its_own, 1),
    ("quota-own-pool-drawing", test_quota_pool_of_its_own_drawing, 1),
    ("quota-unconfigured", test_quota_dashboard_unconfigured, 1),
    ("slot-squares", test_slot_squares, 1),
    ("full-pool-no-warning", test_full_pool_no_warning, 1),
    ("waiting-count", test_waiting_count, 1),
    ("zero-size", test_slot_zero_size, 1),
    ("aria-label", test_aria_label, 1),
    ("meter-status", test_meter_status, 1),
    ("meter-tick", test_meter_tick, 1),
    ("meter-aria", test_meter_aria_valuenow, 1),
    ("meter-no-stale-bar", test_meter_no_bar_for_stale, 1),
    ("events-role", test_events_roles, 1),
    ("events-change", test_events_change, 1),
    ("events-refused", test_events_refused, 1),
    ("events-tick", test_events_tick, 1),
    ("events-lifetime", test_events_lifetime, 1),
    ("events-capacity", test_events_capacity, 1),
    ("events-disconnect", test_events_disconnect, 1),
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

#!/usr/bin/env python3
"""The lane record's service: one owner for the record, and a dashboard.

The record is the leases table in `lib/lane.py`, and its rules stay
there. This module adds the token, the role and the page.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import sqlite3
import ssl
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import lane

# What a reporter may post: a lane's state, and the provider quota read
# beside it. Each rule is the whole path, so a near miss is refused.
REPORTER_POSTS = (r"/api/lease/\d+/state", r"/api/quota")

# The roles a token can carry, from the strongest to the weakest.
WRITER = "writer"
REPORTER = "reporter"
READER = "reader"

# Which role is the stronger one. A digest listed twice is one
# credential, and it should not matter which list it is in.
ROLE_RANK = {WRITER: 3, REPORTER: 2, READER: 1}

# The port the service listens on when the settings name none.
DEFAULT_PORT = 8787

# The forge the dashboard links to when the settings name none.
DEFAULT_WEB = "https://github.com"

# How many finished lanes the history shows when the caller names no
# limit, and the most it will show.
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

# How many days back the history reaches when the caller names no
# window, and the most it will reach.
DEFAULT_DAYS = 7
MAX_DAYS = 365

# The seconds in a day, the width of the window the history reaches over.
DAY_SECONDS = 86400

# The bound that reaches every finished lane. A lane the old record
# imported without a finishing time counts as finished at the epoch, so
# this bound reaches it too.
ALL_TIME = 0.0

# The windows a provider's quota is measured over. A row names one, and
# draws that window's bar, so an unmapped name is refused.
QUOTA_WINDOWS = ("5h", "week")

# The seconds in each quota window, for the elapsed tick.
WINDOW_LENGTHS = {"5h": 5 * 3600, "week": 7 * 86400}

# The latest time a quota row may name. `time.localtime` raises on a year
# past any calendar and on the `Infinity` `json.loads` reads, and an
# unrenderable stored value is a 500 for every reader. The bound is 2100.
QUOTA_TIME_MAX = 4_102_444_800.0

# A quota row this old says the fetch stopped, not that the plan is as
# it was: the reporter asks every five minutes, so a quarter of an hour
# is several missed runs and nothing else.
QUOTA_STALE_SECONDS = 900.0

# A pool name has to be non-empty and at most this long, the same bound
# `parse_quotas` holds in `lib/lane.py`, so the settings reader refuses
# what this service would refuse later at a cost.
QUOTA_POOL_CHARS = 64

# What an error key looks like: it is the whole of what a failed fetch
# says, so it stays a key.
QUOTA_ERROR_KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")

# The seconds after which a stream says the record changed when it did
# not. The ages on the page read off the moment it was rendered, so
# without this a quiet stretch freezes them.
STREAM_TICK_SECONDS = 60.0

# The seconds between the comments that keep a quiet stream open
# through a proxy.
STREAM_KEEPALIVE_SECONDS = 15.0

# How long one stream stays open. A browser reconnects by itself, so a
# half-open one costs a thread for at most this long.
STREAM_LIFETIME_SECONDS = 3600.0

# How many streams are open at once. Each holds a thread of the server
# for as long as the page that opened it is watching.
MAX_STREAMS = 8

# The open streams' slots, taken without waiting.
STREAM_SLOTS = threading.BoundedSemaphore(MAX_STREAMS)


class BadRequest(Exception):
    """A request the service cannot read.

    A refusal is the record saying no; this is the service saying it
    could not read what it was sent.
    """
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


# ----- the settings --------------------------------------------------------

@dataclass(frozen=True)
class Token:
    """A token's digest, and the role it carries.

    The settings hold the digest and never the token: a settings file
    that leaks hands out nothing that can be used.
    """

    digest: str
    role: str


@dataclass(frozen=True)
class Settings:
    """The service's settings."""

    path: Path
    host: str
    port: int
    database: Path
    pools: dict[str, int]
    profiles: dict[str, lane.Profile]
    tokens: tuple[Token, ...]
    cert: Path | None
    key: Path | None
    web: str


def settings_path() -> Path:
    """Where the service's settings live."""
    override = os.environ.get("LANE_KEEPER_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "agent-tools" / "lane-keeper.toml"


def load_settings(path: Path | None = None) -> Settings:
    """The service's settings, read once and refused on anything missing.

    The pools and the profiles are the tables `lanes.toml` carries, read
    by the same reader, so a pool's cap is the same number wherever it
    is written down.
    """
    path = Path(path) if path is not None else settings_path()
    if not path.is_file():
        raise lane.Refusal("config", f"{path} does not exist")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise lane.Refusal("config", f"{path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise lane.Refusal("config", f"{path}: {exc}") from exc

    listen = lane.section(raw, "listen", path)
    host = listen.get("host", "127.0.0.1")
    if not isinstance(host, str) or not host:
        raise lane.Refusal("config", f"{path}: [listen] names no host")
    port = listen.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise lane.Refusal("config", f"{path}: [listen] port {port!r} is not "
                                    "a port number")

    database = raw.get("database")
    if not isinstance(database, str) or not database:
        raise lane.Refusal("config", f"{path} does not set database")

    pools = lane.parse_pools(raw, path)
    if not pools:
        raise lane.Refusal("config", f"{path} defines no pool")
    profiles = lane.parse_profiles(raw, path, pools)

    tokens = []
    for entry in raw.get("tokens", []):
        if not isinstance(entry, dict):
            raise lane.Refusal("config", f"{path}: a token is not a table")
        role = entry.get("role")
        if role not in ROLE_RANK:
            raise lane.Refusal("config", f"{path}: token role {role!r} is "
                                        "none of writer, reporter, reader")
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}",
                                                           digest):
            raise lane.Refusal("config", f"{path}: a token's sha256 is not a "
                                        "64-character hex digest")
        tokens.append(Token(digest=digest.lower(), role=role))
    if not tokens:
        raise lane.Refusal("config", f"{path} defines no token")

    tls = lane.section(raw, "tls", path)
    cert = tls.get("cert")
    key = tls.get("key")
    if (cert is None) != (key is None):
        raise lane.Refusal("config", f"{path}: [tls] names a certificate "
                                    "without a key, or a key without a "
                                    "certificate")
    for name, value in (("cert", cert), ("key", key)):
        if value is not None and (not isinstance(value, str) or not value):
            raise lane.Refusal("config", f"{path}: [tls] {name} is not a path")

    web = lane.section(raw, "web", path).get("base", DEFAULT_WEB)
    if not isinstance(web, str) or not web:
        raise lane.Refusal("config", f"{path}: [web] base is not a URL")

    return Settings(
        path=path,
        host=host,
        port=port,
        database=Path(database).expanduser(),
        pools=pools,
        profiles=profiles,
        tokens=tuple(tokens),
        cert=Path(cert).expanduser() if cert else None,
        key=Path(key).expanduser() if key else None,
        web=web.rstrip("/"),
    )


# ----- the tokens ----------------------------------------------------------

def role_for(settings: Settings, header: str | None) -> str | None:
    """The role the token carries, or None when it carries none.

    The token is compared by its digest. Basic carries it as the
    password, because a browser can send no bearer token by itself.
    """
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) != 2:
        return None
    scheme, token = parts[0].lower(), parts[1].strip()
    if scheme == "basic":
        try:
            pair = base64.b64decode(token, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        token = pair.partition(":")[2]
    elif scheme != "bearer":
        return None
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    role = None
    for token in settings.tokens:
        if not hmac.compare_digest(token.digest, digest):
            continue
        if role is None or ROLE_RANK[token.role] > ROLE_RANK[role]:
            role = token.role
    return role


# ----- the record ----------------------------------------------------------

class Store:
    """The record's database, one connection per thread.

    A SQLite connection belongs to the thread that made it, and the
    service answers on a thread per request.
    """

    def __init__(self, path: Path):
        self.path = path
        self._local = threading.local()

    def connection(self) -> sqlite3.Connection:
        """This thread's connection to the record."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = lane.open_db(self.path)
            self._local.conn = conn
        # The record's shape is checked on the way in, so a database
        # from an earlier version is brought up to date.
        lane.ensure_schema(conn)
        return conn


class Keeper:
    """What the handler needs: the settings and the record."""

    def __init__(self, settings: Settings, clock=None):
        self.settings = settings
        self.store = Store(settings.database)
        # The clock the record is read at. A case that pins the moment
        # passes its own, so the window it reads is the one it set.
        self.clock = clock if clock is not None else time.time
        # How many times the record has been written. One counter for
        # every open stream, so a write costs one notify and a stream
        # reads no database to know when to speak.
        self.version = 0
        self.written = threading.Condition()

    def changed(self) -> None:
        """Mark the record written, and wake every stream waiting on it."""
        with self.written:
            self.version += 1
            self.written.notify_all()

    def wait_change(self, seen: int, timeout: float) -> int:
        """The version, once it leaves `seen` or `timeout` runs out.

        A version still equal to `seen` is the timeout's own answer.
        """
        with self.written:
            self.written.wait_for(lambda: self.version != seen,
                                  timeout=timeout)
            return self.version

    def moment(self) -> float:
        """The moment the record is read at."""
        return self.clock()

    def now(self) -> dict:
        """The lanes that are live, the requests waiting, what each pool
        has taken, and what the providers' windows showed."""
        conn = self.store.connection()
        moment = self.moment()
        leases = [lane.lease_record(row, moment, None)
                  for row in lane.live_leases(conn)]
        pools = [{"pool": name,
                  "used": lane.pool_used(conn, name),
                  "size": size}
                 for name, size in self.settings.pools.items()]
        waiting = []
        positions: dict[str, int] = {}
        for row in lane.queued_requests(conn):
            positions[row["pool"]] = positions.get(row["pool"], 0) + 1
            waiting.append(lane.queue_record(row, positions[row["pool"]],
                                             moment))
        failed = [lane.queue_record(row, None, moment)
                  for row in lane.failed_requests(conn)]
        return {"now": moment, "leases": leases, "pools": pools,
                "queue": waiting, "failed": failed,
                "quotas": self.quotas()}

    def quotas(self) -> list[dict]:
        """What the providers' windows showed when the reporter last read
        them. A pool the reporter left unnamed draws no bar.
        """
        conn = self.store.connection()
        rows = conn.execute("SELECT * FROM quota "
                            "ORDER BY pool, window").fetchall()
        quotas = []
        for row in rows:
            quota = {"pool": row["pool"], "fetched_at": row["fetched_at"]}
            if row["error"]:
                quota["error"] = row["error"]
            else:
                quota["window"] = row["window"]
                quota["used_percent"] = row["used_percent"]
                quota["resets_at"] = row["resets_at"]
            quotas.append(quota)
        return quotas

    def history(self, limit: int, since: float) -> list[dict]:
        """The lanes that have ended, the newest first.

        `since` is how far back a lane may have finished. A lane with no
        finishing time counts as finished at the epoch, so the bound that
        reaches every row reaches it too.
        """
        conn = self.store.connection()
        rows = conn.execute(
            "SELECT * FROM leases WHERE state = ? "
            "AND COALESCE(finished_at, 0) >= ? "
            "ORDER BY finished_at DESC, id DESC LIMIT ?",
            (lane.RELEASED, since, limit)).fetchall()
        moment = self.moment()
        return [lane.lease_record(row, moment, None) for row in rows]


# ----- the import ----------------------------------------------------------

# The columns a lease carries, in the order the record holds them.
LEASE_COLUMNS = (
    "id", "repo", "issue", "harness", "profile", "model", "pool", "cost",
    "branch", "base", "base_sha", "worktree", "clone", "tmux_session",
    "window", "window_opened_at", "session", "harness_session", "state",
    "state_since", "created_at", "finished_at", "outcome", "pr", "pr_state",
    "brief", "queue_id", "stats",
)

# The value each column takes in an older database.
IMPORT_DEFAULTS = {
    "base_sha": "",
    "window_opened_at": 0,
    "harness_session": "",
    "finished_at": None,
    "outcome": None,
    "pr": None,
    "pr_state": None,
    "brief": "",
    "queue_id": None,
    "stats": None,
}


def import_leases(settings: Settings, source: Path) -> int:
    """Copy the leases of an old database into the record.

    The ids are kept, so the history continues where it stopped. An
    import that lands a lease on an id the record holds is refused:
    the record has one owner.
    """
    if not source.is_file():
        raise lane.Refusal("import", f"{source} does not exist")
    old = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30.0)
    old.row_factory = sqlite3.Row
    try:
        rows = old.execute("SELECT * FROM leases").fetchall()
    except sqlite3.Error as exc:
        raise lane.Refusal("import",
                           f"{source} holds no leases table: {exc}") from None
    finally:
        old.close()

    conn = Keeper(settings).store.connection()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            held = conn.execute("SELECT id FROM leases WHERE id = ?",
                                (row["id"],)).fetchone()
            if held is not None:
                raise lane.Refusal("import",
                                   f"lease {row['id']} is already in the "
                                   "record")
            columns = set(row.keys())
            values = []
            for column in LEASE_COLUMNS:
                if column in columns:
                    values.append(row[column])
                elif column in IMPORT_DEFAULTS:
                    values.append(IMPORT_DEFAULTS[column])
                else:
                    raise lane.Refusal("import",
                                       f"lease {row['id']} records no "
                                       f"{column}")
            conn.execute(
                f"INSERT INTO leases ({','.join(LEASE_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(LEASE_COLUMNS))})", values)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    print(f"imported {len(rows)} leases from {source}")
    return 0


# ----- the page ------------------------------------------------------------

def clock(timestamp: float | None) -> str:
    """The time of day, as the page shows it."""
    if not timestamp:
        return "-"
    return time.strftime("%H:%M", time.localtime(timestamp))


def stamp(timestamp: float | None) -> str:
    """The day and the time, as the page shows it."""
    if not timestamp:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))


def issue_link(settings: Settings, repo: str, issue: int) -> str:
    """The issue, linked."""
    return (f"<a href=\"{html.escape(f'{settings.web}/{repo}/issues/{issue}')}\">"
            f"{html.escape(repo)}#{issue}</a>")


PILLS = {"busy": "s-busy", "starting": "s-starting", "idle": "s-idle",
         "stopped": "s-stopped", "merged": "o-merged", "closed": "o-closed",
         "abandoned": "o-abandoned", "open": "p-open"}


def pill(value: str | None) -> str:
    """A state, an outcome or a PR state as a coloured pill.

    A value with no colour of its own wears the neutral pill, so an
    unlisted outcome still reads as a pill.
    """
    if not value:
        return "<span class=\"muted\">-</span>"
    cls = PILLS.get(str(value), "")
    if cls:
        return (f"<span class=\"pill {cls}\">"
                f"{html.escape(str(value))}</span>")
    return f"<span class=\"pill\">{html.escape(str(value))}</span>"


def pull_link(settings: Settings, repo: str, number: int | None,
              state: str | None) -> str:
    """The pull request, linked, with the state it is in."""
    if not number:
        return "<span class=\"muted\">-</span>"
    link = (f"<a href=\"{html.escape(f'{settings.web}/{repo}/pull/{number}')}\">"
            f"#{number}</a>")
    if state:
        link += f" {pill(str(state))}"
    return link


def reset_time(timestamp: float | None) -> str:
    """The day and the hour a window rolls over, in the page's own time."""
    if not timestamp:
        return ""
    return time.strftime("%a %H:%M", time.localtime(timestamp))


def _usage_status(used_percent: float) -> str:
    """The status word for a usage percent.

    Below 70 is ok, 70 up is warning, 90 up is critical.
    """
    if used_percent >= 90:
        return "critical"
    if used_percent >= 70:
        return "warning"
    return "ok"


def _usage_bar(used_percent: float, quota: dict, moment: float) -> str:
    """A thin usage meter with an optional elapsed tick.

    The track is a light step of the fill's hue; the bar carries the
    percent and the status word.
    """
    status = _usage_status(used_percent)
    percent = max(0, min(100, int(used_percent)))
    # The tick is at the fraction of the window already elapsed.
    tick = ""
    resets_at = quota.get("resets_at")
    window = quota.get("window")
    if resets_at is not None and window in WINDOW_LENGTHS:
        length = WINDOW_LENGTHS[window]
        fraction = 1 - (resets_at - moment) / length
        fraction = max(0.0, min(1.0, fraction))
        tick = (f'<span class="tick" style="left:{fraction * 100}%"'
                f' title="{round(fraction * 100)}% of the window elapsed"></span>')
    return (f'<span class="usage-bar" role="meter"'
            f' aria-valuemin="0" aria-valuemax="100"'
            f' aria-valuenow="{percent}">'
            f'<span class="usage-fill status-{status}"'
            f' style="width:{percent}%"></span>'
            f'{tick}</span>')


def quota_rows(quotas: list[dict], moment: float) -> str:
    """One row per provider window, under the pool bar it caps. A fresh
    row draws a usage meter with its status and an elapsed tick; a stale
    row or a failed fetch draws no bar.
    """
    rows = []
    for quota in quotas:
        window = html.escape(str(quota.get("window") or "quota"))
        error = quota.get("error")
        fetched = float(quota.get("fetched_at") or 0.0)
        if moment - fetched > QUOTA_STALE_SECONDS:
            # An error row ages too: a reporter that stopped would
            # otherwise leave its last failure reading as this minute's.
            detail = html.escape(f"stale since {clock(fetched)}"
                                 + (f" {error}" if error else ""))
            bar = ""
        elif error:
            detail = html.escape(str(error))
            bar = ""
        else:
            used = float(quota.get("used_percent") or 0.0)
            status = _usage_status(used)
            bar = _usage_bar(used, quota, moment)
            resets = reset_time(quota.get("resets_at"))
            percent = max(0, min(100, int(used)))
            detail = html.escape(f"{percent}% {status}"
                                 + (f" · resets {resets}" if resets else ""))
        rows.append(f"<div class=\"pool quota\"><span class=\"name\">usage "
                    f"{window}</span>{bar}"
                    f"<span class=\"muted\">{detail}</span></div>")
    return "".join(rows)


def pool_bars(settings: Settings, pools: list[dict],
              quotas: list[dict], queue: list[dict],
              moment: float) -> str:
    """One slot row per pool: filled squares for used units, outlined for
    free. A waiting count in amber when requests sit in the queue for this
    pool. Under each pool, the usage meters for its provider windows.

    A quota naming no lane pool is drawn after the pools, and only while
    it is fresh.
    """
    by_pool: dict[str, list[dict]] = {}
    for quota in quotas:
        by_pool.setdefault(str(quota.get("pool")), []).append(quota)
    # Count queued requests per pool.
    waiting_by_pool: dict[str, int] = {}
    for req in queue:
        p = str(req.get("pool"))
        waiting_by_pool[p] = waiting_by_pool.get(p, 0) + 1
    bars = []
    lane_pools = {str(pool["pool"]) for pool in pools}
    for pool in pools:
        size = int(pool["size"])
        used = int(pool["used"])
        name = html.escape(str(pool["pool"]))
        # Draw one square per unit of size.
        squares = ""
        for i in range(size):
            if i < used:
                squares += '<span class="slot slot-filled"></span>'
            else:
                squares += '<span class="slot"></span>'
        # Waiting count: only when the queue holds requests for this pool.
        wait = waiting_by_pool.get(str(pool["pool"]), 0)
        wait_html = ""
        if wait > 0:
            wait_html = f'<span class="waiting">+{wait} waiting</span>'
        aria_label = f"{pool['pool']}: {used} of {size} units taken, {wait} waiting"
        bars.append(
            f'<div class="pool" role="img" aria-label="{html.escape(aria_label)}">'
            f'<span class="name">{name}</span>'
            f'<span class="slots">{squares}</span>'
            f'<span class="muted">{used} / {size}</span>'
            f'{wait_html}'
            "</div>")
        bars.append(quota_rows(by_pool.get(str(pool["pool"]), []), moment))
    for name in sorted(by_pool):
        if name in lane_pools:
            continue
        # A plan of its own goes when it stops being read, and its name
        # goes with it.
        rows = [row for row in by_pool[name]
                if moment - float(row.get("fetched_at") or 0.0)
                <= QUOTA_STALE_SECONDS]
        if not rows:
            continue
        label = html.escape(name)
        bars.append(
            f'<div class="pool" role="img" '
            f'aria-label="{label}: provider plan">'
            f'<span class="name">{label}</span>'
            "</div>")
        bars.append(quota_rows(rows, moment))
    return "".join(bars)


def queue_rows(settings: Settings, queue: list[dict],
               failed: list[dict]) -> str:
    """The requests waiting for a unit, and the ones that failed.

    The rows stand beside the pool bars: a queue nobody can see is a
    queue nobody waits for.
    """
    rows = []
    for request in queue:
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(request['position']))}</td>"
            f"<td>{html.escape(str(request['pool']))}</td>"
            f"<td>{issue_link(settings, str(request['repo']), int(request['issue']))}</td>"
            f"<td>{html.escape(str(request['session']))}</td>"
            f"<td>{lane.human_age(request['age_seconds'])}</td>"
            "</tr>")
    if not rows:
        rows.append("<tr><td colspan=\"5\" class=\"muted\">no request is "
                    "waiting</td></tr>")
    tables = [
        "<table class=\"queue\"><thead><tr><th>POS</th><th>POOL</th>"
        "<th>REPO#ISSUE</th><th>SESSION</th><th>AGE</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"]
    if failed:
        rows = []
        for request in failed:
            rows.append(
                "<tr>"
                f"<td>{html.escape(str(request['id']))}</td>"
                f"<td>{html.escape(str(request['pool']))}</td>"
                f"<td>{issue_link(settings, str(request['repo']), int(request['issue']))}</td>"
                f"<td>{html.escape(str(request['session']))}</td>"
                f"<td>{lane.human_age(request['age_seconds'])}</td>"
                f"<td>{html.escape(str(request['detail']))}</td>"
                "</tr>")
        tables.append(
            "<table class=\"queue\"><thead><tr><th>ID</th><th>POOL</th>"
            "<th>REPO#ISSUE</th><th>SESSION</th><th>AGE</th><th>FAILED</th>"
            f"</tr></thead><tbody>{''.join(rows)}</tbody></table>")
    return "".join(tables)


def _stat_int(stats: dict, key: str) -> int | None:
    """A stat as a count, or None when it holds something else.

    A row written before the endpoint validated its stats may hold
    anything; the page renders it as a dash, never a blank.
    """
    value = stats.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def progress_cell(lease: dict) -> str:
    """One lane's progress, as a compact cell.

    Every part a source did not give is left out, and a lane with
    nothing to show carries a dash: a missing worktree or log is a
    gap, not a failure.
    """
    stats = lease.get("stats") or {}
    if not isinstance(stats, dict):
        stats = {}
    parts = []
    commits = _stat_int(stats, "commits")
    if commits is not None:
        parts.append(f"{commits} commits")
    inserted = _stat_int(stats, "inserted")
    deleted = _stat_int(stats, "deleted")
    if inserted is not None or deleted is not None:
        parts.append(f"+{inserted or 0}/−{deleted or 0}")
    turns = _stat_int(stats, "turns")
    if turns is not None:
        parts.append(f"{turns} turns")
    fill = _stat_int(stats, "context_fill")
    if fill is not None:
        parts.append(f"ctx {fill}%")
    checks = stats.get("checks")
    if isinstance(checks, dict):
        counted = {key: _stat_int(checks, key)
                   for key in ("pass", "fail", "pending", "skipped")}
        if all(value is not None for value in counted.values()):
            total = sum(counted[key] or 0
                        for key in ("pass", "fail", "pending"))
            label = f"checks {counted['pass']}/{total}"
            if counted["fail"]:
                label += f" ({counted['fail']} failing)"
            if counted["skipped"]:
                label += f" {counted['skipped']} skipped"
            parts.append(label)
    if isinstance(stats.get("last_tool"), str):
        age = _stat_int(stats, "last_tool_age")
        when = lane.human_age(age) if age is not None else "-"
        parts.append(f"last: {stats['last_tool']} {when}")
    if not parts:
        return "<span class=\"muted\">-</span>"
    return ("<span class=\"muted\"> · </span>"
            .join(html.escape(part) for part in parts))


def final_cell(lease: dict) -> str:
    """One ended lane's final numbers: its commits, its turns, its tokens."""
    stats = lease.get("stats") or {}
    if not isinstance(stats, dict):
        stats = {}
    parts = []
    commits = _stat_int(stats, "commits")
    if commits is not None:
        parts.append(f"{commits} commits")
    turns = _stat_int(stats, "turns")
    if turns is not None:
        parts.append(f"{turns} turns")
    tokens = stats.get("tokens")
    if isinstance(tokens, dict):
        counted = [_stat_int(tokens, key)
                   for key in ("input", "output", "cache_read")]
        if all(value is not None for value in counted):
            parts.append(f"{sum(counted):,} tokens")
    if not parts:
        return "<span class=\"muted\">-</span>"
    return ("<span class=\"muted\"> · </span>"
            .join(html.escape(part) for part in parts))


def now_section(settings: Settings, leases: list[dict], pools: list[dict],
                queue: list[dict], failed: list[dict],
                quotas: list[dict], moment: float) -> str:
    """The lanes that are live."""
    rows = []
    for lease in leases:
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(lease['id']))}</td>"
            f"<td>{issue_link(settings, str(lease['repo']), int(lease['issue']))}</td>"
            f"<td>{html.escape(str(lease['window']))}</td>"
            f"<td>{html.escape(str(lease['harness']))}"
            f"<span class=\"muted\">/{html.escape(str(lease['profile']))}</span></td>"
            "<td>"
            f"{pill(str(lease['state']))}"
            f"<span class=\"muted\">for {lane.human_age(lease['state_age_seconds'])}</span>"
            f"<span class=\"muted\">as of {clock(lease['state_since'])}</span>"
            "</td>"
            f"<td>{pull_link(settings, str(lease['repo']), lease['pr'], lease['pr_state'])}</td>"
            f"<td>{progress_cell(lease)}</td>"
            "</tr>")
    if not rows:
        rows.append("<tr><td colspan=\"7\" class=\"muted\">no lane is live"
                    "</td></tr>")
    return (
        "<section id=\"now\">"
        "<h2>Now</h2>"
        f"<div class=\"pools\">{pool_bars(settings, pools, quotas, queue, moment)}</div>"
        f"{queue_rows(settings, queue, failed)}"
        "<table><thead><tr><th>ID</th><th>REPO#ISSUE</th><th>WINDOW</th>"
        "<th>HARNESS</th><th>STATE</th><th>PR</th><th>PROGRESS</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        "</section>")


def history_section(settings: Settings, leases: list[dict], days: int) -> str:
    """The lanes that have ended, the newest first, over the last `days`."""
    rows = []
    for lease in leases:
        started = lease["created_at"]
        finished = lease["finished_at"]
        duration = ""
        if started and finished:
            duration = lane.human_age(finished - started)
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(lease['id']))}</td>"
            f"<td>{issue_link(settings, str(lease['repo']), int(lease['issue']))}</td>"
            f"<td>{stamp(started)}</td>"
            f"<td>{stamp(finished)}</td>"
            f"<td>{html.escape(duration)}</td>"
            f"<td>{pill(lease['outcome'])}</td>"
            f"<td>{pull_link(settings, str(lease['repo']), lease['pr'], lease['pr_state'])}</td>"
            f"<td>{final_cell(lease)}</td>"
            "</tr>")
    if not rows:
        rows.append("<tr><td colspan=\"8\" class=\"muted\">no lane has ended"
                    "</td></tr>")
    window = "day" if days == 1 else "days"
    return (
        "<section id=\"history\">"
        f"<h2>History · last {days} {window}</h2>"
        "<table><thead><tr><th>ID</th><th>REPO#ISSUE</th><th>STARTED</th>"
        "<th>FINISHED</th><th>DURATION</th><th>OUTCOME</th><th>PR</th>"
        "<th>PROGRESS</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        "</section>")


STYLE = """
:root { color-scheme: light dark; }
body { margin: 0; padding: 1.5rem; background: #fbfbfd; color: #16181d;
       font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }
h1 { font-size: 1.1rem; margin: 0; }
h2 { font-size: 0.8rem; margin: 0 0 0.6rem; text-transform: uppercase;
     letter-spacing: 0.08em; color: #5a6070; }
header { margin-bottom: 1.5rem; }
header p { margin: 0.3rem 0 0; }
section { margin-bottom: 2rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: 0.35rem 0.7rem 0.35rem 0;
         border-bottom: 1px solid #d8dbe2; white-space: nowrap; }
th { font-weight: 600; color: #5a6070; }
a { color: #2b5fd9; text-decoration: none; }
a:hover { text-decoration: underline; }
.muted { color: #6b7180; margin-left: 0.4rem; }
.pill { display: inline-block; padding: 0 0.5em; border-radius: 0.7em;
        font-weight: 600; font-size: 0.85em; }
.s-busy { background: #fde3ba; color: #7a4b00; }
.s-starting { background: #d7e3fb; color: #1c3f8f; }
.s-idle { background: #e3e6ec; color: #4a5060; }
.s-stopped { background: #fbd9d9; color: #8f1d1d; }
.o-merged { background: #cdefd8; color: #14652a; }
.o-closed, .o-abandoned, .p-open { background: #dfe9d7; color: #3d5c2a; }
.p-open { background: #d7e3fb; color: #1c3f8f; }
.pools { margin-bottom: 0.8rem; }
.pool { display: flex; align-items: center; gap: 0.6rem; margin-bottom: 0.3rem; }
.pool .name { width: 9rem; }
.pool .slots { display: flex; gap: 2px; align-items: center; }
.pool .slot { display: inline-block; width: 8px; height: 8px; border: 1px solid #2b5fd9; }
.pool .slot-filled { background: #2b5fd9; }
.pool .waiting { font-size: 0.85em; white-space: nowrap; }
.pool .waiting::before {
  content: ""; display: inline-block; width: 4px; height: 4px;
  border-radius: 50%; background: #d99a1e; margin-right: 3px; vertical-align: middle;
}
.pool .muted { margin-left: 0; width: 6rem; }
.pool.quota { margin-bottom: 0.15rem; font-size: 0.9em; }
.pool.quota .name { width: 8rem; padding-left: 1.1rem; color: #5a6070; }
.pool.quota .usage-bar { display: inline-block; height: 4px; width: 8rem;
                          background: #e3e6ec; border-radius: 2px; position: relative; }
.pool.quota .usage-fill { display: block; height: 100%; border-radius: 2px; }
.pool.quota .status-ok { background: #0aac23; }
.pool.quota .status-warning { background: #fbb315; }
.pool.quota .status-critical { background: #dc3c3d; }
.pool.quota .tick { position: absolute; top: -2px; bottom: -2px; width: 1px;
                    background: #16181d; opacity: 0.4; }
.pool.quota .muted { width: auto; min-width: 11rem; }
@media (prefers-color-scheme: dark) {
  body { background: #14161b; color: #e6e8ec; }
  th, td { border-color: #2a2e37; }
  th, h2 { color: #9aa1ae; }
  a { color: #7ea6ff; }
  .muted { color: #9aa1ae; }
  .pill { opacity: 0.95; }
  .s-busy { background: #6a4400; color: #ffd27a; }
  .s-starting, .p-open { background: #1c3f8f; color: #a8c4ff; }
  .s-idle { background: #2a2e37; color: #b3b9c6; }
  .s-stopped { background: #6e2020; color: #ffb3b3; }
  .o-merged { background: #1d5c33; color: #a5e8bd; }
  .o-closed, .o-abandoned { background: #3a4030; color: #c4d8b0; }
  .p-open { background: #1c3f8f; color: #a8c4ff; }
  .pool .slot { border-color: #7ea6ff; }
  .pool .slot-filled { background: #7ea6ff; }
  .pool .waiting::before { background: #d99a1e; }
  .pool.quota .usage-bar { background: #262a33; }
  .pool.quota .tick { background: #e6e8ec; }
  .pool.quota .status-ok { background: #0aac23; }
  .pool.quota .status-warning { background: #fbb315; }
  .pool.quota .status-critical { background: #dc3c3d; }
  .pool.quota .name { color: #9aa1ae; }
}
"""


# Distinct at 16 px on both tab strips: one strong colour, lane stripes.
FAVICON = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
           "viewBox='0 0 16 16'%3E%3Crect width='16' height='16' rx='3' "
           "fill='%23f59e0b'/%3E%3Cpath d='M3 13.5 13.5 3M3 8 8 3M8 13.5 "
           "13.5 8' stroke='%2314161b' stroke-width='2.2' "
           "stroke-linecap='round'/%3E%3C/svg%3E")


# The page follows the record. An event says it changed, the fetch that
# follows carries the new sections, and swapping them in place keeps the
# scroll position a whole reload loses.
SCRIPT = """
(function () {
  var busy = false, dirty = false;
  function swap() {
    fetch(location.pathname + location.search, {cache: "no-store"})
      .then(function (page) { return page.text(); })
      .then(function (page) {
        var doc = new DOMParser().parseFromString(page, "text/html");
        ["now", "history"].forEach(function (id) {
          var fresh = doc.getElementById(id);
          var here = document.getElementById(id);
          if (fresh && here) { here.replaceWith(fresh); }
        });
        if (doc.title) { document.title = doc.title; }
        finished();
      })
      .catch(finished);
  }
  function finished() {
    busy = false;
    if (dirty) { dirty = false; ping(); }
  }
  // One fetch covers a burst: the reporter posts every lease's state as
  // fast as it can read them, and each event is the same page.
  function ping() {
    if (busy) { dirty = true; return; }
    busy = true;
    swap();
  }
  // An EventSource retries a dropped connection on its own. CLOSED is
  // the keeper refusing one, and only a wait brings it back.
  function listen() {
    var stream = new EventSource("api/events");
    stream.addEventListener("change", ping);
    stream.addEventListener("error", function () {
      if (stream.readyState !== EventSource.CLOSED) { return; }
      stream.close();
      setTimeout(listen, 30000);
    });
  }
  listen();
})();
"""


def dashboard(keeper: Keeper, limit: int, days: int) -> str:
    """The page: what is live now, and what has ended."""
    moment = keeper.now()
    since = moment["now"] - days * DAY_SECONDS
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<noscript><meta http-equiv=\"refresh\" content=\"30\"></noscript>\n"
        f"<title>{len(moment['leases'])} live · lanes</title>\n"
        f"<link rel=\"icon\" href=\"{FAVICON}\">\n"
        f"<style>{STYLE}</style>\n"
        "</head>\n"
        "<body>\n"
        "<header><h1>lane-keeper</h1>"
        "<p class=\"muted\">The current lane record. Display only.</p>"
        "</header>\n"
        f"{now_section(keeper.settings, moment['leases'], moment['pools'], moment['queue'], moment['failed'], moment['quotas'], moment['now'])}\n"
        f"{history_section(keeper.settings, keeper.history(limit, since), days)}\n"
        f"<script>{SCRIPT}</script>\n"
        "</body>\n"
        "</html>\n")


# ----- the handler ---------------------------------------------------------

def _stats_refusal(stats: object) -> str | None:
    """The field that refuses the stats, or None when they hold.

    Every count is a non-negative whole number and the last tool a
    short name; anything else cannot be a stat the reporter read.
    """
    if not isinstance(stats, dict):
        return "stats: it is not an object"
    counts = ("commits", "files", "inserted", "deleted",
              "last_commit_age", "turns", "last_tool_age", "context_fill")
    for key in counts:
        value = stats.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return f"stats.{key}: {value!r} is not a non-negative count"
    tool = stats.get("last_tool")
    if tool is not None and (not isinstance(tool, str) or not tool
                             or len(tool) > 64):
        return f"stats.last_tool: {tool!r} is not a short tool name"
    calls = stats.get("tool_calls")
    if calls is not None:
        if not isinstance(calls, dict):
            return "stats.tool_calls: it is not an object"
        for name, value in calls.items():
            if not isinstance(name, str) or isinstance(value, bool) \
                    or not isinstance(value, int) or value < 0:
                return (f"stats.tool_calls.{name!r}: {value!r} is not a "
                        "non-negative count")
    tokens = stats.get("tokens")
    if tokens is not None:
        if not isinstance(tokens, dict) \
                or set(tokens) - {"input", "output", "cache_read"}:
            return "stats.tokens: it is not the input, output and cache read"
        for key, value in tokens.items():
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                return (f"stats.tokens.{key}: {value!r} is not a "
                        "non-negative count")
    checks = stats.get("checks")
    if checks is not None:
        if not isinstance(checks, dict) \
                or set(checks) - {"pass", "fail", "pending", "skipped"}:
            return "stats.checks: it is not the pass, fail, pending and " \
                   "skipped counts"
        for key, value in checks.items():
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                return (f"stats.checks.{key}: {value!r} is not a "
                        "non-negative count")
    return None


def _quota_time(value: object) -> bool:
    """Whether the value is a time the page can age and render.

    A float has to be finite: `json.loads` reads `Infinity` and `NaN`,
    and `time.localtime` raises on both. Whole numbers compare exactly.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return 0 <= value <= QUOTA_TIME_MAX
    return math.isfinite(value) and 0.0 <= value <= QUOTA_TIME_MAX


def _quota_refusal(snapshot: object) -> str | None:
    """The field that refuses the snapshot, or None when it holds.

    A window row is a percent, a fetch time and a reset time, and the
    reset time may be none; an error row is a key and one time.
    """
    if not isinstance(snapshot, dict):
        return "quota: a snapshot is not an object"
    pool = snapshot.get("pool")
    if not isinstance(pool, str) or not pool or len(pool) > QUOTA_POOL_CHARS:
        return f"quota.pool: {pool!r} is not a pool name"
    if not _quota_time(snapshot.get("fetched_at")):
        return (f"quota.fetched_at: {snapshot.get('fetched_at')!r} is not "
                "a time")
    error = snapshot.get("error")
    if error is not None:
        if not isinstance(error, str) or not QUOTA_ERROR_KEY.fullmatch(error):
            return f"quota.error: {error!r} is not an error key"
        if snapshot.get("window") is not None:
            return f"quota.{pool}: a row that names an error names no window"
        return None
    window = snapshot.get("window")
    if window not in QUOTA_WINDOWS:
        return (f"quota.window: {window!r} is none of "
                f"{', '.join(QUOTA_WINDOWS)}")
    used = snapshot.get("used_percent")
    if isinstance(used, bool) or not isinstance(used, (int, float)) \
            or not 0 <= used <= 100:
        return (f"quota.used_percent: {used!r} is not a percent between "
                "0 and 100")
    if "resets_at" not in snapshot:
        return "quota.resets_at: missing"
    resets = snapshot["resets_at"]
    if resets is not None and not _quota_time(resets):
        return f"quota.resets_at: {resets!r} is not a time"
    return None


class Handler(BaseHTTPRequestHandler):
    """One request from a client.

    A missing or unknown token is 401, a token whose role forbids the
    request is 403, and a record that refuses it is 409 with the key
    and the detail `lane` prints today.
    """

    protocol_version = "HTTP/1.1"
    keeper: Keeper

    # The status of the answer this request sent, None until it sends
    # one. A kept-alive connection answers more than once.
    answered: int | None = None

    def send_response(self, code: int, message: str | None = None) -> None:
        """Answer, and record the status for the change counter."""
        self.answered = code
        super().send_response(code, message)

    def log_message(self, *_a: object, **_k: object) -> None:
        """The access log stays empty.

        The dashboard reads the page every thirty seconds, and a log of
        every read says nothing.
        """

    def log_error(self, fmt: str, *args: object) -> None:
        """What went wrong, on the error stream."""
        print(f"lane-keeper: {fmt % args}", file=sys.stderr)

    def do_GET(self) -> None:  # noqa: N802 -- http.server contract
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802 -- http.server contract
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802 -- http.server contract
        self._handle("PUT")

    def do_DELETE(self) -> None:  # noqa: N802 -- http.server contract
        self._handle("DELETE")

    # -- the request

    def _handle(self, method: str) -> None:
        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query)
        self.answered = None
        try:
            # The body is read before anything else, so a connection kept
            # alive starts the next request at the right byte.
            body = self._body()
            header = self.headers.get("Authorization") or ""
            scheme = header.split(None, 1)[0].lower() if header.split() else ""
            if method != "GET" and scheme == "basic":
                # A browser sends a cached Basic credential on cross-site
                # requests too, so it may read and never write.
                self._json(403, {"key": "token",
                                 "detail": "a Basic credential may only "
                                           "read; a write takes a bearer "
                                           "token"})
                return
            role = role_for(self.keeper.settings, header)
            if role is None:
                self._json(401, {"key": "token",
                                 "detail": "the request names no token, or "
                                           "one this service does not know"})
                return
            if not self._allowed(role, method, path):
                self._json(403, {"key": "role",
                                 "detail": f"the {role} role may not "
                                           f"{method} {path}"})
                return
            if method == "GET":
                self._get(path, query)
            elif method == "POST":
                self._post(path, body)
                # The one place that notices a write landed: 2xx says
                # the record moved, and `send_response` saw the status
                # of every answer, so an endpoint written later is
                # already covered.
                if self.answered is not None and 200 <= self.answered < 300:
                    self.keeper.changed()
            else:
                self._json(405, {"key": "method",
                                 "detail": f"{method} is not something this "
                                           "service does"})
        except BadRequest as exc:
            self._json(400, {"key": "request", "detail": exc.detail})
        except lane.Refusal as exc:
            self._json(409, {"key": exc.key, "detail": exc.detail})
        except Exception as exc:  # noqa: BLE001 -- the service must answer
            self.log_error("%s", exc)
            self._json(500, {"key": "error",
                             "detail": "the service could not answer"})

    def _allowed(self, role: str, method: str, path: str) -> bool:
        """Whether the role may make this request.

        Every role may read. A reporter says what a lane's pane shows,
        what the providers' windows show, and changes nothing else. A
        writer may do anything.
        """
        if method == "GET":
            return True
        if role == WRITER:
            return True
        if role == REPORTER:
            return any(re.fullmatch(rule, path) for rule in REPORTER_POSTS)
        return False

    def _body(self) -> dict:
        """The request's body, as a table."""
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BadRequest(f"the body is not JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise BadRequest("the body is not a table")
        return payload

    # -- the reads

    def _get(self, path: str, query: dict) -> None:
        if path == "/":
            self._html(200, dashboard(self.keeper, self._limit(query),
                                     self._days(query)))
            return
        if path == "/api/events":
            self._events()
            return
        if path == "/api/now":
            self._json(200, self.keeper.now())
            return
        if path == "/api/history":
            # The JSON history reaches every finished lane; the window
            # belongs to the dashboard.
            self._json(200, {"leases": self.keeper.history(self._limit(query),
                                                            ALL_TIME)})
            return
        match = re.fullmatch(r"/api/lease/(\d+)", path)
        if match:
            self._lease_json(int(match.group(1)))
            return
        self._json(404, {"key": "path", "detail": f"{path} is not an endpoint"})

    def _events(self) -> None:
        """The stream of record changes an open page listens on.

        An event carries the version; the page refetches and swaps its
        own sections, so the record keeps one render path. Every role
        may open a stream, as with every read.
        """
        slots = STREAM_SLOTS
        if not slots.acquire(blocking=False):
            self._json(503, {"key": "streams",
                             "detail": f"this service holds {MAX_STREAMS} "
                                       "streams open at once"})
            return
        try:
            self._event_stream()
        except OSError:
            # The page closed. A stream nobody is watching has ended, it
            # has not failed, and the answer it would need is unwritable.
            pass
        finally:
            slots.release()

    def _event_stream(self) -> None:
        """Write change events until the lifetime runs out or the page does."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        seen = self.keeper.version
        opened = time.monotonic()
        spoke = opened
        while time.monotonic() - opened < STREAM_LIFETIME_SECONDS:
            version = self.keeper.wait_change(seen, STREAM_KEEPALIVE_SECONDS)
            if version == seen and (time.monotonic() - spoke
                                    < STREAM_TICK_SECONDS):
                self._say(": keepalive\n\n")
                continue
            seen = version
            spoke = time.monotonic()
            self._say(f"event: change\ndata: {seen}\n\n")

    def _say(self, text: str) -> None:
        """One message down the stream, out now."""
        self.wfile.write(text.encode("utf-8"))
        self.wfile.flush()

    def _lease_json(self, lease_id: int) -> None:
        """One lease, as the record holds it."""
        conn = self.keeper.store.connection()
        row = conn.execute("SELECT * FROM leases WHERE id = ?",
                           (lease_id,)).fetchone()
        if row is None:
            self._json(404, {"key": "lease", "detail": f"no lease {lease_id}"})
            return
        self._json(200, lane.lease_record(row, time.time(), None))

    def _limit(self, query: dict) -> int:
        """How many finished lanes the caller asks for."""
        return self._bounded(query, "limit", DEFAULT_LIMIT, MAX_LIMIT)

    def _days(self, query: dict) -> int:
        """How many days back the history reaches."""
        return self._bounded(query, "days", DEFAULT_DAYS, MAX_DAYS)

    def _bounded(self, query: dict, name: str, default: int,
                 most: int) -> int:
        """A number the caller asked for, bounded between one and `most`."""
        raw = query.get(name, [None])[0]
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise BadRequest(f"{name} {raw!r} is not a number") from None
        return max(1, min(most, value))

    # -- the writes

    def _post(self, path: str, body: dict) -> None:
        if path in ("/", "/api/now", "/api/history"):
            self._json(405, {"key": "method",
                             "detail": f"{path} is read only"})
            return
        if path == "/api/claim":
            self._claim(body)
            return
        if path == "/api/queue":
            self._enqueue(body)
            return
        if path == "/api/promote":
            self._promote()
            return
        if path == "/api/quota":
            self._quota(body)
            return
        match = re.fullmatch(r"/api/lease/(\d+)/([a-z]+)", path)
        if match is not None:
            lease_id = int(match.group(1))
            action = match.group(2)
            if action == "state":
                self._state(lease_id, body)
            elif action == "opened":
                self._opened(lease_id, body)
            elif action == "release":
                self._release(lease_id, body)
            elif action == "resume":
                self._resume(lease_id, body)
            elif action == "finish":
                self._finish(lease_id, body)
            elif action == "undo":
                self._undo(lease_id, body)
            elif action == "start":
                self._start(lease_id)
            elif action == "interrupted":
                self._interrupted(lease_id)
            else:
                self._json(404, {"key": "path",
                                 "detail": f"{action} is not something a lease "
                                           "does"})
            return
        match = re.fullmatch(r"/api/queue/(\d+)/([a-z]+)", path)
        if match is not None:
            request_id = int(match.group(1))
            action = match.group(2)
            if action == "fail":
                self._fail(request_id, body)
            elif action == "dequeue":
                self._dequeue(request_id)
            else:
                self._json(404, {"key": "path",
                                 "detail": f"{action} is not something a "
                                           "request does"})
            return
        self._json(404, {"key": "path",
                         "detail": f"{path} is not an endpoint"})

    def _request_of(self, body: dict) -> lane.Request:
        """The request a claim or an enqueue asks for."""
        settings = self.keeper.settings
        name = _field(body, "profile")
        profile = settings.profiles.get(name)
        if profile is None:
            raise lane.Refusal("profile", f"no profile named {name!r}")
        issue = body.get("issue")
        if isinstance(issue, bool) or not isinstance(issue, int):
            raise lane.Refusal("request", "the claim names no issue")
        return lane.Request(
            repo=_field(body, "repo"),
            issue=issue,
            harness=_field(body, "harness"),
            profile=profile.name,
            model=profile.model,
            pool=profile.pool,
            cost=profile.cost,
            # An empty branch is the record's to name: the default
            # carries the id of the lease, and the claim fills it in.
            branch=_optional(body, "branch"),
            base=_field(body, "base"),
            worktree=_field(body, "worktree"),
            clone=Path(_field(body, "clone")),
            tmux_session=_field(body, "tmux_session"),
            window=_field(body, "window"),
            session=_field(body, "session"),
            harness_session=_optional(body, "harness_session"),
            launch="",
            brief=_optional(body, "brief"),
        )

    def _claim(self, body: dict) -> None:
        """Take a lease, with the claim's own rules."""
        settings = self.keeper.settings
        req = self._request_of(body)
        conn = self.keeper.store.connection()
        lease_id, branch = lane.claim(conn, req, settings.pools[req.pool])
        self._json(200, {"lease": lease_id, "branch": branch})

    def _enqueue(self, body: dict) -> None:
        """Take a lease when the pool has room, or record a request.

        The percentage of the pool the queue holds comes with the
        request: the keeper counts the pool, and the settings say how
        deep its queue is.
        """
        settings = self.keeper.settings
        req = self._request_of(body)
        percent = _integer(body, "queue_percent")
        if percent is None:
            percent = lane.DEFAULT_QUEUE_PERCENT
        if not 0 <= percent <= 100:
            raise lane.Refusal("request",
                               f"queue_percent {percent} is not between 0 "
                               "and 100")
        conn = self.keeper.store.connection()
        answer = lane.enqueue(conn, req, settings.pools[req.pool], percent)
        self._json(200, answer)

    def _promote(self) -> None:
        """Promote the requests whose pool has room.

        The leases that are starting are returned, whether this call
        promoted them or an earlier one did: whoever frees the unit is
        not the one that starts the lane.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            lane.promote(conn, self.keeper.settings.pools, time.time())
            rows = conn.execute("SELECT * FROM leases WHERE state = ? "
                                "ORDER BY id", (lane.STARTING,)).fetchall()
        moment = time.time()
        self._json(200, {"leases": [lane.lease_record(row, moment, None)
                                    for row in rows]})

    def _start(self, lease_id: int) -> None:
        """Take a starting lease: one dispatcher wins it."""
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            changed = conn.execute(
                "UPDATE leases SET state = ?, state_since = ? "
                "WHERE id = ? AND state = ?",
                ("busy", time.time(), lease_id, lane.STARTING)).rowcount
            if not changed:
                raise lane.Refusal("lease",
                                   f"lease {lease_id} is not starting")
            row = conn.execute("SELECT * FROM leases WHERE id = ?",
                               (lease_id,)).fetchone()
        self._json(200, lane.lease_record(row, time.time(), None))

    def _fail(self, request_id: int, body: dict) -> None:
        """Mark a request failed: the lane never came up. The recorded
        lease goes with it, in one transaction; one a resume re-took is
        not taken.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            row = conn.execute("SELECT * FROM queue WHERE id = ?",
                               (request_id,)).fetchone()
            if row is None:
                raise lane.Refusal("request", f"no request {request_id}")
            if row["state"] != lane.FAILED:
                if row["state"] != lane.STARTING:
                    raise lane.Refusal(
                        "request",
                        f"request {request_id} is {row['state']}, and only "
                        "a starting request can fail")
                conn.execute("UPDATE queue SET state = ?, detail = ?, "
                             "lease_id = NULL, updated_at = ? WHERE id = ?",
                             (lane.FAILED, _optional(body, "detail"),
                              time.time(), request_id))
                # a late failure report must not take a lease a resume
                # re-took under the same id: it goes only while it still
                # points back at this request
                if row["lease_id"]:
                    conn.execute(
                        "DELETE FROM leases WHERE id = ? AND state = ? "
                        "AND queue_id = ?",
                        (row["lease_id"], "busy", request_id))
        self._json(200, {"request": request_id, "state": lane.FAILED})

    def _dequeue(self, request_id: int) -> None:
        """Take a request out of the record."""
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            row = conn.execute("SELECT * FROM queue WHERE id = ?",
                               (request_id,)).fetchone()
            if row is None:
                raise lane.Refusal("request", f"no request {request_id}")
            if row["state"] not in (lane.QUEUED, lane.FAILED):
                raise lane.Refusal(
                    "request",
                    f"request {request_id} is {row['state']}; only a waiting "
                    "or a failed request can be removed")
            conn.execute("DELETE FROM queue WHERE id = ?", (request_id,))
        self._json(200, {"request": request_id, "removed": True})

    def _interrupted(self, lease_id: int) -> None:
        """Stop a lease whose start was cut short.

        The lease stops while it is still busy with no window recorded: a
        start that finished in the meantime keeps its lease. Its request
        fails in the same transaction.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            lease = self._lease(conn, lease_id)
            if lease["state"] != "busy" or lease["window_opened_at"]:
                stopped = False
            else:
                lane.set_state(conn, lease_id, lane.STOPPED)
                if lease["queue_id"]:
                    conn.execute(
                        "UPDATE queue SET state = ?, detail = ?, "
                        "lease_id = NULL, updated_at = ? WHERE id = ? "
                        "AND state = ?",
                        (lane.FAILED, "the start did not finish",
                         time.time(), lease["queue_id"], lane.STARTING))
                stopped = True
        self._json(200, {"lease": lease_id, "stopped": stopped})

    def _quota(self, body: dict) -> None:
        """Keep what the providers' windows showed.

        A pool's rows are replaced together, error included: the page
        shows this minute's reading of the plan, or the reason there is
        none to show.
        """
        snapshots = body.get("snapshots")
        if not isinstance(snapshots, list):
            raise BadRequest("snapshots: it is not a list")
        rows: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for snapshot in snapshots:
            bad = _quota_refusal(snapshot)
            if bad:
                raise BadRequest(bad)
            mark = (snapshot["pool"], snapshot.get("window") or "")
            if mark in seen:
                raise BadRequest(f"quota.{mark[0]}: {mark[1] or 'the error'} "
                                 "is named twice")
            seen.add(mark)
            rows.append(snapshot)
        conn = self.keeper.store.connection()
        pools = sorted({row["pool"] for row in rows})
        with lane.transaction(conn):
            for pool in pools:
                conn.execute("DELETE FROM quota WHERE pool = ?", (pool,))
            for row in rows:
                conn.execute(
                    "INSERT INTO quota (pool, window, used_percent, "
                    "resets_at, fetched_at, error) VALUES (?, ?, ?, ?, ?, ?)",
                    (row["pool"], row.get("window") or "",
                     row.get("used_percent"), row.get("resets_at"),
                     row["fetched_at"], row.get("error") or ""))
        self._json(200, {"pools": pools, "rows": len(rows)})

    def _state(self, lease_id: int, body: dict) -> None:
        """Record what a lane's pane says about it.

        The pull request comes with it: the reporter is the only one
        that can see a lane's pull request, and the keeper cannot reach
        the forge.
        """
        conn = self.keeper.store.connection()
        # Read and validated before the write lock: a bad request never
        # holds it.
        state = _field(body, "state")
        opened_at = _number(body, "opened_at")
        pr = _integer(body, "pr")
        pr_state = _optional(body, "pr_state")
        stats = body.get("stats")
        if stats is not None:
            bad = _stats_refusal(stats)
            if bad:
                raise BadRequest(bad)
        with lane.transaction(conn):
            lease = self._lease(conn, lease_id)
            if lease["state"] == lane.RELEASED:
                raise lane.Refusal("lease", f"lease {lease_id} is released")
            lane.set_state(conn, lease_id, state, opened_at=opened_at)
            if pr is not None or pr_state:
                conn.execute(
                    "UPDATE leases SET pr = COALESCE(?, pr), "
                    "pr_state = COALESCE(?, pr_state) WHERE id = ?",
                    (pr, pr_state, lease_id))
            # The progress comes with the state: one JSON object a report
            # cycle replaces, and the ending keeps. A stat the endpoint
            # cannot read is refused, so a page never renders a value
            # another report made up.
            if stats is not None:
                conn.execute("UPDATE leases SET stats = ? WHERE id = ?",
                             (json.dumps(stats), lease_id))
        self._json(200, {"lease": lease_id, "state": state})

    def _opened(self, lease_id: int, body: dict) -> None:
        """Record that a lane's window is open.

        Only a busy lease opens a window. A lease that stopped or ended
        has none to record, and a start that arrives after the recovery
        stopped its lease is refused here.

        The commit the worktree was cut at goes with it: a worktree
        reused later may sit on another commit, and the lease has to say
        which one it was given.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            self._lease(conn, lease_id)
            opened, changed = lane.record_window_opened(
                conn, lease_id, _number(body, "opened_at"), state="busy")
            if not changed:
                raise lane.Refusal("state",
                                   f"lease {lease_id} is not busy; only a "
                                   "busy lease opens a window")
            base_sha = _optional(body, "base_sha")
            if base_sha:
                lane.record_base_sha(conn, lease_id, base_sha)
        self._json(200, {"lease": lease_id, "window_opened_at": opened})

    def _release(self, lease_id: int, body: dict) -> None:
        """End a lease, and write how it ended.

        The unit the lease held is free in the same transaction, so the
        request at the head of the queue takes it before anybody else
        can.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            lease = self._lease(conn, lease_id)
            outcome = self._end(conn, lease, lane.OUTCOME_RELEASED,
                                _integer(body, "pr"), _optional(body, "pr_state"))
            promoted = lane.promote(conn, self.keeper.settings.pools,
                                    time.time())
        self._json(200, {"lease": lease_id, "outcome": outcome,
                         "promoted": promoted})

    def _resume(self, lease_id: int, body: dict) -> None:
        """Take a pool unit back for a stopped lane."""
        conn = self.keeper.store.connection()
        lease = self._lease(conn, lease_id)
        profile = self.keeper.settings.profiles.get(lease["profile"])
        if profile is None:
            raise lane.Refusal("profile",
                               f"lease {lease_id} names profile "
                               f"{lease['profile']!r}, which this service does "
                               "not define")
        lane.claim_resume(conn, lease, profile,
                          self.keeper.settings.pools[profile.pool])
        self._json(200, {"lease": lease_id, "state": "busy"})

    def _finish(self, lease_id: int, body: dict) -> None:
        """Record that a lane has finished, and how it ended.

        The unit the lease held is free in the same transaction, so the
        request at the head of the queue takes it before anybody else
        can.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            lease = self._lease(conn, lease_id)
            outcome = body.get("outcome")
            if outcome not in (lane.OUTCOME_MERGED, lane.OUTCOME_ABANDONED):
                raise lane.Refusal("request",
                                   f"outcome {outcome!r} is neither merged nor "
                                   "abandoned")
            outcome = self._end(conn, lease, outcome,
                                _integer(body, "pr"), _optional(body, "pr_state"))
            promoted = lane.promote(conn, self.keeper.settings.pools,
                                    time.time())
        self._json(200, {"lease": lease_id, "outcome": outcome,
                         "promoted": promoted})

    def _end(self, conn, lease, outcome: str, pr: int | None,
             pr_state: str | None) -> str:
        """Mark a lease ended, and write how it ended -- once.

        A lane that is already over keeps the ending it was given: a
        second report of an ending leaves the first alone.

        The request the lease came from is the lease now, and it goes
        with it: the lane's history is the record of what it was.
        """
        if lease["state"] == lane.RELEASED:
            return lease["outcome"] or outcome
        lane.set_state(conn, lease["id"], lane.RELEASED)
        lane.record_history(conn, lease["id"], outcome, pr, pr_state)
        if lease["queue_id"]:
            conn.execute("DELETE FROM queue WHERE id = ? AND state = ?",
                         (lease["queue_id"], lane.STARTING))
        return outcome

    def _undo(self, lease_id: int, body: dict) -> None:
        """Undo the claim: the lease row goes.

        Only a busy lease is undone: an undo takes back a claim, and a
        lease that stopped or ended stays as it is.
        """
        conn = self.keeper.store.connection()
        with lane.transaction(conn):
            self._lease(conn, lease_id)
            if not lane.undo_claim(conn, lease_id, state="busy"):
                raise lane.Refusal("state",
                                   f"lease {lease_id} is not busy; only a "
                                   "busy lease is undone")
        self._json(200, {"lease": lease_id, "undone": True})

    def _lease(self, conn, lease_id: int):
        """The lease a request names, or a refusal naming it."""
        lease = conn.execute("SELECT * FROM leases WHERE id = ?",
                             (lease_id,)).fetchone()
        if lease is None:
            raise lane.Refusal("lease", f"no lease {lease_id}")
        return lease

    # -- the answers

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        if status == 401:
            # A browser asks for the token only when the answer says how.
            self.send_header("WWW-Authenticate",
                             'Basic realm="lane-keeper", charset="UTF-8"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, status: int, page: str) -> None:
        body = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _field(body: dict, name: str) -> str:
    """A field of the body that the request cannot go without."""
    value = body.get(name)
    if not isinstance(value, str) or not value:
        raise lane.Refusal("request", f"the request names no {name}")
    return value


def _optional(body: dict, name: str) -> str:
    """A field of the body that may be absent."""
    value = body.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise lane.Refusal("request", f"{name} is not a string")
    return value


def _number(body: dict, name: str) -> float | None:
    """A field of the body that is a number, or nothing."""
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise lane.Refusal("request", f"{name} is not a number")
    return float(value)


def _integer(body: dict, name: str) -> int | None:
    """A field of the body that is a whole number, or nothing."""
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise lane.Refusal("request", f"{name} is not a whole number")
    return value


# ----- the service ---------------------------------------------------------

def make_server(settings: Settings,
               keeper: Keeper | None = None) -> ThreadingHTTPServer:
    """The server, listening.

    With a certificate and a key the server speaks HTTPS: the socket is
    wrapped before anything is answered on it.
    """
    keeper = keeper if keeper is not None else Keeper(settings)
    # The record is created and brought up to date before the server
    # answers, so two requests cannot both add a column.
    keeper.store.connection()
    handler = type("BoundHandler", (Handler,), {"keeper": keeper})
    server = ThreadingHTTPServer((settings.host, settings.port), handler)
    server.daemon_threads = True
    if settings.cert and settings.key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(settings.cert), str(settings.key))
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def serve(settings: Settings) -> int:
    """Run the service."""
    server = make_server(settings)
    scheme = "https" if settings.cert and settings.key else "http"
    print(f"==> lane-keeper on {scheme}://{settings.host}:"
          f"{server.server_address[1]}, record {settings.database}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lane-keeper",
        description="Own the lane record, and show it.",
    )
    parser.add_argument("--config", default=None,
                        help="the settings file (default $LANE_KEEPER_CONFIG)")
    parser.add_argument("--import", dest="import_db", default=None,
                        metavar="PATH",
                        help="copy the leases of an old database into the "
                             "record, once")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(Path(args.config) if args.config else None)
    except lane.Refusal as exc:
        print(f"ERR {exc.key}: {exc.detail}", file=sys.stderr)
        return 2
    if args.import_db:
        try:
            return import_leases(settings,
                                 Path(args.import_db).expanduser())
        except lane.Refusal as exc:
            print(f"ERR {exc.key}: {exc.detail}", file=sys.stderr)
            return 1
    return serve(settings)


if __name__ == "__main__":
    sys.exit(main())

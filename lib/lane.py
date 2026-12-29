#!/usr/bin/env python3
"""Ask the lane keeper for the lane state, so two sessions cannot both take a lane.

The keeper owns the record; this tool asks it over its API, and does the
side effects on the agent host: over ssh, or here when none is named.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

# The label that says a lane is live on an issue.
LABEL = "lane:active"

# A released lease holds no pool unit and blocks no issue. A stopped
# one holds no pool unit either -- its window is gone -- but it still
# holds its issue, so a second lane cannot start there.
RELEASED = "released"
STOPPED = "stopped"

# The state a promoted request's lease is in: it holds its pool unit,
# and a dispatcher starts it.
STARTING = "starting"

# The states a queued request is in. A request waits for a unit, and a
# request whose start failed says so until it is dismissed.
QUEUED = "queued"
FAILED = "failed"

# How long a stopped lease keeps its unit while a queue waits for one.
# The lane is restarted in place, and its unit must not go to the queue
# while that happens.
STOPPED_GRACE = 900.0

# The percentage of a pool that its queue holds, when the settings name
# none. The queue is then as deep as the pool.
DEFAULT_QUEUE_PERCENT = 100

# How long a start may take before another dispatcher treats it as
# interrupted. A spawn cuts a worktree, opens a window and starts a
# harness, and the dispatcher that began it may never come back.
START_TIMEOUT = 900.0

# What a window lookup answers: the window is there, the window is
# gone, or the answer is unsure.
PRESENT = "present"
ABSENT = "absent"
UNKNOWN = "unknown"

# The state a lease shows while its start is unresolved.
INCOMPLETE = "incomplete"

# What the lane is told to read. A brief is a path on the agent host,
# and the lane reads it where it runs.
BRIEF_TEXT = "Read {path} and carry it out."

# The character a runaway harness repeats when it floods the pane.
FLOOD_CHAR = "⇒"

# The line hermes prints when it stops at its iteration budget.
BUDGET_LINE = "Iteration budget reached"

# The approval choice hermes offers.
APPROVAL_LINE = "Allow once"

# The spinner pi prints while it works.
WORKING_LINE = "Working"

# The dialog claude prints while it waits for an answer.
CLAUDE_DIALOG_LINE = "enter to confirm · esc to"

# The marker claude prints while it works.
CLAUDE_WORKING_LINE = "esc to interrupt"

# A rule is the horizontal that closes a pane's input box.
RULE_LINE = re.compile(r"─+")

# How many lines at the bottom of a pane carry the harness's status line,
# and so the model the lane runs on. The prompt and its rules sit below
# it, so the window is wider than the prompt's own.
FOOTER_LINES = 6

# How many lines at the bottom of a pane carry hermes's prompt.
PROMPT_LINES = 4

# How many lines at the bottom of a pane carry pi's spinner.
WORKING_LINES = 6

# How long a spawn waits after starting a harness before it reports the
# window: the settle before the coordinator types into the lane.
DEFAULT_READY_SECONDS = 8

# How long `lane list` waits between the two captures it reads a pi lane
# with: one capture cannot tell a spinner between frames from an idle lane.
DEFAULT_PI_SETTLE = 5.0


class Refusal(Exception):
    """A condition the tool cannot honor.

    `key` names what refused -- `pool`, `lease`, `profile`, `config` --
    so the message says which thing to change.
    """

    def __init__(self, key: str, detail: str):
        super().__init__(detail)
        self.key = key
        self.detail = detail


class StepFailure(Exception):
    """A side effect of a spawn that failed.

    `step` names the step, so the message says which one broke.
    """

    def __init__(self, step: str, detail: str):
        super().__init__(detail)
        self.step = step
        self.detail = detail


class CommandError(Exception):
    """A command that exited non-zero."""

    def __init__(self, cmd: list[str], returncode: int, stderr: str):
        super().__init__(stderr)
        self.cmd = cmd
        self.returncode = returncode
        self.stderr = stderr

    def detail(self) -> str:
        """Why the command failed, in one line."""
        lines = [line for line in (self.stderr or "").splitlines() if line.strip()]
        if lines:
            return lines[0]
        return f"{' '.join(self.cmd)} exited {self.returncode}"


class _Forwarded(Exception):
    """A signal the tool received and passed to its child."""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


@contextmanager
def _forwarded_signals(child: subprocess.Popen):
    """Pass a signal to `child` while it runs.

    A wrapper that dies without its child leaves it running: a `git
    worktree add` that outlives the tool holds the clone's lock.
    """
    def handler(signum, _frame):
        if child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass
        raise _Forwarded(signum)

    previous = {}
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        previous[sig] = signal.signal(sig, handler)
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


def run(cmd: list[str], env: dict | None = None,
        cwd: Path | None = None) -> tuple[int, str, str]:
    """Run one command and return its exit status, stdout and stderr.

    The child is waited for, and a signal to this process reaches it
    first. `cwd` is the directory the child starts in.
    """
    try:
        child = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env=env,
                                 cwd=str(cwd) if cwd is not None else None)
    except OSError as exc:
        raise CommandError(cmd, 127, str(exc)) from exc
    try:
        with _forwarded_signals(child):
            out, err = child.communicate()
    except _Forwarded as forwarded:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
        raise SystemExit(128 + forwarded.signum) from None
    return child.returncode, out, err


# ----- the keeper's client -------------------------------------------------

# How long a call to the keeper waits before it gives up.
KEEPER_TIMEOUT = 30.0

# How many ended lanes a read asks for. The keeper's own cap.
HISTORY_LIMIT = 500


class KeeperClient:
    """The record's service, called with the caller's own token.

    Every read and every change goes through it. A refusal comes back
    as the same `Refusal` the tool raises itself, so its output does
    not change.
    """

    def __init__(self, url: str, token: str,
                 timeout: float = KEEPER_TIMEOUT):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    # -- the wire

    def _request(self, method: str, path: str,
                 body: dict | None = None) -> tuple[int, dict]:
        """One call, and what the keeper answered."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(f"{self.url}{path}", data=data,
                                         method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request,
                                        timeout=self.timeout) as answer:
                raw = answer.read().decode("utf-8", "replace")
                status = answer.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8", "replace")
        except urllib.error.URLError as exc:
            raise Refusal("keeper",
                          f"the keeper at {self.url} did not answer: "
                          f"{exc.reason}") from None
        except OSError as exc:
            raise Refusal("keeper",
                          f"the keeper at {self.url} did not answer: "
                          f"{exc}") from None
        try:
            payload = json.loads(raw or "{}")
        except json.JSONDecodeError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return status, payload

    def _call(self, method: str, path: str,
              body: dict | None = None) -> dict:
        """One call that has to succeed."""
        status, payload = self._request(method, path, body)
        if status >= 400:
            raise Refusal(str(payload.get("key") or "keeper"),
                          str(payload.get("detail")
                              or f"the keeper answered {status}"))
        return payload

    # -- the reads

    def now(self) -> dict:
        """The lanes that are live, and what each pool has taken."""
        return self._call("GET", "/api/now")

    def history(self, limit: int = HISTORY_LIMIT) -> list[dict]:
        """The lanes that have ended."""
        payload = self._call("GET", f"/api/history?limit={limit}")
        return list(payload.get("leases") or [])

    def lease(self, lease_id: int) -> dict | None:
        """One lease, or None when the record holds no such lease."""
        status, payload = self._request("GET", f"/api/lease/{lease_id}")
        if status == 404:
            return None
        if status >= 400:
            raise Refusal(str(payload.get("key") or "keeper"),
                          str(payload.get("detail")
                              or f"the keeper answered {status}"))
        return payload

    # -- the writes

    def claim(self, body: dict) -> dict:
        """Take a lease, and say which branch it works on."""
        return self._call("POST", "/api/claim", body)

    def state(self, lease_id: int, state: str,
              opened_at: float | None = None, pr: int | None = None,
              pr_state: str | None = None,
              stats: dict | None = None) -> dict:
        """Record what a lane's pane says about it."""
        body: dict = {"state": state}
        if opened_at is not None:
            body["opened_at"] = opened_at
        if pr is not None:
            body["pr"] = pr
        if pr_state is not None:
            body["pr_state"] = pr_state
        if stats is not None:
            body["stats"] = stats
        return self._call("POST", f"/api/lease/{lease_id}/state", body)

    def opened(self, lease_id: int, opened_at: float | None = None,
               base_sha: str | None = None) -> dict:
        """Record that a lane's window is open."""
        body: dict = {}
        if opened_at is not None:
            body["opened_at"] = opened_at
        if base_sha:
            body["base_sha"] = base_sha
        return self._call("POST", f"/api/lease/{lease_id}/opened", body)

    def end(self, lease_id: int, outcome: str, pr: int | None = None,
            pr_state: str | None = None) -> dict:
        """End a lease, and write how it ended."""
        body: dict = {"outcome": outcome}
        if pr is not None:
            body["pr"] = pr
        if pr_state is not None:
            body["pr_state"] = pr_state
        path = (f"/api/lease/{lease_id}/release" if outcome == OUTCOME_RELEASED
                else f"/api/lease/{lease_id}/finish")
        return self._call("POST", path, body)

    def resume(self, lease_id: int) -> dict:
        """Take a pool unit back for a stopped lane."""
        return self._call("POST", f"/api/lease/{lease_id}/resume", {})

    def undo(self, lease_id: int) -> dict:
        """Take a claim back: the lease goes, as it never was."""
        return self._call("POST", f"/api/lease/{lease_id}/undo", {})

    def enqueue(self, body: dict) -> dict:
        """Take a lease, or record a request that waits for one."""
        return self._call("POST", "/api/queue", body)

    def promote(self) -> list[dict]:
        """The leases the queue promoted, and the ones it promoted before.

        A promotion is made by whoever freed the unit, so the dispatcher
        that starts it is often not the one that made it.
        """
        payload = self._call("POST", "/api/promote", {})
        return list(payload.get("leases") or [])

    def take_start(self, lease_id: int) -> dict | None:
        """Take a starting lease. None when another dispatcher won it."""
        status, payload = self._request("POST", f"/api/lease/{lease_id}/start",
                                        {})
        if status == 409:
            return None
        if status >= 400:
            raise Refusal(str(payload.get("key") or "keeper"),
                          str(payload.get("detail")
                              or f"the keeper answered {status}"))
        return payload

    def fail_start(self, request_id: int | None, detail: str,
                   lease_id: int | None = None) -> None:
        """Mark a request failed: the start did not work.

        The lease goes with the request when the caller names it, so
        the two are cleaned up together.
        """
        if request_id is None:
            return
        body = {"detail": detail}
        if lease_id is not None:
            body["lease"] = lease_id
        self._call("POST", f"/api/queue/{request_id}/fail", body)

    def interrupt(self, lease_id: int) -> dict:
        """Stop a lease whose start was cut short.

        The keeper stops it only while it is still busy with no window
        recorded, and says whether it did.
        """
        return self._call("POST", f"/api/lease/{lease_id}/interrupted", {})

    def dequeue(self, request_id: int) -> dict:
        """Take a request out of the queue."""
        return self._call("POST", f"/api/queue/{request_id}/dequeue", {})

    def quota(self, snapshots: list[dict]) -> dict:
        """Say what the providers' quota windows show.

        The snapshot is the normalized number and nothing else: the
        keeper holds no plan key and is never given one to hold.
        """
        return self._call("POST", "/api/quota", {"snapshots": snapshots})


# ----- the side effects ----------------------------------------------------

# The PATH a command on the agent host gets. A non-interactive ssh
# reads no profile, so the tools' own directories are named here. The
# dollars stay literal and expand on the far side.
REMOTE_PATH = ("$HOME/.local/share/mise/shims:$HOME/.local/bin:"
               "$HOME/bin:$PATH")

# The socket directory a command on the agent host gets. A tmux that
# finds no socket starts a second server, and a second server sees no
# windows. The dollars stay literal, as PATH's do.
REMOTE_TMUX_TMPDIR = '"${TMUX_TMPDIR:-$HOME/.tmux-sockets}"'

# The characters a tools checkout may hold. The name reaches the far
# side's command and PATH unquoted, so anything a shell would read as
# its own is refused at load instead.
TOOLS_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._/~-")


def remote_tools(tools: str) -> str:
    """The checkout the far side runs from.

    A leading `~` becomes a literal `$HOME` the far shell expands,
    unquoted: quoted, it is a directory name; a checkout under the
    far home must not need quoting.
    """
    if tools == "~":
        return "$HOME"
    if tools.startswith("~/"):
        return "$HOME/" + tools[2:]
    return tools


def agent_tool() -> Path:
    """The agent's helper, beside this tool.

    The sibling, not one on PATH: the PATH copy may be another
    checkout's, and the windows it reads belong to that checkout's
    lanes.
    """
    return Path(__file__).resolve().parent.parent / "bin" / "lane-agent"


class Agent:
    """The agent host, where the windows and the worktrees live.

    Every side effect goes through here: tmux, git, the pane read and
    the process stop. With no host, the agent host is this one.
    """

    def __init__(self, host: str | None, tools: str | None = None):
        self.host = host
        self.tools = tools

    def run(self, argv: list[str]) -> tuple[int, str, str]:
        """Run a command on the agent host."""
        if self.host is None:
            return Local().run(argv)
        return run(["ssh", self.host, "--", self._command(argv)])

    def _command(self, argv: list[str]) -> str:
        """The command, as the far side reads it.

        The argv is joined into one string, so a path with a space
        reaches the far side as one argument. The environment the far
        side needs travels with the command: a non-interactive ssh
        reads no profile, so a variable left out is missing there.
        """
        path = REMOTE_PATH
        helper = ""
        if self.tools:
            # The helper comes from the checkout the settings name, so
            # it is the deployed one and not whatever PATH holds; the
            # same directory goes in front, for what it starts.
            tools = remote_tools(self.tools)
            path = f"{tools}/bin:{REMOTE_PATH}"
            if argv and argv[0] == "lane-agent":
                helper = f"{tools}/bin/lane-agent"
                argv = argv[1:]
        command = shlex.join(argv)
        if helper:
            # Unquoted when it holds a `$HOME`, so that expands on the
            # far side; any other path is quoted like any other word.
            if "$HOME" not in helper:
                helper = shlex.quote(helper)
            command = f"{helper} {command}"
        return (f"PATH={path} TMUX_TMPDIR={REMOTE_TMUX_TMPDIR} "
                f"{command}")


class Local:
    """The host this process runs on.

    The reporter reads the panes where the lanes are: it runs on the
    agent host, so its side effects are local.
    """

    def run(self, argv: list[str]) -> tuple[int, str, str]:
        """Run a command here.

        The helper is the sibling, so the lane's panes are read by the
        checkout that was asked about them.
        """
        if argv and argv[0] == "lane-agent":
            argv = [str(agent_tool()), *argv[1:]]
        return run(argv)


# ----- the env file --------------------------------------------------------

def read_env(path: Path) -> dict:
    """Parse an env file: last assignment wins, comments are absent. A
    missing file reads as an empty one.

    The keeper ships two library files, so the shared reader lives in
    this one; `bin/bakeoff-proxy` imports it.
    """
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(errors="replace").split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$",
                         line)
        if match:
            values[match.group(1)] = match.group(2).strip().strip("'\"")
    return values


# ----- settings ------------------------------------------------------------

@dataclass(frozen=True)
class Profile:
    """A profile: which pool it draws from, what it costs, what it runs on."""

    name: str
    pool: str
    cost: int
    model: str
    # The model's context window, in tokens; zero omits the fill.
    context_window: int = 0
    # The model the harness is started on, which a launch fills as
    # {model}; `model` is the footer the pane is checked against.
    harness_model: str = ""


@dataclass(frozen=True)
class Harness:
    """A harness: the command that starts it in a window."""

    name: str
    launch: str


@dataclass(frozen=True)
class Repo:
    """A repository and the checkout its worktrees are cut from.

    A gh config directory named here is set in the lane's window, and
    every gh call in it acts as the login that directory holds.
    """

    name: str
    clone: Path
    gh_config_dir: Path | None = None


@dataclass(frozen=True)
class Quota:
    """Where one pool's provider quota is read from, and how.

    A provider's key comes from an env file; Claude's comes from the
    credentials file Claude Code keeps its login in.
    """

    pool: str
    provider: str
    env_file: Path | None
    key_var: str | None
    credentials_file: Path | None = None


@dataclass(frozen=True)
class Config:
    """The operator's settings, read once and refused on anything missing."""

    path: Path
    tmux_session: str
    worktree_root: Path | None
    ready_seconds: float
    queue_percent: int
    pools: dict[str, int]
    profiles: dict[str, Profile]
    harnesses: dict[str, Harness]
    repos: dict[str, Repo]
    quotas: dict[str, Quota]
    keeper_url: str
    keeper_token: str
    agent_host: str | None
    agent_tools: str | None
    # Where each harness files its session logs; None reads the default.
    pi_sessions: str | None = None
    claude_sessions: str | None = None

    def agent(self) -> "Agent":
        """The agent host: this one when the settings name no other."""
        return Agent(self.agent_host, self.agent_tools)

    def client(self) -> KeeperClient:
        """The keeper's client, with the token the settings name."""
        return KeeperClient(self.keeper_url, self.keeper_token)

    def profile(self, name: str) -> Profile:
        """The named profile, or a refusal naming it."""
        found = self.profiles.get(name)
        if found is None:
            raise Refusal("profile",
                          f"{self.path} defines no profile named {name!r}")
        return found

    def harness(self, name: str) -> Harness:
        """The named harness, or a refusal naming it."""
        found = self.harnesses.get(name)
        if found is None:
            raise Refusal("harness",
                          f"{self.path} defines no harness named {name!r}")
        return found

    def repo(self, name: str) -> Repo:
        """The named repository, or a refusal naming it."""
        found = self.repos.get(name)
        if found is None:
            raise Refusal("repo",
                          f"{self.path} defines no repository named {name!r}")
        return found


def config_path() -> Path:
    """Where the settings live."""
    override = os.environ.get("LANE_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("AGENT_TOOLS_CONFIG")
    if base:
        return Path(base).expanduser() / "lanes.toml"
    return Path.home() / ".config" / "agent-tools" / "lanes.toml"


def db_path() -> Path:
    """Where the lane database lives.

    The keeper owns it now; this is where the keeper's settings point.
    """
    override = os.environ.get("LANE_DB")
    if override:
        return Path(override).expanduser()
    state = os.environ.get("XDG_STATE_HOME")
    base = Path(state).expanduser() if state else Path.home() / ".local" / "state"
    return base / "agent-tools" / "lanes.db"


def read_token(path: Path) -> str:
    """The token, from the file that holds it.

    The file is the operator's, and its mode is checked: a token every
    user on the host can read is a token every lane on the host can
    use.
    """
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as exc:
        raise Refusal("config", f"the token file {path}: {exc}") from exc
    if mode & 0o077:
        raise Refusal("config",
                      f"the token file {path} is mode {mode:03o}; a token "
                      "file is readable by its owner alone")
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise Refusal("config", f"the token file {path}: {exc}") from exc
    if not token:
        raise Refusal("config", f"the token file {path} holds no token")
    return token


def section(raw: dict, name: str, path: Path) -> dict:
    """One table of the settings.

    The service's own settings file carries tables of the same names,
    so the one reader reads both.
    """
    body = raw.get(name, {})
    if not isinstance(body, dict):
        raise Refusal("config", f"{path}: [{name}] is not a table")
    return body


def load_config(path: Path | None = None) -> Config:
    """The operator's settings.

    Anything the tool cannot act on is a refusal naming the key. A
    default would be a guess about which machine is running, and a guess
    about a pool is a guess about a cap.
    """
    path = Path(path) if path is not None else config_path()
    if not path.is_file():
        raise Refusal("config", f"{path} does not exist")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise Refusal("config", f"{path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise Refusal("config", f"{path}: {exc}") from exc

    tmux_session = raw.get("tmux_session")
    if not isinstance(tmux_session, str) or not tmux_session:
        raise Refusal("config", f"{path} does not set tmux_session")
    root = raw.get("worktree_root")
    if root is not None and not isinstance(root, str):
        raise Refusal("config", f"{path}: worktree_root is not a path")
    ready = raw.get("ready_seconds", DEFAULT_READY_SECONDS)
    if isinstance(ready, bool) or not isinstance(ready, (int, float)):
        raise Refusal("config", f"{path}: ready_seconds is not a number")
    percent = raw.get("queue_percent", DEFAULT_QUEUE_PERCENT)
    if isinstance(percent, bool) or not isinstance(percent, int) \
            or not 0 <= percent <= 100:
        raise Refusal("config",
                      f"{path}: queue_percent {percent!r} is not a whole "
                      "number between 0 and 100")

    pools = parse_pools(raw, path)
    profiles = parse_profiles(raw, path, pools)
    quotas = parse_quotas(raw, path, pools)

    harnesses = {}
    for name, body in section(raw, "harnesses", path).items():
        if not isinstance(body, dict):
            raise Refusal("harness", f"harness {name} is not a table")
        launch = body.get("launch")
        if not isinstance(launch, str) or not launch:
            raise Refusal("harness", f"harness {name} does not name a launch command")
        if "{session}" not in launch:
            raise Refusal("harness",
                          f"harness {name} does not fill {{session}}, so a "
                          f"lane started with it can never be resumed")
        harnesses[name] = Harness(name, launch)

    repos = {}
    for name, body in section(raw, "repos", path).items():
        if not isinstance(body, dict):
            raise Refusal("repo", f"repository {name} is not a table")
        clone = body.get("clone")
        if not isinstance(clone, str) or not clone:
            raise Refusal("repo", f"repository {name} does not name a clone")
        gh_config_dir = None
        if "gh_config_dir" in body:
            directory = body["gh_config_dir"]
            if not isinstance(directory, str) or not directory:
                raise Refusal("repo",
                              f"repository {name} does not name a gh config "
                              "directory in gh_config_dir")
            gh_config_dir = Path(directory).expanduser()
        repos[name] = Repo(name, Path(clone).expanduser(), gh_config_dir)

    keeper = section(raw, "keeper", path)
    url = keeper.get("url")
    if not isinstance(url, str) or not url:
        raise Refusal("config", f"{path} does not set [keeper] url")
    token_file = keeper.get("token_file")
    if not isinstance(token_file, str) or not token_file:
        raise Refusal("config", f"{path} does not set [keeper] token_file")
    token = read_token(Path(token_file).expanduser())

    agent = section(raw, "agent", path)
    host = agent.get("ssh")
    if host is not None and (not isinstance(host, str) or not host):
        raise Refusal("config", f"{path}: [agent] ssh is not a host")
    tools = agent.get("tools")
    if tools is not None and (not isinstance(tools, str) or not tools):
        raise Refusal("config", f"{path}: [agent] tools is not a path")
    if tools is not None and not set(tools) <= TOOLS_CHARS:
        raise Refusal("config", f"{path}: [agent] tools {tools!r} holds a "
                                 "character the remote command cannot carry")

    metrics = section(raw, "metrics", path)
    roots = {}
    for key in ("pi_sessions", "claude_sessions"):
        logs = metrics.get(key)
        if logs is not None and (not isinstance(logs, str) or not logs):
            raise Refusal("config", f"{path}: [metrics] {key} is not a path")
        roots[key] = logs

    return Config(
        path=path,
        tmux_session=tmux_session,
        worktree_root=Path(root).expanduser() if root else None,
        ready_seconds=float(ready),
        queue_percent=percent,
        pools=pools,
        profiles=profiles,
        harnesses=harnesses,
        repos=repos,
        quotas=quotas,
        keeper_url=url,
        keeper_token=token,
        agent_host=host,
        agent_tools=tools,
        **roots,
    )


def parse_pools(raw: dict, path: Path) -> dict[str, int]:
    """The pools: how many units each one has.

    Only a positive whole number is a size; anything else is refused,
    because a default would be a guess about a cap.
    """
    pools = {}
    for name, size in section(raw, "pools", path).items():
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise Refusal("pool",
                          f"pool {name} has size {size!r}, which is not a "
                          "positive whole number")
        pools[name] = size
    return pools


def parse_profiles(raw: dict, path: Path,
                   pools: dict[str, int]) -> dict[str, Profile]:
    """The profiles: which pool each draws from, what it costs, what it runs.

    A profile may name only a pool the file defines: what a profile costs
    is known against the pool it draws from.
    """
    profiles = {}
    for name, body in section(raw, "profiles", path).items():
        if not isinstance(body, dict):
            raise Refusal("profile", f"profile {name} is not a table")
        pool = body.get("pool")
        cost = body.get("cost")
        model = body.get("model")
        if not isinstance(pool, str) or not pool:
            raise Refusal("profile", f"profile {name} does not name a pool")
        if pool not in pools:
            raise Refusal("pool",
                          f"profile {name} names pool {pool!r}, which {path} "
                          "does not define")
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 1:
            raise Refusal("profile",
                          f"profile {name} has cost {cost!r}, which is not a "
                          "positive whole number")
        if not isinstance(model, str) or not model:
            raise Refusal("profile", f"profile {name} does not name a model")
        try:
            re.compile(model)
        except re.error as exc:
            raise Refusal("profile",
                          f"profile {name} has model {model!r}, which is not "
                          f"a regular expression: {exc}") from exc
        window = body.get("context_window", 0)
        if window is True or window is False \
                or not isinstance(window, int) or window < 0:
            raise Refusal("profile",
                          f"profile {name} has context_window {window!r}, "
                          "which is not a whole number of tokens")
        harness_model = body.get("harness_model", "")
        if not isinstance(harness_model, str):
            raise Refusal("profile",
                          f"profile {name} has harness_model "
                          f"{harness_model!r}, which is not a model name")
        profiles[name] = Profile(name, pool, cost, model, window,
                                 harness_model)
    return profiles


# The providers whose quota the reporter knows how to read. Each one
# names a shape to normalize, so the settings are read against a table.
QUOTA_PROVIDERS = ("zai", "minimax", "claude")

# A pool name has to be non-empty and at most this long. The keeper holds
# the same bound in `lib/lane_keeper.py`: it refuses a post naming a pool
# outside it, and that costs every other pool.
QUOTA_POOL_CHARS = 64

# What an environment variable may be called: the name goes to the env
# file's reader, so anything else is a name nothing would have written.
QUOTA_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def parse_quotas(raw: dict, path: Path,
                 pools: dict[str, int]) -> dict[str, Quota]:
    """The `[quota.<pool>]` tables: what caps each pool's provider.

    Only a pool with a table is metered. The key is read from the env file
    named here, on this host: the keeper is given the numbers.

    Claude's quota reads no key of its own: its plan caps the claude
    pool, and its token is the login Claude Code keeps.
    """
    quotas = {}
    for name, body in section(raw, "quota", path).items():
        if not isinstance(body, dict):
            raise Refusal("quota", f"quota for pool {name} is not a table")
        provider = body.get("provider")
        if provider not in QUOTA_PROVIDERS:
            raise Refusal("quota",
                          f"[quota.{name}] provider {provider!r} is none of "
                          f"{', '.join(QUOTA_PROVIDERS)}")
        if not name or len(name) > QUOTA_POOL_CHARS:
            raise Refusal("quota",
                          f"[quota.{name}] names a pool of {len(name)} "
                          f"characters, and the keeper takes 1 to "
                          f"{QUOTA_POOL_CHARS}")
        if provider == "claude":
            quotas[name] = _claude_quota(name, body)
            continue
        if name not in pools:
            raise Refusal("quota",
                          f"[quota.{name}] names no pool {path} defines")
        env_file = body.get("env_file")
        if not isinstance(env_file, str) or not env_file:
            raise Refusal("quota", f"[quota.{name}] names no env_file")
        key_var = body.get("key_var")
        if not isinstance(key_var, str) \
                or not QUOTA_KEY_NAME.fullmatch(key_var):
            raise Refusal("quota",
                          f"[quota.{name}] key_var {key_var!r} is not an "
                          "environment variable name")
        quotas[name] = Quota(name, provider, Path(env_file).expanduser(),
                             key_var)
    return quotas


def _claude_quota(name: str, body: dict) -> Quota:
    """The claude quota: a credentials file, and no key of its own.

    The path is all that is kept: the token is read at fetch time and
    never written down.
    """
    for refused in ("env_file", "key_var"):
        if refused in body:
            raise Refusal("quota",
                          f"[quota.{name}] names {refused}, and the claude "
                          "quota reads its token from the credentials file")
    credentials = body.get("credentials_file")
    if not isinstance(credentials, str) or not credentials:
        raise Refusal("quota", f"[quota.{name}] names no credentials_file")
    return Quota(name, "claude", None, None, Path(credentials).expanduser())

# ----- the database --------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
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
    stats TEXT
);
CREATE INDEX IF NOT EXISTS leases_by_state ON leases(state);
CREATE INDEX IF NOT EXISTS leases_by_pool ON leases(pool);

CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    issue INTEGER NOT NULL,
    harness TEXT NOT NULL,
    profile TEXT NOT NULL,
    model TEXT NOT NULL,
    pool TEXT NOT NULL,
    cost INTEGER NOT NULL,
    branch TEXT NOT NULL DEFAULT '',
    base TEXT NOT NULL,
    brief TEXT NOT NULL DEFAULT '',
    worktree TEXT NOT NULL,
    clone TEXT NOT NULL,
    tmux_session TEXT NOT NULL,
    window TEXT NOT NULL,
    session TEXT NOT NULL,
    harness_session TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    lease_id INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS queue_by_pool ON queue(pool, state, id);

-- What the reporter read from each provider's quota windows, the latest
-- snapshot per pool and window. An error row carries no window: the
-- fetch that failed knows the pool and why, which is all the page has.
CREATE TABLE IF NOT EXISTS quota (
    pool TEXT NOT NULL,
    window TEXT NOT NULL,
    used_percent REAL,
    resets_at REAL,
    fetched_at REAL NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (pool, window)
);
"""


def _add_column(conn: sqlite3.Connection, table: str, column: str,
                spec: str) -> None:
    """Add a column that a database from an earlier version lacks.

    The schema is created with CREATE TABLE IF NOT EXISTS, so a database
    that already carries the table keeps the shape it was made with. Two
    openers can want the same column at once, and the second one's
    refusal by SQLite is harmless: the column it wanted is there.
    """
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in columns:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc).lower():
            raise


# The columns the record grew after it was first written down, and what
# each one holds when a database from before it is brought up to date.
ADDED_COLUMNS = (
    ("window_opened_at", "REAL NOT NULL DEFAULT 0"),
    ("harness_session", "TEXT NOT NULL DEFAULT ''"),
    ("finished_at", "REAL"),
    ("outcome", "TEXT"),
    ("pr", "INTEGER"),
    ("pr_state", "TEXT"),
    ("brief", "TEXT NOT NULL DEFAULT ''"),
    ("queue_id", "INTEGER"),
    ("stats", "TEXT"),
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Bring the record's shape up to date.

    The columns added since the first version are added on the way in,
    so a database from an earlier version keeps working.
    """
    columns = {row["name"] for row in
               conn.execute("PRAGMA table_info(leases)")}
    for column, spec in ADDED_COLUMNS:
        if column not in columns:
            _add_column(conn, "leases", column, spec)


def open_db(path: Path | None = None) -> sqlite3.Connection:
    """The lane database, created on first use.

    The journal mode stays as SQLite made it. Changing it needs a lock
    that a second process opening the database at the same moment does
    not hold.
    """
    path = Path(path) if path is not None else db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(SCHEMA)
    ensure_schema(conn)
    return conn


def live_leases(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The leases that are live."""
    return conn.execute(
        "SELECT * FROM leases WHERE state != ? ORDER BY id", (RELEASED,)
    ).fetchall()


def pool_used(conn: sqlite3.Connection, pool: str) -> int:
    """The units a pool has taken.

    A released lane holds no unit and a stopped one holds none either:
    its window is gone. This is the sum the claim applies, read the
    same way.
    """
    filling = conn.execute(
        "SELECT cost FROM leases WHERE state NOT IN (?, ?) AND pool = ?",
        (RELEASED, STOPPED, pool)).fetchall()
    return sum(row["cost"] for row in filling)


def set_state(conn: sqlite3.Connection, lease_id: int, state: str,
              now: float | None = None,
              opened_at: float | None = None) -> None:
    """Record a lease's state, and when it last changed.

    The time is only moved when the state actually changes: an age that
    restarts on every read says nothing about how long the lane has been
    in that state.

    `opened_at` is the window's opening time the caller read: the write
    lands only while the row still carries it. A reconcile that read the
    row before a window opened therefore leaves the lane that is starting
    alone.
    A released row stays released whatever a caller writes after it:
    an ending is the last state a lease has.
    """
    now = time.time() if now is None else now
    if opened_at is None:
        conn.execute(
            "UPDATE leases SET state = ?, state_since = ? WHERE id = ? "
            "AND state != ? AND state != ?",
            (state, now, lease_id, state, RELEASED),
        )
        return
    conn.execute(
        "UPDATE leases SET state = ?, state_since = ? WHERE id = ? "
        "AND state != ? AND window_opened_at = ? AND state != ?",
        (state, now, lease_id, state, opened_at, RELEASED),
    )


# ----- the history ---------------------------------------------------------

# How a lease ended. The state says the lane is over; the outcome says
# what it was.
OUTCOME_MERGED = "merged"
OUTCOME_ABANDONED = "abandoned"
OUTCOME_RELEASED = "released"


def record_history(conn: sqlite3.Connection, lease_id: int, outcome: str,
                   pr: int | None = None, pr_state: str | None = None,
                   finished_at: float | None = None) -> None:
    """Write what a lease's ending was.

    The pull request is written only when it is known; a lane released
    without one leaves the columns empty.
    """
    now = time.time() if finished_at is None else finished_at
    conn.execute(
        "UPDATE leases SET finished_at = ?, outcome = ?, "
        "pr = COALESCE(?, pr), pr_state = COALESCE(?, pr_state) "
        "WHERE id = ?", (now, outcome, pr, pr_state, lease_id))


def record_window_opened(conn: sqlite3.Connection, lease_id: int,
                         opened_at: float | None = None,
                         state: str | None = None) -> tuple[float, bool]:
    """Record when a lease's window opened, and say when.

    The window is open from here on, so a reconcile that cannot see it
    knows the lane stopped.

    The state the lease has to be in for the window to count is given
    by the caller: a lease that stopped in the meantime keeps no
    window, and the write changes nothing.
    """
    now = time.time() if opened_at is None else opened_at
    if state is None:
        changed = conn.execute(
            "UPDATE leases SET window_opened_at = ? WHERE id = ?",
            (now, lease_id)).rowcount
    else:
        changed = conn.execute(
            "UPDATE leases SET window_opened_at = ? WHERE id = ? AND state = ?",
            (now, lease_id, state)).rowcount
    return now, bool(changed)


def record_base_sha(conn: sqlite3.Connection, lease_id: int,
                    base_sha: str) -> None:
    """Record the commit a lease's worktree was cut at.

    The worktree may sit on another commit later, so the lease has to
    say which one it was given.
    """
    conn.execute("UPDATE leases SET base_sha = ? WHERE id = ?",
                 (base_sha, lease_id))


def undo_claim(conn: sqlite3.Connection, lease_id: int,
               state: str | None = None) -> bool:
    """Take a claim back: the lease goes, as it never was.

    The state the lease has to be in is given by the caller: a lease
    that stopped or ended keeps its row, and nothing is taken back.
    """
    if state is None:
        changed = conn.execute("DELETE FROM leases WHERE id = ?",
                               (lease_id,)).rowcount
    else:
        changed = conn.execute("DELETE FROM leases WHERE id = ? AND state = ?",
                               (lease_id, state)).rowcount
    return bool(changed)


# ----- the claim ------------------------------------------------------------

@dataclass(frozen=True)
class Request:
    """What a spawn asks for."""

    repo: str
    issue: int
    harness: str
    profile: str
    model: str
    pool: str
    cost: int
    branch: str
    base: str
    worktree: str
    clone: Path
    tmux_session: str
    window: str
    session: str
    harness_session: str
    launch: str
    # The model a launch fills as {model}; empty where nothing launches.
    harness_model: str = ""
    # The brief the lane reads, and the request the lease came from.
    # Both are empty for a spawn that was not queued.
    brief: str = ""
    queue_id: int | None = None


def refuse_taken_places(client: KeeperClient, agent: Agent,
                        req: Request, exclude: int | None = None) -> None:
    """Refuse a spawn whose place is already taken by something else.

    The claim refuses the places a live lease holds and names the
    holder. These are the places nothing leased: a worktree, a branch
    or a window somebody else made. The worktree, the branch and the
    window are on the agent host, so they are asked about there.

    `exclude` leaves one lease out: the one that is starting holds its
    own places.
    """
    if path_exists(agent, req.worktree) and not leased(client, "worktree",
                                                        req.worktree,
                                                        exclude=exclude):
        raise Refusal("worktree", f"worktree {req.worktree} already exists")
    # A branch still to be named takes no place: the default carries the
    # id of a lease not yet claimed.
    if req.branch and branch_exists(agent, req.clone, req.branch) \
            and not leased(client, "branch", req.branch, exclude=exclude):
        raise Refusal("branch",
                      f"branch {req.branch} already exists in {req.clone}")
    if window_exists_at(agent, req.tmux_session, req.window) and not leased(
            client, "window", req.window, session=req.tmux_session,
            exclude=exclude):
        raise Refusal("window",
                      f"window {req.tmux_session}:{req.window} is already open")


def leased(client: KeeperClient, column: str, value: str,
           session: str | None = None, exclude: int | None = None) -> bool:
    """Whether a live lease holds a place.

    The column names the field, and only the fields the leases record.
    `exclude` leaves one lease out: the one that is starting holds its
    own places.
    """
    for lease in client.now()["leases"]:
        if exclude is not None and lease["id"] == exclude:
            continue
        if column == "window":
            if lease["tmux_session"] == session and lease["window"] == value:
                return True
        elif lease[column] == value:
            return True
    return False


def path_exists(agent: Agent, path: str) -> bool:
    """Whether a path is there, on the agent host."""
    code, _, _ = agent.run(["test", "-e", path])
    return code == 0


def path_readable(agent: Agent, path: str) -> bool:
    """Whether the path is a regular file the lane can read.

    A directory is readable and it exists, and neither is a brief: the
    lane reads a file.
    """
    if agent.run(["test", "-f", path])[0] != 0:
        return False
    return agent.run(["test", "-r", path])[0] == 0


def branch_exists(agent: Agent, clone: Path, branch: str) -> bool:
    """Whether the clone already carries a branch."""
    code, _, _ = agent.run(["git", "-C", str(clone), "rev-parse", "--verify",
                             "--quiet", f"refs/heads/{branch}"])
    return code == 0


def default_branch(issue: int, lease_id: int) -> str:
    """The branch a lease works on, when none was given.

    The lease id keeps the next lane on an issue off an earlier part's
    branch, and off its pull request. A branch then names the lease that
    owns it.
    """
    return f"lane/{issue}-{lease_id}"


@contextmanager
def transaction(conn: sqlite3.Connection):
    """One transaction, and a rollback when it fails.

    The write lock is taken at once: a check that reads and then writes
    lets two callers pass it.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def refuse_holders(conn: sqlite3.Connection, req: Request) -> None:
    """Refuse a request whose place a live lease holds.

    The lease names the holder, so the refusal says which one to end.
    """
    holder = conn.execute(
        "SELECT id, window, session FROM leases WHERE state != ? "
        "AND repo = ? AND issue = ?",
        (RELEASED, req.repo, req.issue),
    ).fetchone()
    if holder is not None:
        raise Refusal(
            "lease",
            f"{req.repo}#{req.issue} is leased by lease {holder['id']} "
            f"(window {holder['window']}, session {holder['session']})")
    holder = conn.execute(
        "SELECT id, window, session FROM leases WHERE state != ? "
        "AND worktree = ?",
        (RELEASED, req.worktree),
    ).fetchone()
    if holder is not None:
        raise Refusal(
            "lease",
            f"worktree {req.worktree} is leased by lease {holder['id']} "
            f"(window {holder['window']}, session {holder['session']})")
    holder = conn.execute(
        "SELECT id, window, session FROM leases WHERE state != ? "
        "AND tmux_session = ? AND window = ?",
        (RELEASED, req.tmux_session, req.window),
    ).fetchone()
    if holder is not None:
        raise Refusal(
            "lease",
            f"window {req.tmux_session}:{req.window} is leased by lease "
            f"{holder['id']} (window {holder['window']}, "
            f"session {holder['session']})")


def refuse_queued_holders(conn: sqlite3.Connection, req: Request) -> None:
    """Refuse a request whose place a waiting request holds.

    The request at the head of the queue would fail to start otherwise:
    the place it waits for is taken.
    """
    row = conn.execute(
        "SELECT id, session FROM queue WHERE state = ? AND repo = ? "
        "AND issue = ?", (QUEUED, req.repo, req.issue)).fetchone()
    if row is not None:
        raise Refusal(
            "queue",
            f"{req.repo}#{req.issue} is waited for by request {row['id']} "
            f"(session {row['session']})")
    row = conn.execute(
        "SELECT id, session FROM queue WHERE state = ? AND worktree = ?",
        (QUEUED, req.worktree)).fetchone()
    if row is not None:
        raise Refusal(
            "queue",
            f"worktree {req.worktree} is waited for by request {row['id']} "
            f"(session {row['session']})")
    row = conn.execute(
        "SELECT id, session FROM queue WHERE state = ? "
        "AND tmux_session = ? AND window = ?",
        (QUEUED, req.tmux_session, req.window)).fetchone()
    if row is not None:
        raise Refusal(
            "queue",
            f"window {req.tmux_session}:{req.window} is waited for by "
            f"request {row['id']} (session {row['session']})")


def insert_lease(conn: sqlite3.Connection, req: Request, size: int,
                 state: str = "busy") -> tuple[int, str]:
    """Put the lease in, and say which branch it works on.

    The default branch carries the id the INSERT produces, so the row
    goes in blank and is filled before the COMMIT: no reader sees a
    lease without one.
    """
    filling = conn.execute(
        "SELECT id, window, session, cost FROM leases "
        "WHERE state NOT IN (?, ?) AND pool = ? ORDER BY id",
        (RELEASED, STOPPED, req.pool),
    ).fetchall()
    used = sum(row["cost"] for row in filling)
    if used + req.cost > size:
        holders = ", ".join(
            f"lease {row['id']} (window {row['window']}, "
            f"session {row['session']}) holds {row['cost']}"
            for row in filling) or "no lease"
        raise Refusal(
            "pool",
            f"pool {req.pool} is full: {used} of {size} units are taken "
            f"and this profile costs {req.cost}; {holders}")
    cursor = conn.execute(
        "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
        "cost, branch, base, base_sha, brief, queue_id, worktree, clone, "
        "tmux_session, window, session, harness_session, state, state_since, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (req.repo, req.issue, req.harness, req.profile, req.model,
         req.pool, req.cost, req.branch, req.base, "", req.brief,
         req.queue_id, req.worktree, str(req.clone), req.tmux_session,
         req.window, req.session, req.harness_session, state, time.time(),
         time.time()),
    )
    lease_id = int(cursor.lastrowid)
    branch = req.branch
    if not branch:
        branch = default_branch(req.issue, lease_id)
        conn.execute("UPDATE leases SET branch = ? WHERE id = ?",
                     (branch, lease_id))
    return lease_id, branch


def claim(conn: sqlite3.Connection, req: Request,
          size: int) -> tuple[int, str]:
    """Take the lease, or refuse, and say which branch it works on.

    The claim is one transaction, taken before anything outside the
    database happens: a check that reads and then writes lets two callers
    pass it, and a unique index cannot sum a pool's costs.

    A pool with requests waiting takes no plain claim: the unit belongs
    to the request at the head of its queue, or the queue is a slower way
    to lose the race it exists to fix.
    """
    with transaction(conn):
        refuse_holders(conn, req)
        refuse_queued_holders(conn, req)
        waiting = queued_requests(conn, req.pool)
        if waiting:
            raise Refusal(
                "queue",
                f"pool {req.pool} has {len(waiting)} request(s) waiting; a "
                "plain spawn would take the unit ahead of them, so queue "
                "with `lane spawn --queue`")
        return insert_lease(conn, req, size)


# ----- the queue ------------------------------------------------------------

def queued_requests(conn: sqlite3.Connection,
                    pool: str | None = None) -> list[sqlite3.Row]:
    """The requests waiting for a unit, oldest first."""
    if pool is None:
        return conn.execute(
            "SELECT * FROM queue WHERE state = ? ORDER BY id", (QUEUED,)
        ).fetchall()
    return conn.execute(
        "SELECT * FROM queue WHERE state = ? AND pool = ? ORDER BY id",
        (QUEUED, pool)).fetchall()


def failed_requests(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The requests whose start failed, oldest first."""
    return conn.execute(
        "SELECT * FROM queue WHERE state = ? ORDER BY id", (FAILED,)
    ).fetchall()


def queue_depth(size: int, percent: int) -> int:
    """How many requests a pool's queue holds.

    The depth is a percentage of the pool, rounded down, and at least
    one, so a pool always has room for a request.
    """
    return max(1, size * percent // 100)


def pool_used_for_promotion(conn: sqlite3.Connection, pool: str,
                             now: float) -> int:
    """The units a pool has taken, as the queue sees them.

    A lease that stopped less than the grace ago still holds its unit:
    the lane is restarted in place, and the queue waits for it.
    """
    rows = conn.execute(
        "SELECT cost, state, state_since FROM leases WHERE pool = ? "
        "AND state != ?", (pool, RELEASED)).fetchall()
    used = 0
    for row in rows:
        if row["state"] == STOPPED and now - row["state_since"] >= STOPPED_GRACE:
            continue
        used += row["cost"]
    return used


def request_of(row: sqlite3.Row) -> Request:
    """A queued request, as a spawn asks for it."""
    return Request(
        repo=row["repo"],
        issue=row["issue"],
        harness=row["harness"],
        profile=row["profile"],
        model=row["model"],
        pool=row["pool"],
        cost=row["cost"],
        branch=row["branch"],
        base=row["base"],
        brief=row["brief"],
        worktree=row["worktree"],
        clone=Path(row["clone"]),
        tmux_session=row["tmux_session"],
        window=row["window"],
        session=row["session"],
        harness_session=row["harness_session"],
        launch="",
        queue_id=row["id"],
    )


def enqueue(conn: sqlite3.Connection, req: Request, size: int,
            percent: int) -> dict:
    """Take a lease when the pool has room, or record a request that waits.

    One transaction decides it, so two callers cannot both start a lane
    and wait for one. A pool with requests waiting takes no new lane.
    """
    with transaction(conn):
        refuse_holders(conn, req)
        refuse_queued_holders(conn, req)
        waiting = queued_requests(conn, req.pool)
        if not waiting:
            try:
                lease_id, branch = insert_lease(conn, req, size)
            except Refusal as exc:
                if exc.key != "pool":
                    raise
            else:
                return {"status": "claimed", "lease": lease_id,
                        "branch": branch}
        depth = queue_depth(size, percent)
        if len(waiting) >= depth:
            holders = ", ".join(
                f"request {row['id']} ({row['repo']}#{row['issue']}, "
                f"session {row['session']})" for row in waiting)
            raise Refusal(
                "queue",
                f"pool {req.pool} is full and holds {len(waiting)} of its "
                f"{depth} queued requests; {holders}")
        cursor = conn.execute(
            "INSERT INTO queue (repo, issue, harness, profile, model, pool, "
            "cost, branch, base, brief, worktree, clone, tmux_session, "
            "window, session, harness_session, state, detail, lease_id, "
            "created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (req.repo, req.issue, req.harness, req.profile, req.model,
             req.pool, req.cost, req.branch, req.base, req.brief,
             req.worktree, str(req.clone), req.tmux_session, req.window,
             req.session, req.harness_session, QUEUED, "", None,
             time.time(), time.time()),
        )
        return {"status": "queued", "queue": int(cursor.lastrowid),
                "position": len(waiting) + 1}


def take_lease(conn: sqlite3.Connection, req: Request, size: int,
               state: str = "busy") -> tuple[int, str]:
    """Take the lease for a request that is starting.

    The request stops waiting before the lease is made, so the place it
    waited for is the lease's and not the request's.
    """
    refuse_holders(conn, req)
    refuse_queued_holders(conn, req)
    return insert_lease(conn, req, size, state)


def promote(conn: sqlite3.Connection, pools: dict[str, int],
            now: float) -> list[dict]:
    """Promote the requests whose pool has room, oldest first.

    A request too big for the room left blocks the ones behind it: the
    queue stops there.
    """
    promoted: list[dict] = []
    for pool, size in sorted(pools.items()):
        used = pool_used_for_promotion(conn, pool, now)
        while True:
            row = conn.execute(
                "SELECT * FROM queue WHERE pool = ? AND state = ? "
                "ORDER BY id LIMIT 1", (pool, QUEUED)).fetchone()
            if row is None:
                break
            if row["cost"] > size:
                # The request can never fit in this pool, so it says so
                # and the next request gets the unit.
                conn.execute("UPDATE queue SET state = ?, detail = ?, "
                             "lease_id = NULL, updated_at = ? WHERE id = ?",
                             (FAILED, f"the request costs {row['cost']} and "
                                      f"pool {pool} holds {size} unit(s)",
                              now, row["id"]))
                continue
            if used + row["cost"] > size:
                break
            conn.execute("UPDATE queue SET state = ?, updated_at = ? "
                         "WHERE id = ?", (STARTING, now, row["id"]))
            try:
                lease_id, _ = take_lease(conn, request_of(row), size,
                                         STARTING)
            except Refusal as exc:
                # The request's place is taken, so it cannot start. It
                # says why, and the next request gets the unit.
                conn.execute("UPDATE queue SET state = ?, detail = ?, "
                             "lease_id = NULL, updated_at = ? WHERE id = ?",
                             (FAILED, exc.detail, now, row["id"]))
                continue
            conn.execute("UPDATE queue SET lease_id = ? WHERE id = ?",
                         (lease_id, row["id"]))
            used += row["cost"]
            promoted.append(lease_of(conn, lease_id))
    return promoted


def lease_of(conn: sqlite3.Connection, lease_id: int) -> dict:
    """One lease, as the record holds it."""
    row = conn.execute("SELECT * FROM leases WHERE id = ?",
                       (lease_id,)).fetchone()
    return lease_record(row, time.time(), None)


def queue_record(row: sqlite3.Row, position: int | None = None,
                 now: float | None = None) -> dict:
    """One request, as it is recorded."""
    record = dict(row)
    record["kind"] = "request"
    if position is not None:
        record["position"] = position
    if now is not None:
        record["age_seconds"] = int(max(0.0, now - row["created_at"]))
    return record


# ----- the window -----------------------------------------------------------

# Where a command runs: on the agent host, or here.
Runner = Agent | Local


def window_target(lease: dict) -> str:
    """The tmux target of a lease's window."""
    return f"{lease['tmux_session']}:{lease['window']}"


def window_exists_at(runner: Runner, session: str, window: str) -> bool:
    """Whether a window is open in a session.

    The window is the fact. The process behind it may have died and the
    window may still be open, and the other way round, so the window is
    what is asked about.
    """
    code, out, _ = runner.run(
        ["lane-agent", "tmux", "list-windows", "-t", f"{session}:",
         "-F", "#{window_name}"])
    if code != 0:
        return False
    return window in out.splitlines()


def window_exists(runner: Runner, lease: dict) -> bool:
    """Whether the lease's window is still there."""
    return window_exists_at(runner, lease["tmux_session"], lease["window"])


def window_state_at(runner: Runner, session: str, window: str) -> str:
    """Whether a window is there, and whether the answer is sure.

    A tmux that fails for a reason of its own answers nothing: an ssh
    error says nothing about the window. Only tmux says a window is
    gone.
    """
    code, out, err = runner.run(
        ["lane-agent", "tmux", "list-windows", "-t", f"{session}:",
         "-F", "#{window_name}"])
    if code == 0:
        return PRESENT if window in out.splitlines() else ABSENT
    # A tmux with no server, or one with no such session, says the
    # window is gone.
    if "no server running" in err or "can't find session" in err \
            or "session not found" in err:
        return ABSENT
    return UNKNOWN


def capture_pane(runner: Runner, lease: dict) -> str:
    """The lease's window, as text.

    The read happens where the window is: the pane is on the agent
    host, and only the agent host can see it.
    """
    code, out, _ = runner.run(["lane-agent", "capture", window_target(lease)])
    return out if code == 0 else ""


def launch_text(launch: str, profile: str, window: str, session: str,
                model: str) -> str:
    """The command that starts a harness.

    The session id is the harness's own name for the conversation, so
    the same command starts it and brings it back.
    """
    return (launch
            .replace("{profile}", profile)
            .replace("{window}", window)
            .replace("{session}", session)
            .replace("{model}", model))


def harness_model(harness: Harness, profile: Profile) -> str:
    """The model a launch fills as {model}, refused before anything starts.

    Filled with nothing, the launcher would start on whatever model the
    harness defaults to, and the pane's footer would be the first sign.
    """
    if "{model}" in harness.launch and not profile.harness_model:
        raise Refusal("profile",
                      f"harness {harness.name} fills {{model}}, and profile "
                      f"{profile.name} sets no harness_model")
    return profile.harness_model


def send_launch(runner: Runner, target: str, text: str) -> None:
    """Type a command into a window and press Enter.

    The text goes in with `-l`, and the Enter is a separate call: with
    `-l` a trailing Enter is typed as the five letters, not the key.
    """
    for keys in (["-l", text], ["Enter"]):
        code, _, err = runner.run(["lane-agent", "tmux", "send-keys",
                                   "-t", target, *keys])
        if code != 0:
            raise StepFailure("launch", CommandError(["tmux", "send-keys"],
                                                      code, err).detail())


def tail(lines: list[str], count: int) -> list[str]:
    """The last `count` lines that say something."""
    return [line for line in lines if line.strip()][-count:]


def footer(lines: list[str]) -> list[str]:
    """The lines below the last rule: the harness's own footer.

    A rule is where the pane's input box is closed, and the transcript
    sits above it. A pane with no rule falls back to its last line.
    """
    for index in range(len(lines) - 1, -1, -1):
        if RULE_LINE.fullmatch(lines[index].strip()):
            return [line for line in lines[index + 1:] if line.strip()]
    return tail(lines, 1)


def model_in_footer(lines: list[str], model: str) -> bool:
    """Whether the pane's status line names the profile's model.

    A lane that fell back to another model says so in its status line,
    and that is the only place it says it.
    """
    pattern = re.compile(model)
    return any(pattern.search(line) for line in tail(lines, FOOTER_LINES))


def is_flood(capture: str) -> bool:
    """Whether the pane is full of one repeated character.

    The character on its own is no flood: a lane reading a file that
    quotes it sees it on the screen.
    """
    lines = [line for line in capture.splitlines() if line.strip()]
    repeats = [line for line in lines if set(line.strip()) == {FLOOD_CHAR}]
    return len(repeats) >= 3


def pane_state(harness: str, profile: str, model: str,
               captures: list[str]) -> str:
    """What a lane's pane says about it.

    A flood and a pane with nothing on it come first, for every
    harness. Then the harness reads its own: claude's dialog and
    footer, pi's spinner, and hermes's prompt.
    """
    if is_flood(captures[-1]):
        return "flood"
    lines = captures[-1].splitlines()
    if not tail(lines, 1):
        # The pane has nothing on it: the harness has not drawn yet, and
        # a pane that says nothing says nothing about the model.
        return "busy"
    if harness == "claude":
        # The markers sit in the footer: a transcript that quotes them
        # is a lane talking, not the harness working.
        foot = footer(lines)
        if any(CLAUDE_DIALOG_LINE in line for line in foot):
            return "approval"
        if not model_in_footer(foot, model):
            return "fallback"
        working = any(CLAUDE_WORKING_LINE in line for line in foot)
        return "busy" if working else "idle"
    if harness == "pi":
        working = any(
            WORKING_LINE in line
            for capture in captures
            for line in tail(capture.splitlines(), WORKING_LINES)
        )
        if not model_in_footer(lines, model):
            return "fallback"
        return "busy" if working else "idle"
    if any(APPROVAL_LINE in line for line in lines[-20:]):
        return "approval"
    idle = any(f"{profile} ❯" in line for line in tail(lines, PROMPT_LINES))
    if idle and any(BUDGET_LINE in line for line in lines[-10:]):
        return "budget"
    if not model_in_footer(lines, model):
        return "fallback"
    return "idle" if idle else "busy"


def pi_settle() -> float:
    """How long two captures of a pi lane are apart."""
    raw = os.environ.get("LANE_PI_SETTLE")
    if raw is None:
        return DEFAULT_PI_SETTLE
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_PI_SETTLE


def post_state(client: KeeperClient, lease: dict, state: str,
               opened_at: float | None = None, pr: int | None = None,
               pr_state: str | None = None,
               stats: dict | None = None) -> None:
    """Record one lease's state.

    Another session can release the lease between the read of it and
    the post, so only a refusal naming this lease is let go; a keeper
    that is down still fails the caller.
    """
    released = f"lease {lease['id']} is released"
    try:
        client.state(lease["id"], state, opened_at=opened_at, pr=pr,
                     pr_state=pr_state, stats=stats)
    except Refusal as exc:
        if exc.key == "lease" and exc.detail == released:
            return
        raise


def reconcile(client: KeeperClient, agent: Agent) -> None:
    """Mark a lease whose window is gone as stopped.

    Every command reads the leases first, so a closed window is noticed
    by the next command. A lease still opening its window keeps its
    state, and so does one whose window opened after this read.
    """
    for lease in client.now()["leases"]:
        if not lease["window_opened_at"]:
            continue
        if not window_exists(agent, lease):
            post_state(client, lease, STOPPED,
                       opened_at=lease["window_opened_at"])


def read_states(client: KeeperClient, agent: Agent,
                leases: list[dict]) -> None:
    """Read every live lease's state from its window and record it.

    The pane says what the lane is doing. A process match cannot say any
    of that, and `pgrep -f` matches the reader's own command line.

    A lease that is starting waits for its window, and so does one whose
    window was never recorded: its pane says nothing yet, and a state
    read there would hide the start from the recovery.
    """
    live = [lease for lease in leases
            if lease["state"] not in (RELEASED, STARTING)
            and lease["window_opened_at"]]
    first = {lease["id"]: capture_pane(agent, lease) for lease in live}
    pi_leases = [lease for lease in live if lease["harness"] == "pi"]
    if pi_leases:
        # One capture cannot tell a spinner between frames from an idle
        # lane, so a pi lane is read twice.
        time.sleep(pi_settle())
    for lease in live:
        if lease["state"] == "stopped" and not window_exists(agent, lease):
            # A stopped lane stays stopped.
            continue
        captures = [first[lease["id"]]]
        if lease["harness"] == "pi":
            captures.append(capture_pane(agent, lease))
        state = pane_state(lease["harness"], lease["profile"],
                           lease["model"], captures)
        post_state(client, lease, state)


def all_leases(client: KeeperClient) -> list[dict]:
    """Every lease the record holds, live and ended, in the record's order."""
    leases = list(client.now()["leases"]) + client.history(HISTORY_LIMIT)
    leases.sort(key=lambda lease: lease["id"])
    return leases


# ----- the pull request ----------------------------------------------------

@dataclass(frozen=True)
class PullRequest:
    """The pull request a branch carries."""

    number: int
    state: str
    head: str


# The states a pull request is in.
MERGED = "MERGED"
CLOSED = "CLOSED"
OPEN = "OPEN"


def pr_opened_at(record: dict) -> float | None:
    """When a pull request record says it opened, in epoch seconds.

    None when it says nothing, and an unknown age filters nothing out.
    """
    value = str(record.get("createdAt") or "")
    try:
        opened = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return opened.timestamp()


def lease_pr(agent: Agent | Local, lease: dict) -> tuple[PullRequest, str] | None:
    """The lane's pull request and its branch: worktree branch first,
    then recorded.

    An implementer can push from a branch the spawn did not cut; that
    branch is never the continuation, so it keeps the cutoff. The
    recorded branch uses `lease_pr_since`.
    """
    branch = worktree_branch(agent, Path(lease["worktree"]))
    if branch and branch != lease["branch"]:
        pr = find_pr(lease["repo"], branch, lease["created_at"])
        if pr is not None:
            return pr, branch
    pr = find_pr(lease["repo"], lease["branch"], lease_pr_since(lease))
    if pr is None:
        return None
    return pr, lease["branch"]


def lease_pr_since(lease: dict) -> float | None:
    """The cutoff the recorded-branch pull-request lookup uses.

    A base naming the branch itself, either spelling, continues its
    pull request, which predates the lease; any other base, a sha
    included, only a pull request opened after the lease is that
    lane's.
    """
    branch = lease["branch"]
    if lease["base"] in (f"origin/{branch}",
                         f"refs/remotes/origin/{branch}"):
        return None
    return lease["created_at"]


def find_pr(repo: str, branch: str,
            since: float | None = None) -> PullRequest | None:
    """The pull request whose head is the branch.

    None says there is none: the branch was never pushed, or its pull
    request was deleted.

    `since` is when a lease began: a pull request opened before it
    belongs to whoever held the branch name first.
    """
    code, out, err = run(["gh", "pr", "list", "-R", repo, "--head", branch,
                          "--state", "all", "--json",
                          "number,state,headRefOid,mergedAt,createdAt",
                          "--limit", "1"])
    if code != 0:
        raise StepFailure("pr", CommandError(["gh", "pr", "list"], code,
                                             err).detail())
    try:
        records = json.loads(out or "[]")
    except json.JSONDecodeError as exc:
        raise StepFailure("pr", f"gh pr list answered with something that is "
                                 f"not JSON: {exc}")
    if not records:
        return None
    record = records[0]
    opened = pr_opened_at(record)
    # `gh` lists newest first, so a record older than the lease leaves
    # nothing newer. Its stamp is whole seconds, so the lease rounds
    # down: a lane that pushed in the second it was claimed in pushed
    # after the claim.
    if since is not None and opened is not None and opened < int(since):
        return None
    return PullRequest(number=int(record.get("number") or 0),
                       state=str(record.get("state") or ""),
                       head=str(record.get("headRefOid") or ""))


# ----- the processes a lane leaves behind -----------------------------------

def stop_lane_processes(agent: Agent, worktree: Path) -> list[str]:
    """Stop the processes the lane left running, and say which.

    They are on the agent host, so the helper stops them there. The
    group goes, not the process: a reparented `gate-verify` holds the
    builder's bench lock.
    """
    code, out, err = agent.run(["lane-agent", "stop-in", str(worktree)])
    if code != 0:
        raise StepFailure("process", CommandError(["lane-agent", "stop-in"],
                                                   code, err).detail())
    return [line for line in out.splitlines() if line.strip()]


# ----- the side effects of a spawn ------------------------------------------

class Spawn:
    """The side effects of one spawn, in order, each with its undo."""

    def __init__(self, client: KeeperClient, agent: Agent, cfg: Config,
                 req: Request, lease_id: int):
        self.client = client
        self.agent = agent
        self.cfg = cfg
        self.req = req
        self.lease_id = lease_id
        self.undone: list[str] = []
        self.label_added = False
        self.worktree_cut = False
        self.branch_cut = False
        self.window_opened = False
        self.window_id = ""
        self.base_sha = ""

    def _gh(self, *args: str) -> str:
        """A call to the forge, from the coordinator."""
        code, out, err = run(["gh", *args])
        if code != 0:
            raise CommandError(["gh", *args], code, err)
        return out

    def _git(self, directory: Path, *args: str) -> str:
        """A call to git, on the agent host."""
        code, out, err = self.agent.run(["git", "-C", str(directory), *args])
        if code != 0:
            raise CommandError(["git", "-C", str(directory), *args], code, err)
        return out

    def _tmux(self, *args: str) -> str:
        """A call to tmux, on the agent host."""
        code, out, err = self.agent.run(["lane-agent", "tmux", *args])
        if code != 0:
            raise CommandError(["tmux", *args], code, err)
        return out

    # -- the steps

    def label(self) -> None:
        """Put `lane:active` on the issue.

        The label is created first: adding a label the repository does
        not have fails, and a lane whose issue carries no label cannot be
        found by anyone reading the issue.
        """
        try:
            self._gh("label", "create", LABEL, "--repo", self.req.repo,
                     "--force")
            # The add may land before the call that carries it is cut
            # short, so from here the label is on the issue.
            self.label_added = True
            self._gh("issue", "edit", str(self.req.issue), "--repo",
                     self.req.repo, "--add-label", LABEL)
        except CommandError as exc:
            raise StepFailure("label", exc.detail()) from exc

    def undo_label(self) -> None:
        """Take the label back off."""
        if not self.label_added:
            return
        try:
            self._gh("issue", "edit", str(self.req.issue), "--repo",
                     self.req.repo, "--remove-label", LABEL)
        except CommandError as exc:
            self.undone.append(f"label: {exc.detail()}")

    def worktree(self) -> None:
        """Cut the worktree the lane works in.

        The commit the worktree is cut from is recorded before the cut:
        a worktree reused later may sit on another commit, and the lease
        has to say which one it was given.
        """
        try:
            self._git(self.req.clone, "fetch", "origin")
            base = self._git(self.req.clone, "rev-parse", self.req.base).strip()
            self.base_sha = base
            # The cut may land before the call that carries it is cut
            # short, so the flags go up first. A worktree the clone
            # already carried belongs to whoever cut it, and a branch
            # it already carried belongs to whoever cut it.
            self.worktree_cut = not self._worktree_known()
            self.branch_cut = not branch_exists(self.agent, self.req.clone,
                                                self.req.branch)
            self._git(self.req.clone, "worktree", "add", "-b", self.req.branch,
                      self.req.worktree, self.req.base)
            head = self._git(self.req.worktree, "rev-parse", "HEAD").strip()
        except CommandError as exc:
            raise StepFailure("worktree", exc.detail()) from exc
        if head != base:
            raise StepFailure(
                "worktree",
                f"the worktree was cut at {head[:12]}, not at the base "
                f"{base[:12]}")

    def _worktree_known(self) -> bool:
        """Whether the clone knows about the worktree."""
        try:
            listed = self._git(self.req.clone, "worktree", "list",
                               "--porcelain")
        except CommandError:
            return False
        return str(self.req.worktree) in listed

    def undo_worktree(self) -> None:
        """Remove the worktree, and the branch it cut, if it is untouched.

        The worktree goes only when this start cut it: a tree somebody
        else made while the request waited is theirs.

        A branch the harness has committed to is work, so only a branch
        that still points where it was cut is deleted.
        """
        if self.worktree_cut and self._worktree_known():
            try:
                self._git(self.req.clone, "worktree", "remove", "--force",
                          self.req.worktree)
            except CommandError as exc:
                self.undone.append(f"worktree: {exc.detail()}")
        if not self.branch_cut:
            return
        if not self.base_sha:
            return
        try:
            head = self._git(self.req.clone, "rev-parse", self.req.branch).strip()
            if head == self.base_sha:
                self._git(self.req.clone, "branch", "-D", self.req.branch)
        except CommandError:
            pass

    def window(self) -> None:
        """Open the window the lane runs in.

        The target ends in a colon: `-t 0` names window 0, and `-t 0:`
        names the session, so a new window is opened in it. The lease
        travels with the window, so a launcher in the pane can ask
        whether it is still live.

        The window's id comes with it: a window with that name may be
        somebody else's, so the window is closed by that id.
        """
        # The window may open before the call that carries it is cut
        # short, so the flag goes up first.
        self.window_opened = True
        try:
            self.window_id = self._tmux(
                "new-window", "-d", "-P", "-F", "#{window_id}",
                "-t", f"{self.req.tmux_session}:", "-n", self.req.window,
                "-c", self.req.worktree, "-e",
                f"LANE_LEASE={self.lease_id}",
                *self._gh_config_dir_args()).strip()
        except CommandError as exc:
            raise StepFailure("window", exc.detail()) from exc

    def _gh_config_dir_args(self) -> list[str]:
        """The `-e GH_CONFIG_DIR` a repository's entry names, or no flag.

        A repository whose implementer is a login of its own names the
        gh config directory that holds it.
        """
        repo = self.cfg.repos.get(self.req.repo)
        if repo is None or repo.gh_config_dir is None:
            return []
        return ["-e", f"GH_CONFIG_DIR={repo.gh_config_dir}"]

    def undo_window(self) -> None:
        """Close the window.

        The window goes by the id it was given: a window with that name
        may be somebody else's. A call cut short leaves no id, and then
        the name is the only handle there is.
        """
        if self.window_id:
            code, _, err = self.agent.run(["lane-agent", "tmux",
                                           "kill-window", "-t",
                                           self.window_id])
            if code != 0:
                self.undone.append(
                    f"window: {CommandError(['tmux', 'kill-window'], code, err).detail()}")
            return
        if not window_exists_at(self.agent, self.req.tmux_session,
                                self.req.window):
            return
        try:
            self._tmux("kill-window", "-t",
                       f"{self.req.tmux_session}:{self.req.window}")
        except CommandError as exc:
            self.undone.append(f"window: {exc.detail()}")

    def launch(self) -> None:
        """Start the harness in the window."""
        send_launch(self.agent, f"{self.req.tmux_session}:{self.req.window}",
                    launch_text(self.req.launch, self.req.profile,
                                self.req.window, self.req.harness_session,
                                self.req.harness_model))

    def brief(self) -> None:
        """Type the brief into the lane's window.

        The lane reads the brief where it runs: the path is on the agent
        host, and so is the window. A brief that is gone by then fails
        the start.
        """
        if not self.req.brief:
            return
        if not path_readable(self.agent, self.req.brief):
            raise StepFailure("brief",
                              f"the brief {self.req.brief} is not a readable "
                              "file")
        send_launch(self.agent, f"{self.req.tmux_session}:{self.req.window}",
                    BRIEF_TEXT.format(path=self.req.brief))

    def undo_steps(self) -> list:
        """The undos for what this spawn started, in reverse.

        A flag says this spawn started the thing, so the undo never
        touches what it did not make.
        """
        steps = []
        if self.window_opened:
            steps.append(self.undo_window)
        if self.worktree_cut:
            steps.append(self.undo_worktree)
        if self.label_added:
            steps.append(self.undo_label)
        return steps

    def run(self) -> None:
        """Do the side effects, and undo them if one fails.

        The undo runs in reverse, and the window takes the harness with
        it. Anything that ends the spawn early undoes what was done.

        The completion is outside that: a lease the recovery stopped
        while this start ran keeps the work it made, and the window
        this start opened goes with it.
        """
        try:
            self.label()
            self.worktree()
            self.window()
            self.launch()
            # The harness needs a moment to come up: the wait keeps the
            # coordinator's first keystroke out of the shell.
            time.sleep(self.cfg.ready_seconds)
            # The brief comes after the wait: the lane reads it when it
            # can, and a lane that cannot read it fails here.
            self.brief()
        except BaseException as exc:
            for step in self.undo_steps():
                step()
            undo_lease(self.client, self.lease_id)
            if not isinstance(exc, StepFailure):
                raise
            detail = exc.detail
            if self.undone:
                detail = f"{detail} (undoing: {'; '.join(self.undone)})"
            raise StepFailure(exc.step, detail) from exc
        # The start is complete now: the window is open and the lane has
        # what it was sent. A reconcile that cannot see the window knows
        # the lane stopped, and the commit the worktree was cut at goes
        # with the lease.
        try:
            self.client.opened(self.lease_id, base_sha=self.base_sha)
        except Refusal as exc:
            # The lease was stopped while this start ran: the recovery
            # found the start unfinished. The window this start opened
            # goes with it, and the lease stays stopped.
            self.undo_window()
            raise StepFailure("lease",
                              f"lease {self.lease_id} is no longer busy, so "
                              "the start did not finish; its window was "
                              "closed") from exc


# ----- bringing a stopped lane back ----------------------------------------

def claim_resume(conn: sqlite3.Connection, lease: sqlite3.Row,
                  profile: Profile, size: int) -> None:
    """Take a pool unit back for a stopped lane, or refuse.

    The claim is one transaction, as the spawn's is: two resumes racing
    for the last unit of a pool get one winner.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM leases WHERE id = ?",
                           (lease["id"],)).fetchone()
        if row is None:
            raise Refusal("lease", f"no lease {lease['id']}")
        if row["state"] != STOPPED:
            raise Refusal("state", f"lease {row['id']} is {row['state']}; "
                                   f"only a stopped lane can be resumed")
        if not row["harness_session"]:
            raise Refusal("session", f"lease {row['id']} records no session "
                                     f"id, so it cannot be resumed")
        filling = conn.execute(
            "SELECT id, window, session, cost FROM leases "
            "WHERE state NOT IN (?, ?) AND pool = ? AND id != ? ORDER BY id",
            (RELEASED, STOPPED, profile.pool, row["id"])).fetchall()
        used = sum(holder["cost"] for holder in filling)
        if used + profile.cost > size:
            holders = ", ".join(
                f"lease {holder['id']} (window {holder['window']}, "
                f"session {holder['session']}) holds {holder['cost']}"
                for holder in filling) or "no lease"
            raise Refusal(
                "pool",
                f"pool {profile.pool} is full: {used} of {size} units are "
                f"taken and this profile costs {profile.cost}; {holders}")
        # The window opens after the claim, so a reconcile that runs in
        # between leaves the lane alone, as it does for a spawn in flight.
        conn.execute(
            "UPDATE leases SET state = ?, state_since = ?, "
            "window_opened_at = 0 WHERE id = ?",
            ("busy", time.time(), row["id"]))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def close_window(agent: Agent, lease: dict) -> str | None:
    """Close the lease's window, and say why it could not be closed."""
    if not window_exists_at(agent, lease["tmux_session"], lease["window"]):
        return None
    code, _, err = agent.run(["lane-agent", "tmux", "kill-window", "-t",
                              window_target(lease)])
    if code != 0:
        return CommandError(["tmux", "kill-window"], code, err).detail()
    return None


def resume_lane(client: KeeperClient, agent: Agent, cfg: Config,
                lease: dict, profile: Profile, harness: Harness) -> None:
    """Start the harness again in a new window on the lane's worktree.

    The lease takes its pool unit back first, so two resumes racing for
    the last unit get one winner. A failure closes the window and stops
    the lease.
    """
    model = harness_model(harness, profile)
    client.resume(lease["id"])
    window_opened = False
    try:
        worktree = Path(lease["worktree"])
        if not path_exists(agent, str(worktree)):
            raise Refusal("worktree", f"the worktree {worktree} is gone, so "
                                      f"lease {lease['id']} cannot be "
                                      f"resumed")
        target = window_target(lease)
        if window_exists_at(agent, lease["tmux_session"], lease["window"]):
            raise Refusal("window", f"window {target} is already open")
        # The window may open before the call that carries it is cut
        # short, so the flag goes up first.
        window_opened = True
        gh_env: list[str] = []
        repo = cfg.repos.get(lease["repo"])
        if repo is not None and repo.gh_config_dir is not None:
            # Beside the lease, as on spawn: every gh call in the lane
            # then acts as the login that directory holds.
            gh_env = ["-e", f"GH_CONFIG_DIR={repo.gh_config_dir}"]
        code, _, err = agent.run(["lane-agent", "tmux", "new-window", "-d",
                                  "-t", f"{lease['tmux_session']}:", "-n",
                                  lease["window"], "-c", str(worktree), "-e",
                                  f"LANE_LEASE={lease['id']}", *gh_env])
        if code != 0:
            raise StepFailure("window", CommandError(["tmux", "new-window"],
                                                      code, err).detail())
        send_launch(agent, target, launch_text(harness.launch,
                                                lease["profile"],
                                                lease["window"],
                                                lease["harness_session"],
                                                model))
        # The resume is complete now: the harness is up. A lease that
        # never records this is a start that was cut short.
        client.opened(lease["id"])
    except BaseException:
        if window_opened:
            undone = close_window(agent, lease)
            if undone:
                print(f"WARN window: {undone}", file=sys.stderr)
        # The window record goes before the lease stops: only a busy
        # lease records a window.
        client.opened(lease["id"], opened_at=0)
        client.state(lease["id"], STOPPED)
        raise


# ----- taking a lane down --------------------------------------------------

# The states a lane may be in when it is taken down: it is waiting for
# an instruction, or its window is gone.
FINISHABLE = ("idle", STOPPED)


def tree_name(path: Path) -> str:
    """The builder's name for a worktree.

    The name `lib/common.sh`'s tree_name gives, so the tree the builder
    holds is the tree this asks to prune.
    """
    name = re.sub(r"[^A-Za-z0-9_]", "_", os.path.basename(str(path)))
    name = re.sub(r"_+", "_", name)
    return name[:-1] if name.endswith("_") else name


def worktree_status(agent: Agent, worktree: Path) -> str:
    """What the worktree has changed."""
    code, out, err = agent.run(["git", "-C", str(worktree), "status",
                                 "--porcelain"])
    if code != 0:
        raise Refusal("worktree",
                      f"{worktree} is not a worktree any more: "
                      f"{CommandError(['git', 'status'], code, err).detail()}; "
                      f"release the lease instead")
    return out


def worktree_head(agent: Agent, worktree: Path) -> str:
    """The commit the worktree is at."""
    code, out, err = agent.run(["git", "-C", str(worktree), "rev-parse",
                                "HEAD"])
    if code != 0:
        raise Refusal("worktree",
                      f"{worktree} has no HEAD: "
                      f"{CommandError(['git', 'rev-parse'], code, err).detail()}")
    return out.strip()


def worktree_branch(agent: Agent, worktree: Path) -> str:
    """The branch the worktree is on, or empty when it cannot be read.

    Empty is also what a detached HEAD answers, so the recorded branch
    stays the first choice either way.
    """
    code, out, _ = agent.run(["git", "-C", str(worktree), "branch",
                              "--show-current"])
    if code != 0:
        return ""
    return out.strip()


def remote_head(agent: Agent, clone: Path, branch: str) -> str:
    """The commit the remote branch is at, or empty when it is gone."""
    code, out, err = agent.run(["git", "-C", str(clone), "ls-remote", "origin",
                                f"refs/heads/{branch}"])
    if code != 0:
        raise StepFailure("git", CommandError(["git", "ls-remote"], code,
                                              err).detail())
    words = out.split()
    return words[0] if words else ""


def base_commit(agent: Agent, clone: Path, base: str) -> str:
    """The commit the lease's base names, resolved in the clone.

    Empty when the clone cannot name it: a base nobody can resolve
    proves nothing about what the lane holds.
    """
    code, out, _ = agent.run(["git", "-C", str(clone), "rev-parse", "--verify",
                              "--quiet", f"{base}^{{commit}}"])
    if code != 0:
        return ""
    return out.strip()


def commits_beyond(agent: Agent, worktree: Path, base: str,
                   branch: str) -> int | None:
    """How many commits the base lacks, across the head and the branch.

    The branch counts too: the cleanup deletes it, and a lane can
    commit on it and leave its head elsewhere. None when either cannot
    be read.
    """
    code, out, _ = agent.run(["git", "-C", str(worktree), "rev-list",
                               "--count", "HEAD", f"refs/heads/{branch}",
                               "--not", base])
    if code != 0:
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def carries_nothing(agent: Agent, lease: dict) -> bool:
    """Whether the lane holds nothing that can be lost.

    A clean worktree, a head and a branch with no commit the base
    lacks, and no branch of its own on the remote. Changes in the
    worktree refuse the finish.
    """
    clone = Path(lease["clone"])
    worktree = Path(lease["worktree"])
    base = base_commit(agent, clone, lease["base"])
    if not base:
        return False
    beyond = commits_beyond(agent, worktree, base, lease["branch"])
    if beyond is None or beyond:
        return False
    if remote_head(agent, clone, lease["branch"]):
        return False
    status = worktree_status(agent, worktree)
    if status.strip():
        raise Refusal("worktree", f"{worktree} is dirty:\n{status.strip()}")
    return True


def check_finishable(lease: dict) -> None:
    """Refuse unless the lane is idle or stopped.

    A lane that is still working is never taken down: it may be about
    to hold something.
    """
    if lease["state"] not in FINISHABLE:
        raise Refusal("state", f"lease {lease['id']} is {lease['state']}; "
                                f"only an idle or a stopped lane can be "
                                f"taken down")


def check_finished(agent: Agent, lease: dict, pr: PullRequest,
                   abandon: bool, branch: str) -> Path:
    """Refuse unless the lane can be taken down.

    Everything that can refuse is asked before anything is removed.
    """
    if abandon:
        if pr.state != CLOSED:
            raise Refusal("pr", f"pull request {pr.number} is {pr.state}, not "
                                f"CLOSED; a merged pull request is finished "
                                f"with `lane finish`")
    elif pr.state != MERGED:
        hint = ("; a closed pull request is taken down with `lane finish "
                "--abandon`" if pr.state == CLOSED else "")
        raise Refusal("pr", f"pull request {pr.number} is {pr.state}, not "
                            f"MERGED{hint}")
    check_finishable(lease)
    worktree = Path(lease["worktree"])
    status = worktree_status(agent, worktree)
    if status.strip():
        raise Refusal("worktree", f"{worktree} is dirty:\n{status.strip()}")
    head = worktree_head(agent, worktree)
    if abandon:
        remote = remote_head(agent, Path(lease["clone"]), branch)
        if not remote:
            raise Refusal("head", f"the remote branch {branch} is "
                                  f"gone, so there is no head to match")
        if head != remote:
            raise Refusal("head", f"the worktree is at {head} and the remote "
                                  f"branch {branch} at {remote}")
    else:
        if not pr.head:
            raise Refusal("head", f"pull request {pr.number} records no head")
        if head != pr.head:
            raise Refusal("head", f"the worktree is at {head} and pull request "
                                  f"{pr.number}'s head is {pr.head}")
    return worktree


def take_down(client: KeeperClient, agent: Agent, lease: dict,
              worktree: Path, pr: PullRequest | None = None,
              outcome: str = OUTCOME_RELEASED,
              branch: str | None = None) -> list[dict]:
    """The steps, in order, stopping at the first one that fails. Each step
    says what it did, so a failure leaves the account of what already
    went.

    The window goes first, then the processes it left running.

    `outcome` says how the lane ended, and is written with the ending:
    a finished lane is history, and what it was is a fact.

    The requests the release promoted are returned: the unit they wait
    for is free now.
    """
    clone = Path(lease["clone"])
    # The branch the pull request hangs off, not the recorded name: an
    # implementer can have renamed it, and `-D` on the recorded name
    # then fails after the worktree is already gone.
    branch = branch or lease["branch"]
    if window_exists(agent, lease):
        code, _, err = agent.run(["lane-agent", "tmux", "kill-window", "-t",
                                   window_target(lease)])
        if code != 0:
            raise StepFailure("window", CommandError(["tmux", "kill-window"],
                                                      code, err).detail())
        print(f"closed window {window_target(lease)}")
    for line in stop_lane_processes(agent, worktree):
        print(line)
    code, _, err = agent.run(["git", "-C", str(clone), "worktree", "remove",
                               str(worktree)])
    if code != 0:
        raise StepFailure("worktree", CommandError(["git", "worktree",
                                                     "remove"], code,
                                                    err).detail())
    print(f"removed worktree {worktree}")
    code, _, err = agent.run(["git", "-C", str(clone), "branch", "-D", branch])
    if code != 0:
        raise StepFailure("branch", CommandError(["git", "branch", "-D"], code,
                                                  err).detail())
    print(f"deleted branch {branch}")
    if not remote_head(agent, clone, branch):
        # The remote branch is gone, so this tracking ref is stale. Only
        # this one: a prune that dropped every stale ref in the clone
        # would take other lanes' work with it.
        code, _, err = agent.run(["git", "-C", str(clone), "update-ref", "-d",
                                   f"refs/remotes/origin/{branch}"])
        if code != 0:
            raise StepFailure("branch", CommandError(["git", "update-ref",
                                                      "-d"], code, err).detail())
        print(f"deleted refs/remotes/origin/{branch}")
    tree = tree_name(worktree)
    # The prune reads the repository it runs in, so it runs in the
    # clone, on the host that holds it: the worktree is gone by now, and
    # the caller's own directory is whatever the caller happened to be
    # in.
    code, _, err = agent.run(["remote-prune", "--prune", "--tree", tree,
                              str(clone)])
    if code != 0:
        # The lane is gone either way, so a prune that failed is
        # reported and not fatal.
        print(f"WARN caches: "
              f"{CommandError(['remote-prune'], code, err).detail()}",
              file=sys.stderr)
        print(f"the builder caches for {tree} were not pruned")
    else:
        print(f"pruned the builder caches for {tree}")
    promoted = release_lease(client, agent, lease, outcome=outcome,
                             pr=pr.number if pr else None,
                             pr_state=pr.state if pr else None)
    print(f"released lease {lease['id']}")
    return promoted


# ----- the commands ---------------------------------------------------------

def repo_name(repo: str) -> str:
    """The name of a repository, as its worktrees and windows are named."""
    return repo.rsplit("/", 1)[-1] or repo


def cmd_spawn(args: argparse.Namespace) -> int:
    """Start a lane, or queue one for a pool that is full."""
    cfg = load_config()
    profile = cfg.profile(args.profile)
    harness = cfg.harness(args.harness)
    repo = cfg.repo(args.repo)
    session = args.session or os.environ.get("LANE_SESSION")
    if not session:
        raise Refusal("session",
                      "no claiming session: pass --session or set LANE_SESSION")
    # The default branch carries the lease id, so it stays blank until
    # the claim names it.
    branch = args.branch or ""
    base = args.base or "origin/main"
    window = args.window or f"{repo_name(repo.name)}-{args.issue}"
    if args.worktree:
        worktree = Path(args.worktree).expanduser()
    else:
        if cfg.worktree_root is None:
            raise Refusal("worktree_root",
                          f"{cfg.path} does not set worktree_root, and no "
                          "--worktree was given")
        worktree = cfg.worktree_root / f"{repo_name(repo.name)}-{args.issue}"
    # The worktree is compared by its real path: two callers naming the
    # same tree through a symlink are the same tree.
    worktree = Path(os.path.realpath(str(worktree)))

    req = Request(
        repo=repo.name,
        issue=args.issue,
        harness=harness.name,
        profile=profile.name,
        model=profile.model,
        pool=profile.pool,
        cost=profile.cost,
        branch=branch,
        base=base,
        worktree=str(worktree),
        clone=repo.clone,
        tmux_session=cfg.tmux_session,
        window=window,
        session=session,
        harness_session=uuid.uuid4().hex,
        launch=harness.launch,
        harness_model=harness_model(harness, profile),
        brief=args.brief or "",
    )
    client = cfg.client()
    agent = cfg.agent()
    # The leases are read before the claim, so a lane whose window
    # closed is stopped before the pool is counted, and a place
    # something else holds is refused before anything is claimed.
    reconcile(client, agent)
    refuse_taken_places(client, agent, req)
    if req.brief and not os.path.isabs(req.brief):
        # The lane reads the brief where it runs, and the ssh command
        # and the harness read it in different directories.
        raise Refusal("brief",
                      f"the brief {req.brief} is not an absolute path; a "
                      "brief is read on the agent host, so its path has to "
                      "be absolute")
    if req.brief and not path_readable(agent, req.brief):
        # The lane reads the brief where it runs: a path that cannot be
        # read there is refused while its author is still here.
        raise Refusal("brief",
                      f"the brief {req.brief} is not a readable file on "
                      f"{agent.host}")
    if args.queue and profile.cost > cfg.pools[profile.pool]:
        # A request that costs more than the pool holds would wait for
        # a unit the pool cannot give it.
        raise Refusal(
            "pool",
            f"profile {profile.name} costs {profile.cost} and pool "
            f"{profile.pool} holds {cfg.pools[profile.pool]} unit(s); a "
            "request that can never fit is refused")
    if args.queue:
        answer = client.enqueue(enqueue_body(req, cfg.queue_percent))
        if answer.get("status") == "queued":
            print(f"queued {answer['queue']}")
            print(f"position {answer['position']}")
            print(f"pool {req.pool}")
            return 0
    else:
        answer = client.claim(claim_body(req))
    lease_id = int(answer["lease"])
    branch = str(answer["branch"])
    Spawn(client, agent, cfg, replace(req, branch=branch), lease_id).run()
    print(f"lease {lease_id}")
    print(f"target {req.tmux_session}:{req.window}")
    return 0


def claim_body(req: Request) -> dict:
    """What a claim asks the keeper for."""
    return {
        "repo": req.repo,
        "issue": req.issue,
        "harness": req.harness,
        "profile": req.profile,
        "branch": req.branch,
        "base": req.base,
        "worktree": req.worktree,
        "clone": str(req.clone),
        "tmux_session": req.tmux_session,
        "window": req.window,
        "session": req.session,
        "harness_session": req.harness_session,
    }


def enqueue_body(req: Request, percent: int) -> dict:
    """What an enqueue asks the keeper for.

    The brief comes with it, and the percentage of the pool the queue
    holds: the keeper counts the pool, and the settings every lane reads
    say how deep its queue is.
    """
    body = claim_body(req)
    body["brief"] = req.brief
    body["queue_percent"] = percent
    return body


# ----- starting what the queue promoted -------------------------------------

def request_of_lease(lease: dict, cfg: Config) -> Request:
    """A lease, as a spawn asks for it."""
    harness = cfg.harness(lease["harness"])
    return Request(
        repo=lease["repo"],
        issue=int(lease["issue"]),
        harness=lease["harness"],
        profile=lease["profile"],
        model=lease["model"],
        pool=lease["pool"],
        cost=int(lease["cost"]),
        branch=lease["branch"],
        base=lease["base"],
        worktree=lease["worktree"],
        clone=Path(lease["clone"]),
        tmux_session=lease["tmux_session"],
        window=lease["window"],
        session=lease["session"],
        harness_session=lease["harness_session"],
        launch=harness.launch,
        harness_model=(harness_model(harness, cfg.profile(lease["profile"]))
                       if "{model}" in harness.launch else ""),
        brief=lease.get("brief") or "",
    )


def start_lease(client: KeeperClient, agent: Agent, cfg: Config,
                lease: dict) -> None:
    """The spawn steps for a lane that is starting.

    The steps are the ones a spawn runs, and the brief comes with them:
    a lane that cannot read its brief fails the start, and the start is
    undone.
    """
    req = request_of_lease(lease, cfg)
    try:
        # The request waited for a unit, and the places it names may
        # have been taken in the meantime.
        refuse_taken_places(client, agent, req, exclude=int(lease["id"]))
    except Refusal as exc:
        raise StepFailure(exc.key, exc.detail) from exc
    Spawn(client, agent, cfg, req, int(lease["id"])).run()


def undo_lease(client: KeeperClient, lease_id: int) -> None:
    """Take a lease back, if it is still there.

    A start that failed undoes its own lease, and the cleanup undoes it
    again: the unit goes back either way.
    """
    try:
        client.undo(lease_id)
    except Refusal:
        pass


def interrupted_starts(client: KeeperClient) -> list[dict]:
    """The leases whose start was cut short.

    A lease that is busy with no window, and no record of a window
    opening, was taken by a dispatcher that has not come back.
    """
    now = time.time()
    return [lease for lease in client.now()["leases"]
            if lease["state"] == "busy"
            and not lease["window_opened_at"]
            and now - lease["state_since"] > START_TIMEOUT]


def reconcile_start(client: KeeperClient, agent: Agent,
                    lease: dict) -> None:
    """Resolve a start that was cut short.

    A window that is there may belong to somebody else, and the
    recovery never kills a window: such a lease is left alone and
    reported.
    """
    state = window_state_at(agent, lease["tmux_session"], lease["window"])
    if state == UNKNOWN:
        print(f"ERR incomplete: lease {lease['id']} has no record of its "
              f"start and its window {window_target(lease)} could not be "
              f"read; the next dispatch tries again", file=sys.stderr)
        return
    if state == PRESENT:
        print(f"ERR incomplete: lease {lease['id']} has the window "
              f"{window_target(lease)} and no record of its start; if the "
              f"window is the lane's, `lane release {lease['id']}` closes "
              f"it and frees the unit; if it belongs to somebody else, "
              f"rename it (`tmux rename-window -t {window_target(lease)} "
              f"<name>`) and the next dispatch stops the lease",
              file=sys.stderr)
        return
    # A window tmux says is gone means the start never finished: the
    # lease stops and its request says why. The keeper does it in one
    # transaction, so a start that finished in the meantime keeps its
    # lease.
    answer = client.interrupt(int(lease["id"]))
    if not answer.get("stopped"):
        # The start finished while the recovery looked: it recorded
        # its window, and the recovery leaves it alone.
        return


def dispatch(client: KeeperClient, agent: Agent, cfg: Config,
             leases: list[dict] | None = None) -> int:
    """Start the lanes the queue promoted.

    A start that fails frees its unit, and the next request takes it: a
    queue that waits for a dispatcher to come round again is a queue that
    waits.
    """
    started = 0
    # A start that was cut short holds its unit with no window: the
    # dispatcher that began it may never come back.
    for lease in interrupted_starts(client):
        reconcile_start(client, agent, lease)
    pending = list(leases) if leases is not None else client.promote()
    while pending:
        failed = False
        for lease in pending:
            taken = client.take_start(int(lease["id"]))
            if taken is None:
                # Another dispatcher won the lease, so this one starts
                # nothing.
                continue
            try:
                start_lease(client, agent, cfg, taken)
            except StepFailure as exc:
                failed = True
                print(f"ERR start: lease {taken['id']}: {exc.detail}",
                      file=sys.stderr)
                # The request says which step failed, so the author of
                # the brief knows what to fix.
                detail = f"{exc.step}: {exc.detail}"
                if taken.get("queue_id"):
                    # The request and the lease go in one transaction, so
                    # a dispatcher that dies between them leaves no
                    # request pointing at a lease that is gone.
                    client.fail_start(int(taken["queue_id"]), detail,
                                      lease_id=int(taken["id"]))
                else:
                    undo_lease(client, int(taken["id"]))
                continue
            started += 1
            print(f"lease {taken['id']}")
            print(f"target {taken['tmux_session']}:{taken['window']}")
        pending = client.promote() if failed else []
    return started


def cmd_dispatch(args: argparse.Namespace) -> int:
    """Start the requests the queue promoted."""
    cfg = load_config()
    client = cfg.client()
    agent = cfg.agent()
    started = dispatch(client, agent, cfg)
    print(f"started {started}")
    return 0


def cmd_dequeue(args: argparse.Namespace) -> int:
    """Remove a request: one that waits, or one that failed."""
    cfg = load_config()
    client = cfg.client()
    client.dequeue(args.request)
    print(f"removed request {args.request}")
    return 0


def displayed_state(lease: dict, now: float) -> str:
    """The state a lease shows.

    A busy lease whose window was never recorded shows as incomplete:
    the lane never ran, and the recovery has yet to resolve it. The
    record keeps its own state.
    """
    if lease["state"] == "busy" and not lease["window_opened_at"] \
            and now - lease["state_since"] > START_TIMEOUT:
        return INCOMPLETE
    return lease["state"]


def cmd_list(args: argparse.Namespace) -> int:
    """Show the lanes, and the requests waiting for one."""
    cfg = load_config()
    client = cfg.client()
    agent = cfg.agent()
    reconcile(client, agent)
    leases = all_leases(client)
    read_states(client, agent, leases)
    leases = all_leases(client)
    if not args.show_all:
        leases = [lease for lease in leases if lease["state"] != RELEASED]
    now = time.time()
    records = []
    for lease in leases:
        pr = None
        if lease["state"] != RELEASED:
            # A released lease holds no branch and no pull request.
            # Asking again costs a call per finished lane, and the
            # list grows without bound.
            try:
                matched = lease_pr(agent, lease)
                pr = matched[0] if matched else None
            except StepFailure as exc:
                print(f"ERR pr: lease {lease['id']}: {exc.detail}",
                      file=sys.stderr)
        records.append((lease, lease_record(lease, now, pr)))
    live = client.now()
    waiting = list(live.get("queue") or [])
    failed = list(live.get("failed") or [])
    for _, record in records:
        record["state"] = displayed_state(record, now)
    if args.as_json:
        for _, record in records:
            print(json.dumps({"kind": "lease", **record}))
        for record in waiting + failed:
            print(json.dumps(record))
        return 0
    print(f"{'ID':>3}  {'REPO#ISSUE':<28} {'WINDOW':<20} "
          f"{'SESSION':<12} {'STATE':<9} {'PR':>5} {'PRSTATE':<8} AGE")
    for lease, record in records:
        age = int(max(0.0, now - lease["state_since"]))
        label = f"{lease['repo']}#{lease['issue']}"
        number = str(record["pr"]) if record["pr"] else "-"
        state = record["pr_state"] or "-"
        print(f"{lease['id']:>3}  {label:<28} {lease['window']:<20} "
              f"{lease['session']:<12} {record['state']:<9} {number:>5} "
              f"{state:<8} {age}s")
    if waiting:
        print()
        print(f"{'POS':>3}  {'POOL':<10} {'REPO#ISSUE':<28} {'SESSION':<12} "
              "AGE")
        for record in waiting:
            label = f"{record['repo']}#{record['issue']}"
            age = human_age(now - record["created_at"])
            print(f"{record['position']:>3}  {record['pool']:<10} "
                  f"{label:<28} {record['session']:<12} {age}")
    if failed:
        print()
        print(f"{'ID':>3}  {'POOL':<10} {'REPO#ISSUE':<28} {'SESSION':<12} "
              "AGE  DETAIL")
        for record in failed:
            label = f"{record['repo']}#{record['issue']}"
            age = human_age(now - record["created_at"])
            print(f"{record['id']:>3}  {record['pool']:<10} {label:<28} "
                  f"{record['session']:<12} {age}  {record['detail']}")
    return 0


def lease_record(lease: dict, now: float,
                 pr: PullRequest | None) -> dict:
    """One lease, as it is recorded."""
    record = dict(lease)
    record["state_age_seconds"] = int(max(0.0, now - lease["state_since"]))
    record["pr"] = pr.number if pr else lease["pr"]
    record["pr_state"] = pr.state if pr else lease["pr_state"]
    stats = record.get("stats")
    if isinstance(stats, str) and stats:
        # The reporter sends one JSON object; the record stores it as it
        # came, and the API hands it back as the object it is.
        try:
            record["stats"] = json.loads(stats)
        except json.JSONDecodeError:
            record["stats"] = None
    return record


def human_age(seconds: float) -> str:
    """How long, in the units a person reads."""
    seconds = int(max(0.0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def release_lease(client: KeeperClient, agent: Agent, lease: dict,
                   outcome: str | None = None, pr: int | None = None,
                   pr_state: str | None = None) -> list[dict]:
    """End a lease: close its window, mark it released, take the label off.

    The label goes even for a released lease: a label left on one is the
    operator's to clean up, and releasing again is how they ask.

    `outcome` says how the lane ended, and is written with the ending.
    A pull request is written when it is known. Releasing a lease that
    is already released writes nothing: its ending happened once.

    The requests the release promoted are returned: their unit is free,
    and they start within seconds.
    """
    promoted: list[dict] = []
    if lease["state"] != RELEASED:
        if window_exists(agent, lease):
            code, _, err = agent.run(
                ["lane-agent", "tmux", "kill-window", "-t", window_target(lease)],
            )
            if code != 0:
                raise StepFailure("window", CommandError(
                    ["tmux", "kill-window"], code, err).detail())
        answer = client.end(lease["id"], outcome or OUTCOME_RELEASED, pr,
                            pr_state)
        promoted = list(answer.get("promoted") or [])
    code, _, err = run(
        ["gh", "issue", "edit", str(lease["issue"]), "--repo",
         lease["repo"], "--remove-label", LABEL],
    )
    if code != 0:
        raise StepFailure("label", CommandError(
            ["gh", "issue", "edit"], code, err).detail())
    return promoted


def cmd_resume(args: argparse.Namespace) -> int:
    """Bring a stopped lane back."""
    cfg = load_config()
    client = cfg.client()
    agent = cfg.agent()
    lease = client.lease(args.lease)
    if lease is None:
        raise Refusal("lease", f"no lease {args.lease}")
    profile = cfg.profile(lease["profile"])
    harness = cfg.harness(lease["harness"])
    resume_lane(client, agent, cfg, lease, profile, harness)
    print(f"lease {args.lease}")
    print(f"target {lease['tmux_session']}:{lease['window']}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Say whether a lease is live, or with no lease, list the live ones.

    The check reads the record and nothing else: a launcher asks it
    before it starts, and the answer must not depend on a window.
    """
    cfg = load_config()
    if args.lease is None:
        # Tab-separated, for `remote-prune` to keep the databases of
        # every live lease's worktree.
        for lease in cfg.client().now()["leases"]:
            if lease["state"] != RELEASED:
                print(f"{lease['id']}\t{lease['state']}\t"
                      f"{lease.get('worktree') or ''}")
        return 0
    lease = cfg.client().lease(args.lease)
    if lease is None:
        raise Refusal("lease", f"lease {args.lease} is missing")
    if lease["state"] == RELEASED:
        raise Refusal("lease", f"lease {args.lease} is released")
    print(f"lease {args.lease} is {lease['state']}")
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    """End a lease."""
    cfg = load_config()
    client = cfg.client()
    agent = cfg.agent()
    reconcile(client, agent)
    lease = client.lease(args.lease)
    if lease is None:
        raise Refusal("lease", f"no lease {args.lease}")
    promoted = release_lease(client, agent, lease, outcome=OUTCOME_RELEASED)
    # The unit the request was waiting for is free: it starts now.
    dispatch(client, agent, cfg, promoted)
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    """Take a finished lane down."""
    if args.lease is not None and args.merged:
        raise Refusal("usage", f"lease {args.lease} and --merged cannot be "
                               "combined: give one or the other")
    if args.abandon and args.merged:
        raise Refusal("usage", "--abandon and --merged cannot be combined")
    cfg = load_config()
    client = cfg.client()
    agent = cfg.agent()
    reconcile(client, agent)
    read_states(client, agent, all_leases(client))
    if args.merged:
        return finish_merged(client, agent, cfg, all_sessions=args.all_sessions)
    if args.lease is None:
        raise Refusal("usage", "which lease? give a lease number, or "
                               "--merged for the caller's merged lanes")
    lease = client.lease(args.lease)
    if lease is None:
        raise Refusal("lease", f"no lease {args.lease}")
    matched = lease_pr(agent, lease)
    pr, branch = matched if matched else (None, lease["branch"])
    if not args.abandon and (pr is None or pr.state == OPEN):
        # A lane that holds nothing comes down whatever it matched; one
        # that holds something is refused below.
        check_finishable(lease)
        if carries_nothing(agent, lease):
            # The branch that goes is the lane's own, not the one the
            # pull request hangs off.
            promoted = take_down(client, agent, lease,
                                 Path(lease["worktree"]), pr, OUTCOME_RELEASED,
                                 lease["branch"])
            dispatch(client, agent, cfg, promoted)
            return 0
    if matched is None:
        raise Refusal("pr", f"no pull request for branch {lease['branch']}")
    worktree = check_finished(agent, lease, pr, args.abandon, branch)
    outcome = OUTCOME_ABANDONED if args.abandon else OUTCOME_MERGED
    promoted = take_down(client, agent, lease, worktree, pr, outcome,
                         branch)
    dispatch(client, agent, cfg, promoted)
    return 0


def finish_merged(client: KeeperClient, agent: Agent, cfg: Config,
                  all_sessions: bool = False) -> int:
    """Take down the merged lanes this session -- or every session's.

    Each lane stands on its own: one that refuses is reported, and the
    rest still go.
    """
    if not all_sessions:
        # A sweep is shared infrastructure: it must not take down another
        # coordinator's lanes without that coordinator being asked.
        session = os.environ.get("LANE_SESSION")
        if not session:
            raise Refusal("session", "the --merged sweep is every session's "
                                     "lanes: set LANE_SESSION to claim only "
                                     "yours, or pass --all-sessions")
    failures = 0
    promoted: list[dict] = []
    for lease in client.now()["leases"]:
        if not all_sessions and lease["session"] != session:
            continue
        try:
            matched = lease_pr(agent, lease)
            if matched is None:
                continue
            pr, branch = matched
            if pr.state != MERGED:
                continue
            worktree = check_finished(agent, lease, pr, False, branch)
            promoted.extend(take_down(client, agent, lease, worktree, pr,
                                      OUTCOME_MERGED, branch))
        except (Refusal, StepFailure) as exc:
            failures += 1
            print(f"ERR lease {lease['id']}: {exc.detail}", file=sys.stderr)
    dispatch(client, agent, cfg, promoted)
    return 1 if failures else 0


# ----- the progress a lane has made ----------------------------------------

# Where the pi harness keeps its session logs, keyed by the worktree's
# own path. The reporter runs on the agent host, so the logs are local
# files, and reading them costs no model tokens.
SESSIONS_DIR = "~/pi-lane/config/sessions"

# Where Claude Code keeps its session logs: `CLAUDE_CONFIG_DIR/projects`
# of the Claude lane's launcher.
CLAUDE_SESSIONS_DIR = "~/claude-lane/config/projects"

# Where the reporter keeps its place in each session log, and the
# counts it has already made: one JSON file per log. The reporter is a
# systemd oneshot, so an in-process cache starts empty on every tick.


def session_log_dir(worktree: str, root: str | None = None) -> Path:
    """The directory a worktree's pi sessions are filed under.

    The pi harness names it after the working directory: the slashes
    become dashes and the name is wrapped in two.
    """
    stripped = re.sub(r"^[/\\]", "", worktree)
    return Path(os.path.expanduser(root or SESSIONS_DIR)).expanduser() / (
        "--" + re.sub(r"[/\\:]", "-", stripped) + "--")


def claude_session_log(worktree: str, session: str,
                       root: str | None = None) -> Path | None:
    """The log a Claude lane writes, or None until the file exists.

    The directory is the worktree with every non-alphanumeric turned
    into a dash; the file is the session id as a dashed UUID.
    """
    if not re.fullmatch(r"[0-9a-f]{32}", session):
        return None
    dashed = "-".join((session[:8], session[8:12], session[12:16],
                       session[16:20], session[20:]))
    log = (Path(os.path.expanduser(root or CLAUDE_SESSIONS_DIR))
           / re.sub(r"[^A-Za-z0-9]", "-", worktree) / f"{dashed}.jsonl")
    return log if log.is_file() else None


def newest_session_log(worktree: str,
                       root: str | None = None) -> Path | None:
    """The session log a lane is writing now, or None when the
    directory holds none.

    The newest file is the lane's: an earlier one belongs to a session
    the lane left.
    """
    try:
        logs = sorted(session_log_dir(worktree, root).glob("*.jsonl"),
                      key=lambda path: path.stat().st_mtime)
    except OSError:
        return None
    return logs[-1] if logs else None


def _epoch(stamp: object) -> float | None:
    """A log record's timestamp, as epoch seconds."""
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")
                                      ).timestamp()
    except ValueError:
        return None


def report_state_dir() -> Path:
    """Where the reporter keeps what only it knows between runs."""
    base = os.path.expanduser(os.environ.get("XDG_STATE_HOME")
                              or "~/.local/state")
    return Path(base).expanduser() / "agent-tools" / "lane-report"


def _cursor_path(log: Path) -> Path:
    """The file that holds the reporter's place in one session log.

    The name is the log's own path, hashed: two lanes in two worktrees
    never share a cursor, and a path cannot be a file name.
    """
    digest = hashlib.sha256(str(log).encode("utf-8")).hexdigest()[:16]
    return report_state_dir() / f"{digest}.json"


def _read_cursor(path: Path) -> dict:
    """The cursor a log carries, or nothing when it holds none."""
    try:
        cursor = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return cursor if isinstance(cursor, dict) else {}


def _write_cursor(path: Path, cursor: dict) -> None:
    """Write a cursor, so the next run starts where this one stopped.

    The write lands as a rename: a run that dies between the two keeps
    the cursor it had, whole.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(cursor), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass  # a cursor that cannot be written costs a reread, not a report


def number(source: dict, key: str) -> int:
    value = source.get(key)
    return value if isinstance(value, int) \
        and not isinstance(value, bool) else 0


def _add_total(counts: dict, input_: int, output: int, read: int) -> None:
    """Add one response's usage to the running total. `usage` stays the
    last response's, which context fill reads."""
    total = counts.setdefault("total", {})
    for key, value in (("input", input_), ("output", output),
                       ("cache_read", read)):
        total[key] = total.get(key, 0) + value


def pi_assistant(record: object) -> dict | None:
    """The assistant message a Pi log record carries, or None."""
    if not isinstance(record, dict) or record.get("type") != "message":
        return None
    message = record.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    return message


def claude_assistant(record: object) -> dict | None:
    """The assistant message a Claude Code log record carries, or None."""
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return None
    message = record.get("message")
    return message if isinstance(message, dict) else None


def tool_parts(message: dict, kind: str) -> list[dict]:
    """A message's tool calls: Pi's are `toolCall` parts, Claude's
    `tool_use`."""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [part for part in content
            if isinstance(part, dict) and part.get("type") == kind]


def claude_usage(usage: dict) -> dict:
    """Claude's usage in Pi's keys; a cache write is input."""
    fresh = number(usage, "input_tokens")
    created = number(usage, "cache_creation_input_tokens")
    read = number(usage, "cache_read_input_tokens")
    output = number(usage, "output_tokens")
    return {"input": fresh + created, "output": output, "cacheRead": read,
            "totalTokens": fresh + created + read + output}


def _count_log(path: Path, offset: int, counts: dict) -> int:
    """Read a session log from `offset` on, adding to the counts, and
    say where the complete lines end. A last line without its newline
    awaits the next run, and an unreadable line is skipped.
    """
    counts.setdefault("total", {})
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            for raw in handle:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                try:
                    record = json.loads(raw)
                except ValueError:
                    # Malformed JSON and an undecodable byte land here
                    # alike; both are skipped, offset already past them.
                    continue
                message = pi_assistant(record)
                if message is None:
                    continue
                counts["turns"] = counts.get("turns", 0) + 1
                stamp = _epoch(record.get("timestamp"))
                for part in tool_parts(message, "toolCall"):
                    name = str(part.get("name") or "?")
                    calls = counts.setdefault("tool_calls", {})
                    calls[name] = calls.get(name, 0) + 1
                    counts["last_tool"] = name
                    counts["last_tool_at"] = stamp
                usage = message.get("usage")
                if isinstance(usage, dict):
                    counts["usage"] = usage
                    _add_total(counts, number(usage, "input"),
                               number(usage, "output"),
                               number(usage, "cacheRead"))
    except OSError:
        return offset
    return offset


def _count_claude_log(path: Path, offset: int, counts: dict) -> int:
    """`_count_log` for Claude Code, which repeats one response's id and
    usage on each of its records. The last id rides in the counts, so a
    response split across two runs is one turn, and its usage adds once.
    """
    counts.setdefault("total", {})
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            for raw in handle:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                message = claude_assistant(record)
                if message is None:
                    continue
                response = message.get("id")
                first_record = not isinstance(response, str) \
                    or response != counts.get("last_message_id")
                if first_record:
                    counts["turns"] = counts.get("turns", 0) + 1
                if isinstance(response, str):
                    counts["last_message_id"] = response
                stamp = _epoch(record.get("timestamp"))
                for part in tool_parts(message, "tool_use"):
                    name = str(part.get("name") or "?")
                    calls = counts.setdefault("tool_calls", {})
                    calls[name] = calls.get(name, 0) + 1
                    counts["last_tool"] = name
                    counts["last_tool_at"] = stamp
                usage = message.get("usage")
                if isinstance(usage, dict):
                    counts["usage"] = claude_usage(usage)
                    if first_record:
                        _add_total(counts, counts["usage"]["input"],
                                   counts["usage"]["output"],
                                   counts["usage"]["cacheRead"])
    except OSError:
        return offset
    return offset


def log_progress(path: Path | None, context_window: int,
                 moment: float, count=_count_log) -> dict:
    """What the session log says about a lane, and how full its
    context is. The counts are cumulative, kept in a cursor between
    runs, because the reporter starts empty. A log shorter than the
    offset was replaced. `count` reads the harness's log format.
    """
    stats = {"turns": None, "tool_calls": None, "last_tool": None,
             "last_tool_age": None, "tokens": None, "context_fill": None}
    if path is None:
        return stats
    try:
        size = path.stat().st_size
    except OSError:
        return stats
    cursor_path = _cursor_path(path)
    cursor = _read_cursor(cursor_path)
    offset = cursor.get("offset")
    if not isinstance(offset, int) or offset < 0 or offset > size:
        # A log that stops short of the offset was replaced.
        cursor = {}
        offset = 0
    if not isinstance(cursor.get("total"), dict):
        # A cursor written before the running total was kept would give
        # a partial one; recounting from the start gives a whole one.
        cursor = {}
        offset = 0
    counts = {key: value for key, value in cursor.items() if key != "offset"}
    offset = count(path, offset, counts)
    _write_cursor(cursor_path, {"offset": offset, **counts})
    stats["turns"] = counts.get("turns")
    calls = counts.get("tool_calls")
    stats["tool_calls"] = calls if isinstance(calls, dict) else None
    last_tool = counts.get("last_tool")
    stats["last_tool"] = last_tool if isinstance(last_tool, str) else None
    last_tool_at = counts.get("last_tool_at")
    if isinstance(last_tool_at, (int, float)):
        stats["last_tool_age"] = int(max(0.0, moment - last_tool_at))
    usage = counts.get("usage")
    if isinstance(usage, dict):
        spent = counts["total"]

        def _tokens(key: str) -> int:
            value = spent.get(key)
            return value if isinstance(value, int) else 0
        stats["tokens"] = {"input": _tokens("input"),
                           "output": _tokens("output"),
                           "cache_read": _tokens("cache_read")}
        total = usage.get("totalTokens")
        if isinstance(total, int) and context_window > 0:
            # Computed apart from the cursor: a profile without a
            # window still shows the rest.
            stats["context_fill"] = int(100 * total / context_window)
    return stats


def git_progress(runner: Local, worktree: str, base_sha: str,
                 moment: float) -> dict:
    """What the worktree says about a lane's git progress. A missing
    worktree or an unrecorded base leaves its stat empty, and the
    report still lands.
    """
    stats = {"commits": None, "files": None, "inserted": None,
             "deleted": None, "last_commit_age": None}

    def _git(*args: str) -> str | None:
        code, out, _ = runner.run(["git", "-C", worktree, *args])
        return out.strip() if code == 0 else None

    if base_sha:
        count = _git("rev-list", "--count", f"{base_sha}..HEAD")
        if count is not None and count.isdigit():
            stats["commits"] = int(count)
    stamp = _git("log", "-1", "--format=%ct")
    if stamp is not None and stamp.isdigit():
        stats["last_commit_age"] = int(max(0.0, moment - int(stamp)))
    if base_sha:
        shortstat = _git("diff", "--shortstat", base_sha)
        if shortstat is not None:
            for key, pattern in (("files", r"(\d+) files? changed"),
                                 ("inserted", r"(\d+) insertions?\(\+\)"),
                                 ("deleted", r"(\d+) deletions?\(-\)")):
                found = re.search(pattern, shortstat)
                if found:
                    stats[key] = int(found.group(1))
    return stats


def pr_checks(repo: str, number: int) -> dict | None:
    """How the pull request's checks stand: passing, failing, skipped,
    pending. A `CheckRun` answers by status and conclusion, a
    `StatusContext` by state, and a skip is its own bucket. None says
    the forge answered nothing the report can use.
    """
    code, out, _ = run(["gh", "pr", "view", str(number), "-R", repo,
                        "--json", "statusCheckRollup"])
    if code != 0:
        return None
    try:
        record = json.loads(out or "{}")
    except json.JSONDecodeError:
        return None
    rollup = record.get("statusCheckRollup") if isinstance(record, dict) \
        else None
    if not isinstance(rollup, list):
        return None
    counts = {"pass": 0, "fail": 0, "skipped": 0, "pending": 0}
    for item in rollup:
        if not isinstance(item, dict):
            continue
        if "state" in item and "status" not in item:
            # A StatusContext: the state is the whole result.
            state = str(item.get("state") or "")
            key = {"SUCCESS": "pass", "PENDING": "pending",
                   "EXPECTED": "pending", "FAILURE": "fail",
                   "ERROR": "fail"}.get(state, "pending")
        else:
            # A CheckRun: not completed is pending; a completed one's
            # conclusion says what it said, and a skip is apart.
            if str(item.get("status") or "") != "COMPLETED":
                key = "pending"
            else:
                conclusion = str(item.get("conclusion") or "")
                key = {"SUCCESS": "pass", "NEUTRAL": "skipped",
                       "SKIPPED": "skipped"}.get(conclusion, "fail")
        counts[key] += 1
    return counts


def lease_progress(runner: Local, lease: dict, cfg: Config,
                   pr_number: int | None, moment: float) -> dict | None:
    """One lane's progress, from the git, the log and the pull request.
    Each source is read on its own, and a missing one leaves its part
    empty. Only the pi and claude harnesses write a session log the reader knows.
    """
    stats: dict = {}
    stats.update(git_progress(runner, str(lease.get("worktree") or ""),
                              str(lease.get("base_sha") or ""), moment))
    harness = lease.get("harness")
    worktree = str(lease.get("worktree") or "")
    if harness in ("pi", "claude"):
        try:
            window = cfg.profile(str(lease.get("profile") or "")).context_window
        except Refusal:
            window = 0
        if harness == "pi":
            stats.update(log_progress(
                newest_session_log(worktree, cfg.pi_sessions), window,
                moment))
        else:
            stats.update(log_progress(
                claude_session_log(
                    worktree, str(lease.get("harness_session") or ""),
                    cfg.claude_sessions),
                window, moment, _count_claude_log))
    else:
        stats.update({"turns": None, "tool_calls": None, "last_tool": None,
                      "last_tool_age": None, "tokens": None,
                      "context_fill": None})
    checks = None
    if pr_number is not None:
        try:
            checks = pr_checks(str(lease.get("repo") or ""), pr_number)
        except OSError:
            checks = None
    stats["checks"] = checks
    return stats


# ----- the quota a provider puts on a pool ---------------------------------

# A hosted pool has a second cap besides its own size: the provider's
# plan. When a plan window runs out every lane on that provider fails
# mid-round, and a bar reading "2 of 4" says nothing about it.

# How often the reporter asks. The windows run for hours, and a plan
# that ran out stays out.
QUOTA_FETCH_SECONDS = 300.0

# How long a provider has to answer, the whole request counted: a
# per-operation timeout lets a drip of a byte every nine seconds run on.
QUOTA_TIMEOUT = 10.0

# How much of an answer is read. The real answers are a few hundred
# bytes, and a provider that sends 64 MiB of them is answering something
# else.
QUOTA_MAX_BYTES = 1024 * 1024

# The latest reset the keeper takes, in the milliseconds the providers
# count in. Checked here too: a row the keeper refuses costs every other
# pool in the post, and a wild time is one pool's bad answer.
QUOTA_TIME_MAX_MS = 4_102_444_800_000.0

# The same bound in the seconds a row carries.
QUOTA_TIME_MAX = QUOTA_TIME_MAX_MS / 1000.0

# The bytes taken per read of an answer.
QUOTA_READ_BYTES = 65536

# The endpoints, each with the environment's override beside it, so a
# test can serve the shape itself.
QUOTA_URLS = {
    "zai": ("https://api.z.ai/api/monitor/usage/quota/limit",
            "LANE_QUOTA_ZAI_URL"),
    "minimax": ("https://api.minimax.io/v1/token_plan/remains",
                "LANE_QUOTA_MINIMAX_URL"),
    "claude": ("https://api.anthropic.com/api/oauth/usage",
               "LANE_QUOTA_CLAUDE_URL"),
}

# The beta Anthropic's own client sends beside an OAuth token. The
# endpoint is undocumented, and this is what its own client asks with.
CLAUDE_BETA = "oauth-2025-04-20"

# The table Claude Code keeps its login in, and the key it holds there.
CLAUDE_OAUTH = "claudeAiOauth"

# The windows a plan is measured over.
WINDOW_SHORT = "5h"
WINDOW_WEEK = "week"

# z.AI names its windows by a `(unit, number)` pair and documents
# neither. A pair off this table is an unknown window: `nextResetTime`
# marks when a window rolls over, and only the pair says how long it is.
ZAI_WINDOWS = {(3, 5): WINDOW_SHORT, (6, 1): WINDOW_WEEK}

# The MiniMax entry the text models' quota is reported under: the plan's
# own total. The per-model entries ride beside it.
MINIMAX_GENERAL = "general"

# What a row carries when the fetch gave no number. Each key names what
# to change: the row goes to the keeper and onto a page, so it stays a
# key.
QUOTA_NO_ENV_FILE = "no_env_file"
QUOTA_NO_KEY = "no_key"
QUOTA_NO_GENERAL = "no_general_entry"
QUOTA_TIMED_OUT = "timeout"
QUOTA_UNREACHABLE = "unreachable"
QUOTA_BAD_RESPONSE = "bad_response"
QUOTA_UNKNOWN_WINDOW = "unknown_window"


def quota_timeout() -> float:
    """How long a provider has to answer."""
    raw = os.environ.get("LANE_QUOTA_TIMEOUT")
    if raw is None:
        return QUOTA_TIMEOUT
    try:
        return max(0.0, float(raw))
    except ValueError:
        return QUOTA_TIMEOUT


def quota_key(quota: Quota) -> str:
    """The plan key, or a refusal naming what is missing.

    The key never reaches the refusal's detail: a refusal is printed.
    """
    if not quota.env_file.is_file():
        raise Refusal(QUOTA_NO_ENV_FILE, f"{quota.env_file} does not exist")
    try:
        values = read_env(quota.env_file)
    except OSError as exc:
        raise Refusal(QUOTA_NO_ENV_FILE, f"{quota.env_file}: {exc}") from exc
    key = values.get(quota.key_var, "").strip()
    if not key:
        raise Refusal(QUOTA_NO_KEY,
                      f"{quota.env_file} sets no {quota.key_var}")
    return key


def quota_authorization(provider: str, key: str) -> str:
    """The header value the provider expects the key in."""
    return key if provider == "zai" else f"Bearer {key}"


def claude_token(quota: Quota) -> str | None:
    """The access token, or None when the login cannot be read.

    A refresh rotates the token and signs Claude Code out, so the file is
    read as it lies and left as it is.
    """
    path = quota.credentials_file
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    oauth = raw.get(CLAUDE_OAUTH) if isinstance(raw, dict) else None
    if not isinstance(oauth, dict):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        return None
    expires = oauth.get("expiresAt")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        return None
    if expires <= time.time() * 1000.0:
        return None
    return token.strip()


# `redirect_request` copies the caller's headers, `Authorization`
# included, to whatever host the redirect names, onto `http://` from
# `https://` as readily as to a peer.
class _DecliningRedirects(urllib.request.HTTPRedirectHandler):
    """An opener that reads a 3xx as the answer, so the plan key makes
    one trip and the row reads `http_302`.
    """

    def redirect_request(self, *args, **kwargs):
        return None


QUOTA_OPENER = urllib.request.build_opener(_DecliningRedirects)


def _promised(answer) -> int:
    """How many bytes the answer says it has, or 0 for no promise."""
    headers = getattr(answer, "headers", None)
    raw = headers.get("Content-Length") if headers is not None else None
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _read_answer(answer, deadline: float) -> tuple[str | None, str | None]:
    """The body of an answer, read in chunks, or the error key.

    The deadline covers the whole read: one read is one socket operation,
    and a drip of a byte never trips it.
    """
    # `read1` returns what has arrived; `read(n)` waits for n bytes, and
    # a drip would keep this loop asleep between the arrivals.
    take = getattr(answer, "read1", None) or answer.read
    chunks: list[bytes] = []
    promised = _promised(answer)
    size = 0
    while True:
        if time.monotonic() >= deadline:
            return None, QUOTA_TIMED_OUT
        try:
            part = take(QUOTA_READ_BYTES)
        except TimeoutError:
            return None, QUOTA_TIMED_OUT
        if not part:
            if size < promised:
                return None, QUOTA_BAD_RESPONSE
            break
        size += len(part)
        if size > QUOTA_MAX_BYTES:
            return None, QUOTA_BAD_RESPONSE
        chunks.append(part)
    return b"".join(chunks).decode("utf-8", "replace"), None


def _quota_answer(url: str, authorization: str, timeout: float,
                  headers: dict[str, str] | None = None
                  ) -> tuple[object, str | None]:
    """The provider's JSON, or the error key for why it is missing.

    Only the status of an HTTP error is kept, and the answer is closed
    unread: a body may name the account the key buys.
    """
    request = urllib.request.Request(url)
    request.add_header("Authorization", authorization)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    deadline = time.monotonic() + timeout
    try:
        with QUOTA_OPENER.open(request, timeout=timeout) as answer:
            raw, error = _read_answer(answer, deadline)
    except urllib.error.HTTPError as exc:
        exc.close()
        return None, f"http_{exc.code}"
    except http.client.HTTPException:
        # A short body or a broken status line: the answer arrived and
        # said nothing usable, and only this pool loses the row.
        return None, QUOTA_BAD_RESPONSE
    except urllib.error.URLError as exc:
        return None, (QUOTA_TIMED_OUT
                      if isinstance(exc.reason, TimeoutError)
                      else QUOTA_UNREACHABLE)
    except TimeoutError:
        return None, QUOTA_TIMED_OUT
    except OSError:
        return None, QUOTA_UNREACHABLE
    if error:
        return None, error
    try:
        return json.loads(raw), None
    except ValueError:
        return None, QUOTA_BAD_RESPONSE


def _quota_row(pool: str, window: str, used_percent: float,
               resets_at: float | None, moment: float) -> dict:
    """One window, as the keeper takes it.

    `resets_at` is None for a window that has not started: the page
    draws its percent and no tick.
    """
    return {"pool": pool, "window": window, "used_percent": used_percent,
            "resets_at": resets_at, "fetched_at": moment}


def _quota_failure(pool: str, error: str, moment: float) -> dict:
    """One pool whose fetch gave no number."""
    return {"pool": pool, "error": error, "fetched_at": moment}


def _used_percent(value: object) -> float | None:
    """A percent the page may draw.

    A plan past its cap clamps to 100. A negative value or a non-number
    gives nothing to draw, and `min` answers 100.0 for a NaN.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not isinstance(value, int) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    if value >= 100:
        # Whole numbers are compared as they are: `float()` raises past
        # the largest float, and a plan that far past its cap is full.
        return 100.0
    return float(value)


def _epoch_seconds(value: object) -> float | None:
    """A timestamp both providers send in milliseconds.

    Not finite is no timestamp: `json.loads` reads `Infinity` and `NaN`,
    and a row carrying either is one the page cannot render.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not isinstance(value, int) and not math.isfinite(value):
        return None
    if not 0 <= value <= QUOTA_TIME_MAX_MS:
        return None
    return float(value) / 1000.0


def _zai_pair(entry: object) -> tuple[object, object] | None:
    """The `(unit, number)` pair of one entry, when both halves are whole.

    An unhashable pair would raise out of the lookup, and either way the
    entry names no window.
    """
    if not isinstance(entry, dict):
        return None
    unit, number = entry.get("unit"), entry.get("number")
    if isinstance(unit, bool) or isinstance(number, bool):
        return None
    if not isinstance(unit, int) or not isinstance(number, int):
        return None
    return (unit, number)


def zai_windows(payload: object, pool: str, moment: float) -> list[dict]:
    """The windows z.AI names, normalized."""
    data = payload.get("data") if isinstance(payload, dict) else None
    limits = data.get("limits") if isinstance(data, dict) else None
    if not isinstance(limits, list):
        return [_quota_failure(pool, QUOTA_BAD_RESPONSE, moment)]
    rows = []
    for entry in limits:
        pair = _zai_pair(entry)
        window = ZAI_WINDOWS.get(pair)
        if window is None:
            rows.append(_quota_failure(pool, QUOTA_UNKNOWN_WINDOW, moment))
            continue
        used = _used_percent(entry.get("percentage"))
        if used is None:
            rows.append(_quota_failure(pool, QUOTA_BAD_RESPONSE, moment))
            continue
        if "nextResetTime" not in entry:
            # z.AI leaves the key out of a window it has not started.
            rows.append(_quota_row(pool, window, used, None, moment))
            continue
        resets = _epoch_seconds(entry.get("nextResetTime"))
        if resets is None:
            rows.append(_quota_failure(pool, QUOTA_BAD_RESPONSE, moment))
            continue
        rows.append(_quota_row(pool, window, used, resets, moment))
    return rows


def minimax_windows(payload: object, pool: str,
                    moment: float) -> list[dict]:
    """The plan's two windows, from MiniMax's `general` entry.

    MiniMax reports what is left; the bar shows what is used.
    """
    entries = payload.get("model_remains") if isinstance(payload, dict) \
        else None
    if not isinstance(entries, list):
        return [_quota_failure(pool, QUOTA_BAD_RESPONSE, moment)]
    entry = next((row for row in entries
                  if isinstance(row, dict)
                  and row.get("model_name") == MINIMAX_GENERAL), None)
    if entry is None:
        return [_quota_failure(pool, QUOTA_NO_GENERAL, moment)]
    rows = []
    for window, remaining_key, end_key in (
            (WINDOW_SHORT, "current_interval_remaining_percent", "end_time"),
            (WINDOW_WEEK, "current_weekly_remaining_percent",
             "weekly_end_time")):
        remaining = entry.get(remaining_key)
        used = None
        if not isinstance(remaining, bool) \
                and isinstance(remaining, (int, float)):
            used = _used_percent(100.0 - float(remaining))
        resets = _epoch_seconds(entry.get(end_key))
        if used is None or resets is None:
            rows.append(_quota_failure(pool, QUOTA_BAD_RESPONSE, moment))
            continue
        rows.append(_quota_row(pool, window, used, resets, moment))
    return rows


def _one_row_per_window(rows: list[dict]) -> list[dict]:
    """The rows, each window named once and one error row per pool.

    A second error row for one pool would make the keeper refuse the post
    and cost every other pool its numbers.
    """
    kept, seen = [], set()
    for row in rows:
        mark = row.get("window") or "error"
        if mark in seen:
            continue
        seen.add(mark)
        kept.append(row)
    return kept


# The windows Claude's plan is measured over, and the keys its answer
# names them by.
CLAUDE_WINDOWS = ((WINDOW_SHORT, "five_hour"), (WINDOW_WEEK, "seven_day"))


def _claude_reset(value: object) -> float | None:
    """An ISO time with an offset, as epoch seconds.

    A time with no offset says nothing about when it is, and the keeper
    refuses a time past its own bound.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    seconds = stamp.timestamp()
    if not math.isfinite(seconds) or not 0 <= seconds <= QUOTA_TIME_MAX:
        return None
    return seconds


def claude_windows(payload: object, pool: str, moment: float) -> list[dict]:
    """The windows Claude names, normalized.

    A window the answer leaves out is one the plan has not started. A
    window with no reset time has a percent and no tick; a bad percent
    or time is a bad answer.
    """
    rows = []
    bad = False
    for window, key in CLAUDE_WINDOWS:
        entry = payload.get(key) if isinstance(payload, dict) else None
        if entry is None:
            continue
        if not isinstance(entry, dict):
            bad = True
            continue
        used = _used_percent(entry.get("utilization"))
        if used is None:
            bad = True
            continue
        if "resets_at" not in entry or entry.get("resets_at") is None:
            # A window that has not started carries a percent and no
            # reset time.
            rows.append(_quota_row(pool, window, used, None, moment))
            continue
        resets = _claude_reset(entry.get("resets_at"))
        if resets is None:
            bad = True
            continue
        rows.append(_quota_row(pool, window, used, resets, moment))
    if bad:
        rows.append(_quota_failure(pool, QUOTA_BAD_RESPONSE, moment))
    if not rows:
        return [_quota_failure(pool, QUOTA_BAD_RESPONSE, moment)]
    return rows


# The shape each provider's answer is normalized by.
QUOTA_WINDOWS_BY_PROVIDER = {"zai": zai_windows, "claude": claude_windows,
                             "minimax": minimax_windows}


def _quota_headers(provider: str) -> dict[str, str] | None:
    """The headers a provider wants beside the key."""
    if provider == "claude":
        return {"anthropic-beta": CLAUDE_BETA}
    return None


def fetch_quota(quota: Quota, moment: float) -> list[dict]:
    """One pool's quota rows. Whatever the provider does, a row comes
    back.
    """
    if quota.provider == "claude":
        # No login, no plan: the quota says nothing at all.
        key = claude_token(quota)
        if key is None:
            return []
    else:
        try:
            key = quota_key(quota)
        except Refusal as exc:
            return [_quota_failure(quota.pool, exc.key, moment)]
    url, override = QUOTA_URLS[quota.provider]
    # The asking and the reading of it are under one catch: a body that
    # raises on the way in -- `json.loads` reaches RecursionError on a
    # hundred kilobytes of brackets -- is this pool's bad answer.
    try:
        payload, error = _quota_answer(os.environ.get(override) or url,
                                       quota_authorization(quota.provider,
                                                           key),
                                       quota_timeout(),
                                       _quota_headers(quota.provider))
        if error:
            return [_quota_failure(quota.pool, error, moment)]
        windows = QUOTA_WINDOWS_BY_PROVIDER[quota.provider](payload,
                                                            quota.pool,
                                                            moment)
        return _one_row_per_window(windows)
    except Exception:  # noqa: BLE001 -- one pool's answer costs one pool
        return [_quota_failure(quota.pool, QUOTA_BAD_RESPONSE, moment)]


def quota_state_path() -> Path:
    """The file that says when the providers were last asked."""
    return report_state_dir() / "quota.json"


def quota_fetch_due(moment: float) -> bool:
    """Whether the providers are due to be asked.

    The report runs every minute and a plan's windows are hours wide.
    """
    last = _read_cursor(quota_state_path()).get("fetched_at")
    if isinstance(last, bool) or not isinstance(last, (int, float)):
        return True
    return moment - last >= QUOTA_FETCH_SECONDS


def report_quotas(client: KeeperClient, cfg: Config, moment: float,
                  names: list[str] | None = None) -> None:
    """Ask the providers what their windows show, and tell the keeper.

    The leases are the report's own work: a fetch keeps its failures to
    itself, as a row naming the shape or a line on the error stream.

    The names say which quotas to ask for. A host that holds some of the
    plan keys and not the others posts only the ones it was named for.
    """
    quotas = cfg.quotas
    if names is not None:
        quotas = {name: _named_quota(cfg, name) for name in names}
    if not quotas or not quota_fetch_due(moment):
        return
    # The asking is what the throttle counts, and the asking starts now:
    # a cursor written at the end has the providers asked again a minute
    # later for as long as a fault lasts.
    _write_cursor(quota_state_path(), {"fetched_at": moment})
    try:
        snapshots = [row for quota in quotas.values()
                     for row in fetch_quota(quota, moment)]
        if snapshots:
            client.quota(snapshots)
    except Exception as exc:  # noqa: BLE001 -- a quota never fails a report
        print(f"ERR quota: {type(exc).__name__}", file=sys.stderr)


def _named_quota(cfg: Config, name: str) -> Quota:
    """The quota a name says, or a refusal naming it."""
    quota = cfg.quotas.get(name)
    if quota is None:
        raise Refusal("usage", f"{cfg.path} defines no quota named {name!r}")
    return quota


def cmd_report(args: argparse.Namespace) -> int:
    """Say what the lanes' panes show, and which pull requests they carry.

    The reporter runs on the agent host, where the windows are. Only it
    can see a lane's pull request: the keeper cannot reach the forge.
    The plan keys are on this host too, and the keeper is given the
    numbers, never the keys.

    `--quota` names the quotas the run posts, and the run reads no lane.
    """
    cfg = load_config()
    client = cfg.client()
    names = args.quotas
    if names is not None:
        # The run skips the leases because it runs where no lane's pane
        # is: it posts the plan and reads nothing else.
        report_quotas(client, cfg, time.time(), names)
        return 0
    runner = Local()
    failures = 0
    for lease in client.now()["leases"]:
        if lease["state"] == STARTING or not lease["window_opened_at"]:
            # A spawn holds its lease busy before the window is recorded,
            # and a state posted then makes the spawn's `opened` refuse.
            continue
        try:
            state = pane_state_of(runner, lease)
            # The reporter runs on the agent host, so the same lookup
            # sees the worktree's branch as the finish does.
            matched = lease_pr(runner, lease)
            pr = matched[0] if matched else None
            # A stat that cannot be read is a dash on the dashboard;
            # the lane's state still reaches the keeper.
            try:
                stats = lease_progress(runner, lease, cfg,
                                       pr.number if pr else None, time.time())
            except Exception:
                stats = None
            # A resume that restarted the lane since the read keeps its
            # start: the write lands only on the window that was read.
            post_state(client, lease, state,
                       opened_at=lease["window_opened_at"],
                       pr=pr.number if pr else None,
                       pr_state=pr.state if pr else None,
                       stats=stats)
        except (Refusal, StepFailure) as exc:
            failures += 1
            print(f"ERR lease {lease['id']}: {exc.detail}", file=sys.stderr)
    # The quota is asked last: a provider that takes its time holds the
    # lanes' own states behind nothing.
    report_quotas(client, cfg, time.time())
    return 1 if failures else 0


def pane_state_of(runner: Runner, lease: dict) -> str:
    """What one lane's pane says about it.

    A window that is gone says the lane stopped: the pane has nothing
    left to say.
    """
    if not window_exists_at(runner, lease["tmux_session"], lease["window"]):
        return STOPPED
    captures = [capture_pane(runner, lease)]
    if lease["harness"] == "pi":
        # One capture cannot tell a spinner between frames from an idle
        # lane, so a pi lane is read twice.
        time.sleep(pi_settle())
        captures.append(capture_pane(runner, lease))
    return pane_state(lease["harness"], lease["profile"], lease["model"],
                      captures)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lane",
        description="Own lane state, so two sessions cannot both take a lane.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    spawn = commands.add_parser("spawn", help="start a lane")
    spawn.add_argument("--repo", required=True, help="owner/name")
    spawn.add_argument("--issue", required=True, type=int, help="issue number")
    spawn.add_argument("--harness", required=True, help="harness to run")
    spawn.add_argument("--profile", required=True, help="profile to run it on")
    spawn.add_argument("--branch", default=None,
                       help="branch to cut (default: lane/<issue>-<lease>)")
    spawn.add_argument("--base", default=None,
                       help="ref to cut from (default: origin/main)")
    spawn.add_argument("--worktree", default=None,
                       help="worktree to work in (default: <root>/<repo>-<issue>)")
    spawn.add_argument("--window", default=None,
                       help="window name (default: <repo>-<issue>)")
    spawn.add_argument("--session", default=None,
                       help="the claiming coordinator (default: $LANE_SESSION)")
    spawn.add_argument("--queue", action="store_true",
                       help="wait for a unit when the pool is full")
    spawn.add_argument("--brief", default=None,
                       help="a brief on the agent host, for the lane to read")

    dispatch = commands.add_parser(
        "dispatch", help="start the requests the queue promoted")

    dequeue = commands.add_parser(
        "dequeue", help="remove a request that waits, or one that failed")
    dequeue.add_argument("request", type=int, help="the request number")

    listing = commands.add_parser("list", help="show the lanes")
    listing.add_argument("--json", action="store_true", dest="as_json",
                         help="one JSON object per lease")
    listing.add_argument("--all", action="store_true", dest="show_all",
                         help="show the released lanes too")

    resume = commands.add_parser("resume", help="restart a stopped lane")
    resume.add_argument("lease", type=int, help="the lease number")

    check = commands.add_parser("check", help="say whether a lease is live")
    check.add_argument("lease", type=int, nargs="?",
                       help="the lease number; without one, list the "
                            "live leases")

    release = commands.add_parser("release", help="end a lease")
    release.add_argument("lease", type=int, help="the lease number")

    finish = commands.add_parser("finish", help="take a finished lane down")
    finish.add_argument("lease", type=int, nargs="?", help="the lease number")
    finish.add_argument("--merged", action="store_true",
                        help="take down this session's lanes whose pull "
                             "requests merged")
    finish.add_argument("--all-sessions", action="store_true",
                        help="with --merged, sweep every session's lanes")
    finish.add_argument("--abandon", action="store_true",
                        help="take down a lane whose pull request was closed")

    report = commands.add_parser(
        "report", help="say what the lanes' panes show (on the agent host)")
    report.add_argument("--json", action="store_true", dest="as_json",
                        help="one JSON object per lease")
    report.add_argument("--quota", action="append", dest="quotas",
                        metavar="NAME",
                        help="post only this quota's windows (repeatable)")

    args = parser.parse_args(argv)
    try:
        if args.command == "spawn":
            return cmd_spawn(args)
        if args.command == "dispatch":
            return cmd_dispatch(args)
        if args.command == "dequeue":
            return cmd_dequeue(args)
        if args.command == "list":
            return cmd_list(args)
        if args.command == "resume":
            return cmd_resume(args)
        if args.command == "check":
            return cmd_check(args)
        if args.command == "finish":
            return cmd_finish(args)
        if args.command == "report":
            return cmd_report(args)
        return cmd_release(args)
    except Refusal as exc:
        print(f"ERR {exc.key}: {exc.detail}", file=sys.stderr)
        return 2 if exc.key == "usage" else 1
    except StepFailure as exc:
        print(f"ERR {exc.step}: {exc.detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

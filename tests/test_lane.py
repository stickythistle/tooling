#!/usr/bin/env python3
"""Pin the lane tool: one claim per lane, and a spawn that fails leaves nothing behind.

The tool exists because several coordinator sessions start lanes against
the same account, and nothing recorded which lanes were running. Two
sessions that each believe the last pool unit is free both start a lane,
and the cap is gone. So the claims are the contract: a lease is taken in
one transaction before anything outside the record happens, and a
refusal names the pool or the lease that refused.

The record is the keeper's now: every case here runs the keeper in this
process, on loopback, and the tool against it with the token the
settings name. The side effects happen on the agent host, so they go
over ssh: the stub `ssh` runs the command here, where the stubs for
`tmux`, `gh` and the harness are.

Every case runs the tool against a stub `tmux`, a stub `gh` and a
stub harness, each logging what it was asked to do, so the assertions are
over what the tool actually did. The real `git` cuts the worktrees,
against a throwaway origin: the worktree step is the one the tool cannot
fake its way through.
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import lane  # noqa: E402
import lane_keeper  # noqa: E402

# The repository every case spawns against.
REPO = "stickythistle/tooling"

# The tokens the keeper knows. The settings hold their digests.
TOKENS = {"writer": "writer-token", "reporter": "reporter-token",
          "reader": "reader-token"}


# ----- the world a case runs in ---------------------------------------------

def make_origin(tmp: Path) -> Path:
    """A bare origin with one commit on `main`, and a clone of it.

    The real git cuts the worktrees, so the origin is local and the
    fetch never leaves the machine.
    """
    origin = tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)],
                   check=True)
    seed = tmp / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email",
                    "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"],
                   check=True)
    (seed / "README").write_text("test\n")
    subprocess.run(["git", "-C", str(seed), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "init"],
                   check=True)
    subprocess.run(["git", "-C", str(seed), "remote", "add", "origin",
                    str(origin)], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "main"],
                   check=True)
    clone = tmp / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    return clone


def write_stub_tmux(bin_dir: Path) -> None:
    """A tmux that keeps its windows in a file and their panes in others.

    The server keeps its windows under the socket directory the
    environment names: `$TMUX_TMPDIR/windows` holds the windows that
    exist, one name per line, and `$TMUX_TMPDIR/pane_<window>` holds a
    window's text. A tmux with no socket directory finds no server: it
    would start one of its own, and that one sees no windows, so every
    lane would read as gone.

    Every call is logged to `$STUB_DATA/tmux.log` and to
    `$STUB_DATA/calls.log`, which every stub writes to in one order,
    and the steps that order the spawn are appended to
    `$STUB_DATA/steps.log`.

    Text typed into a window is run, so the harness the tool started is a
    process the test can see.
    """
    body = r'''#!/usr/bin/env bash
printf 'tmux %s\n' "$*" >> "$STUB_DATA/tmux.log"
printf 'tmux %s\n' "$*" >> "$STUB_DATA/calls.log"
cmd="$1"; shift
target=""
prev=""
for arg in "$@"; do
    if [ "$prev" = "-t" ]; then target="$arg"; fi
    prev="$arg"
done
sockets="${TMUX_TMPDIR:-}"
if [ -z "$sockets" ]; then
    echo "tmux: no server running" >&2
    exit 1
fi
case "$cmd" in
new-window)
    if [ -e "$STUB_DATA/fail_new_window" ]; then
        echo "tmux: simulated failure" >&2
        exit 1
    fi
    # The failure that hits one window and not the next: a start that
    # fails takes one request's unit, and the next request starts.
    if [ -e "$STUB_DATA/fail_new_window_once" ]; then
        rm -f "$STUB_DATA/fail_new_window_once"
        echo "tmux: simulated failure" >&2
        exit 1
    fi
    # A test can hold the window open: the lease is claimed by then and
    # the window is not, which is the state a second caller has to read.
    # The hold is for the first window only.
    if [ -f "$STUB_DATA/hold_new_window" ]; then
        rm -f "$STUB_DATA/hold_new_window"
        while [ ! -f "$STUB_DATA/release_new_window" ]; do sleep 0.05; done
    fi
    name=""; dir=""
    while [ $# -gt 0 ]; do
        case "$1" in
            -n) name="$2"; shift 2;;
            -c) dir="$2"; shift 2;;
            *) shift;;
        esac
    done
    if [ -n "$dir" ] && [ ! -d "$dir" ]; then
        echo "tmux: no such directory: $dir" >&2
        exit 1
    fi
    present=missing
    [ -d "$dir" ] && present=present
    printf 'new-window %s worktree=%s\n' "$name" "$present" >> "$STUB_DATA/steps.log"
    mkdir -p "$sockets"
    printf '%s\n' "$name" >> "$sockets/windows"
    # The window gets an id, the way tmux gives one, so a caller can
    # close that window and no other.
    id=$(( $(cat "$sockets/next_id" 2>/dev/null || echo 0) + 1 ))
    printf '%s\n' "$id" > "$sockets/next_id"
    printf '%s %s\n' "$id" "$name" >> "$sockets/ids"
    printf '@%s\n' "$id"
    if [ -f "$STUB_DATA/kill_on_new_window" ]; then
        kill -TERM $PPID
        exit 143
    fi
    ;;
send-keys)
    literal=0; text=""
    while [ $# -gt 0 ]; do
        case "$1" in
            -t) shift 2;;
            -l) literal=1; shift;;
            *) text="$1"; shift;;
        esac
    done
    if [ "$literal" = 1 ]; then
        printf 'launch %s\n' "$text" >> "$STUB_DATA/steps.log"
        # Held with the window open and the start not yet recorded.
        if [ -f "$STUB_DATA/hold_launch" ]; then
            rm -f "$STUB_DATA/hold_launch"
            while [ ! -f "$STUB_DATA/release_launch" ]; do sleep 0.05; done
        fi
        if [ -f "$STUB_DATA/kill_on_launch" ]; then
            kill -TERM $PPID
            exit 143
        fi
        sh -c "$text" >> "$STUB_DATA/pane.log" 2>&1 || true
    else
        printf 'enter %s\n' "$text" >> "$STUB_DATA/steps.log"
    fi
    ;;
list-windows)
    if [ -e "$STUB_DATA/fail_list_windows" ]; then
        # A tmux that fails for a reason of its own: the answer says
        # nothing about the window.
        echo "tmux: simulated failure" >&2
        exit 1
    fi
    if [ -e "$STUB_DATA/no_session" ]; then
        echo "can't find session: 0" >&2
        exit 1
    fi
    if [ -f "$STUB_DATA/hold_list_windows" ]; then
        # A test holds the read: the answer is the list the file held
        # when the read started, and the call waits for the release.
        if [ -f "$sockets/windows" ]; then cat "$sockets/windows"; fi
        rm -f "$STUB_DATA/hold_list_windows"
        while [ ! -f "$STUB_DATA/release_list_windows" ]; do sleep 0.05; done
        exit 0
    fi
    if [ -f "$sockets/windows" ]; then cat "$sockets/windows"; fi
    ;;
capture-pane)
    name="${target#*:}"
    if [ -f "$sockets/pane_$name" ]; then cat "$sockets/pane_$name"; fi
    ;;
kill-window)
    name="${target#*:}"
    if [ "${target#@}" != "$target" ]; then
        # A window id: the name it was given when it opened. An id the
        # stub does not know is a target tmux would refuse.
        name=$(awk -v id="${target#@}" '$1 == id {print $2; exit}' "$sockets/ids" 2>/dev/null)
        if [ -z "$name" ]; then
            echo "can't find window: $target" >&2
            exit 1
        fi
    fi
    if [ -f "$sockets/windows" ]; then
        grep -v -x "$name" "$sockets/windows" > "$sockets/windows.tmp" || true
        mv "$sockets/windows.tmp" "$sockets/windows"
    fi
    if [ -f "$sockets/ids" ]; then
        awk -v n="$name" '$2 != n' "$sockets/ids" > "$sockets/ids.tmp" || true
        mv "$sockets/ids.tmp" "$sockets/ids"
    fi
    printf 'kill-window %s\n' "$name" >> "$STUB_DATA/steps.log"
    ;;
rename-window)
    old="${target#*:}"
    new="${@: -1}"
    if [ -f "$sockets/windows" ]; then
        sed "s|^${old}\$|${new}|" "$sockets/windows" > "$sockets/windows.tmp" || true
        mv "$sockets/windows.tmp" "$sockets/windows"
    fi
    if [ -f "$sockets/ids" ]; then
        awk -v o="$old" -v n="$new" '$2 == o {$2 = n} {print}' "$sockets/ids" > "$sockets/ids.tmp" || true
        mv "$sockets/ids.tmp" "$sockets/ids"
    fi
    printf 'rename-window %s %s\n' "$old" "$new" >> "$STUB_DATA/steps.log"
    ;;
esac
exit 0
'''
    path = bin_dir / "tmux"
    path.write_text(body)
    path.chmod(0o755)


def write_stub_gh(bin_dir: Path) -> None:
    """A gh that answers the label calls and logs them.

    A test asks `issue edit` to fail by creating `$STUB_DATA/fail_issue_edit`.
    `pr list` answers with the pull request the case wrote to
    `$STUB_DATA/pr_<branch>.json`, or with an empty list when it wrote
    none. `pr view` answers the checks the case wrote to
    `$STUB_DATA/pr_view_<number>.json`, or with no checks at all.
    """
    body = r'''#!/usr/bin/env bash
printf 'gh %s\n' "$*" >> "$STUB_DATA/gh.log"
printf 'gh %s\n' "$*" >> "$STUB_DATA/calls.log"
if [ "$1 $2" = "pr list" ]; then
    branch=""
    prev=""
    for arg in "$@"; do
        if [ "$prev" = "--head" ]; then branch="$arg"; fi
        prev="$arg"
    done
    name=$(printf '%s' "$branch" | tr '/' '_')
    if [ -f "$STUB_DATA/pr_$name.json" ]; then
        cat "$STUB_DATA/pr_$name.json"
    else
        printf '[]\n'
    fi
    exit 0
fi
if [ "$1 $2" = "pr view" ]; then
    if [ -f "$STUB_DATA/pr_view_$3.json" ]; then
        cat "$STUB_DATA/pr_view_$3.json"
    else
        printf '{}\n'
    fi
    exit 0
fi
if [ "$1 $2" = "label create" ]; then
    printf 'label-create %s\n' "$*" >> "$STUB_DATA/steps.log"
    exit 0
fi
wt=""
if [ -f "$STUB_DATA/worktree_path" ]; then wt="$(cat "$STUB_DATA/worktree_path")"; fi
present=missing
if [ -n "$wt" ] && [ -d "$wt" ]; then present=present; fi
prev=""
for arg in "$@"; do
    case "$prev" in
        --add-label)
            printf 'label-add worktree=%s\n' "$present" >> "$STUB_DATA/steps.log"
            if [ -f "$STUB_DATA/kill_on_issue_edit" ]; then
                kill -TERM $PPID
                exit 143
            fi
            ;;
        --remove-label) printf 'label-remove\n' >> "$STUB_DATA/steps.log";;
    esac
    prev="$arg"
done
if [ -e "$STUB_DATA/fail_issue_edit" ]; then
    echo "gh: simulated failure" >&2
    exit 1
fi
exit 0
'''
    path = bin_dir / "gh"
    path.write_text(body)
    path.chmod(0o755)


def write_stub_git(bin_dir: Path) -> None:
    """A git that logs its calls and can stop the tool it belongs to.

    Everything but the call a test asks about is the real git, so the
    worktree step is still the real one.
    """
    real = shutil.which("git") or "/usr/bin/git"
    body = r'''#!/usr/bin/env bash
printf 'git %s\n' "$*" >> "$STUB_DATA/git.log"
printf 'git %s\n' "$*" >> "$STUB_DATA/calls.log"
args=("$@")
i=0
while [ $i -lt ${#args[@]} ]; do
    case "${args[$i]}" in
        -C) i=$((i+2)); continue;;
        *) break;;
    esac
done
sub="${args[$i]:-}"
case "$sub" in
fetch)
    if [ -f "$STUB_DATA/kill_on_fetch" ]; then
        kill -TERM $PPID
        exit 143
    fi
    ;;
worktree)
    if [ "${args[$((i+1))]:-}" = "add" ]; then
        "''' + real + r'''" "$@"
        status=$?
        if [ -f "$STUB_DATA/kill_on_worktree_add" ]; then
            kill -TERM $PPID
            exit 143
        fi
        exit $status
    fi
    ;;
esac
exec "''' + real + r'''" "$@"
'''
    path = bin_dir / "git"
    path.write_text(body)
    path.chmod(0o755)


def write_stub_ssh(bin_dir: Path) -> None:
    """An ssh that runs the command here, in the session's own environment.

    The lane's side effects happen on the agent host, so the tool sends
    them over ssh. The stub runs the command in this world, and execs
    it: the command's parent is then the tool, which is what a stub
    that interrupts the tool has to signal.

    The far side gets the home it has and the stub's own data
    directory, so a variable the executor fails to carry is missing
    over there too, and a case cannot pass on the caller's
    environment. The far side's session sets TMUX_TMPDIR empty: the
    helper adds one of its own only when the variable is absent, and
    the far side's tmux has to see what the executor carried.

    Every argument is logged as it arrives, and the arguments the far
    side would see are logged too, so a case can tell a path that
    reached the command whole from one that was split in two.
    """
    bash = shutil.which("bash") or "/bin/bash"
    body = r'''#!/usr/bin/env bash
printf 'ssh %s\n' "$*" >> "$STUB_DATA/ssh.log"
for arg in "$@"; do printf 'ssh-arg %s\n' "$arg" >> "$STUB_DATA/ssh.log"; done
if [ "$1" = "unreachable.invalid" ]; then
    echo "ssh: Could not resolve hostname $1" >&2
    exit 255
fi
shift
[ "$1" = "--" ] && shift
cmd="$*"
show_split() {
    eval "set -- $1"
    for arg in "$@"; do printf 'ssh-split %s\n' "$arg" >> "$STUB_DATA/ssh.log"; done
}
show_split "$cmd"
run_remote() {
    exec env -i HOME="$HOME" STUB_DATA="$STUB_DATA" \
        TMUX_TMPDIR= ''' + bash + r''' -c "$1"
}
run_remote "$cmd"
'''
    path = bin_dir / "ssh"
    path.write_text(body)
    path.chmod(0o755)


def write_stub_remote_prune(bin_dir: Path) -> None:
    """A remote-prune that logs the tree it was asked to prune and where.

    The prune runs on the agent host now, and it reads the repository
    it is given: the clone the lease names.

    A test asks it to fail by creating `$STUB_DATA/fail_remote_prune`.
    """
    body = r'''#!/usr/bin/env bash
printf 'remote-prune %s cwd=%s\n' "$*" "$(pwd)" >> "$STUB_DATA/remote-prune.log"
printf 'remote-prune %s cwd=%s\n' "$*" "$(pwd)" >> "$STUB_DATA/calls.log"
if [ -f "$STUB_DATA/fail_remote_prune" ]; then
    echo "remote-prune: simulated failure" >&2
    exit 1
fi
exit 0
'''
    path = bin_dir / "remote-prune"
    path.write_text(body)
    path.chmod(0o755)


def install_lane_agent(bin_dir: Path) -> None:
    """The agent's helper, on the path the commands are run with.

    The helper is the real one: it reads `/proc` and runs tmux, and the
    stubs for those are what the helper finds.
    """
    path = bin_dir / "lane-agent"
    path.write_text((REPO_ROOT / "bin" / "lane-agent").read_text())
    path.chmod(0o755)


def write_stub_harness(bin_dir: Path, name: str) -> None:
    """A harness that logs the arguments it was started with."""
    body = (
        "#!/usr/bin/env bash\n"
        "printf '%s: %s\\n' \"$(basename \"$0\")\" \"$*\" "
        ">> \"$STUB_DATA/harness.log\"\n"
        "exit 0\n"
    )
    path = bin_dir / name
    path.write_text(body)
    path.chmod(0o755)


# The plan keys the cases hold. Each is a phrase nothing else on the host
# says, so a leak into a snapshot, a log line or a keeper request reads
# as the failure it is.
ZAI_KEY = "test-key-zai-plan-window"
MINIMAX_KEY = "test-key-minimax-plan-window"


class StubProvider:
    """A provider that answers what the case wrote down.

    The fetch reads its endpoints from the environment, so the real ones
    are never asked and what comes back is the case's own shape. Every
    call is kept with the header it arrived with: a test says both that
    the key was used and that it went no further than here.
    """

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        # The beta header each call arrived with, for the provider that
        # wants one beside the key.
        self.betas: list[tuple[str, str]] = []
        self.answers: dict[str, tuple[int, object]] = {}
        # Paths answered with a 302, and the target each one names.
        self.locations: dict[str, str] = {}
        # Paths answered with these bytes as they stand, for a body that
        # is no shape at all.
        self.raws: dict[str, str] = {}
        # Seconds to hold a request before answering, for the case that
        # asks what a provider too slow to answer costs.
        self.delay = 0.0
        # Paths whose answer stops short of the length it promises.
        self.short: set[str] = set()
        # Paths answered one byte every 0.2 s, for the case that asks
        # what a provider that never finishes costs.
        self.dripping: set[str] = set()
        # Called with each path as it arrives, for the case that asks
        # what the record looked like at the moment of the asking.
        self.on_call = None
        outer = self

        class Serve(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: object, **_k: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 -- http.server contract
                outer.calls.append(
                    (self.path,
                     self.headers.get("Authorization") or ""))
                outer.betas.append(
                    (self.path, self.headers.get("anthropic-beta") or ""))
                if outer.on_call is not None:
                    try:
                        outer.on_call(self.path)
                    except Exception:  # noqa: BLE001 -- a probe never bites
                        pass
                if outer.delay:
                    time.sleep(outer.delay)
                if self.path in outer.dripping:
                    outer.drip_answer(self)
                    return
                location = outer.locations.get(self.path)
                if location is not None:
                    self.send_response(302)
                    self.send_header("Location", location)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                written = outer.raws.get(self.path)
                if written is not None:
                    status, raw = 200, written.encode("utf-8")
                else:
                    status, body = outer.answers.get(
                        self.path,
                        (404, {"detail": "the case named no path"}))
                    raw = json.dumps(body).encode("utf-8")
                short = self.path in outer.short
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length",
                                     str(len(raw) + (400 if short else 0)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass  # the case that timed out has gone to read it
                if short:
                    # The answer stops short of what it promised.
                    try:
                        self.connection.close()
                    except OSError:
                        pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def answer(self, path: str, body: object, status: int = 200) -> None:
        """What one endpoint answers."""
        self.answers[path] = (status, body)

    def redirect(self, path: str, location: str) -> None:
        """A 302 for one path, naming where it points."""
        self.locations[path] = location

    def raw(self, path: str, text: str) -> None:
        """An answer sent as written, with no shape to it."""
        self.raws[path] = text

    def truncate(self, path: str) -> None:
        """An answer that stops short of the length it promises."""
        self.short.add(path)

    def drip(self, path: str) -> None:
        """An answer that arrives a byte every 0.2 s, and never ends."""
        self.dripping.add(path)

    def drip_answer(self, handler: BaseHTTPRequestHandler) -> None:
        raw = json.dumps({"data": {"limits": []}}).encode("utf-8")
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw) * 40))
            handler.end_headers()
            for byte in raw:
                handler.wfile.write(bytes([byte]))
                handler.wfile.flush()
                time.sleep(0.2)
        except OSError:
            pass  # the reader gave up on the deadline, as it should

    def headers(self) -> list[tuple[str, str]]:
        """The (path, authorization) of every call made."""
        return list(self.calls)

    def beta_headers(self) -> list[tuple[str, str]]:
        """The (path, beta header) of every call made."""
        return list(self.betas)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class RecordingKeeper:
    """A keeper that keeps what it was posted and nothing else.

    Whether a plan key leaves the agent host is answered by reading what
    the reporter sent, and the real record is the wrong place to look
    for a key that should never have reached it.

    With `refuse`, one path gets the 404 an older keeper gives it. With
    `forward`, every other request is relayed to the real keeper, so the
    leases the run posts land in the record while the quota route stays
    the one the reporter has to live with.
    """

    def __init__(self, refuse: str | None = None,
                 forward: str | None = None):
        self.bodies: list[str] = []
        self.refuse, self.forward = refuse, forward
        outer = self

        class Serve(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: object, **_k: object) -> None:
                pass

            def _answer(self, status: int, payload) -> None:
                raw = (payload if isinstance(payload, bytes)
                       else json.dumps(payload).encode("utf-8"))
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

            def _relay(self, method: str, body: bytes | None) -> None:
                """The request again, against the keeper the case named."""
                request = urllib.request.Request(
                    f"{outer.forward}{self.path}", data=body, method=method)
                for name, value in self.headers.items():
                    if name.lower() not in ("host", "content-length",
                                            "connection"):
                        request.add_header(name, value)
                try:
                    with urllib.request.urlopen(request, timeout=30) as got:
                        self._answer(got.status, got.read())
                except urllib.error.HTTPError as exc:
                    self._answer(exc.code, exc.read())

            def do_GET(self) -> None:  # noqa: N802 -- http.server contract
                if outer.forward is not None:
                    self._relay("GET", None)
                elif self.path == "/api/now":
                    self._answer(200, {"now": time.time(), "leases": [],
                                       "pools": [], "queue": [],
                                       "failed": [], "quotas": []})
                else:
                    self._answer(404, {"key": "path",
                                       "detail": "no such endpoint"})

            def do_POST(self) -> None:  # noqa: N802 -- http.server contract
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.bodies.append(raw.decode("utf-8"))
                if outer.refuse is not None and self.path == outer.refuse:
                    self._answer(404, {"key": "path",
                                       "detail": f"{self.path} is not an "
                                       "endpoint"})
                elif outer.forward is not None:
                    self._relay("POST", raw or None)
                else:
                    self._answer(200, {"rows": len(outer.bodies)})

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


def config_text(cfg: dict, keeper_url: str, token_file: str) -> str:
    """The settings file, as TOML."""
    lines = [f'tmux_session = "{cfg["tmux_session"]}"',
             f'worktree_root = "{cfg["worktree_root"]}"',
             f'ready_seconds = {cfg["ready_seconds"]}',
             f'queue_percent = {cfg.get("queue_percent", 100)}',
             ""]
    # Pool names are quoted: a case that means to try an empty name or a
    # name past the bound needs the file to say what it means.
    lines.append("[pools]")
    for name, size in cfg["pools"].items():
        lines.append(f'"{name}" = {size}')
    lines.append("")
    for name, body in cfg["profiles"].items():
        lines.append(f"[profiles.{name}]")
        for key, value in body.items():
            if isinstance(value, str):
                lines.append(f'{key} = "{value}"')
            else:
                lines.append(f"{key} = {value}")
        lines.append("")
    for name, body in cfg["harnesses"].items():
        lines.append(f"[harnesses.{name}]")
        for key, value in body.items():
            lines.append(f'{key} = "{value}"')
        lines.append("")
    for name, body in cfg["repos"].items():
        lines.append(f'[repos."{name}"]')
        for key, value in body.items():
            lines.append(f'{key} = "{value}"')
        lines.append("")
    for name, body in cfg.get("quotas", {}).items():
        lines.append(f'[quota."{name}"]')
        for key, value in body.items():
            lines.append(f'{key} = "{value}"')
        lines.append("")
    lines.append("[keeper]")
    lines.append(f'url = "{keeper_url}"')
    lines.append(f'token_file = "{token_file}"')
    lines.append("")
    lines.append("[agent]")
    # None leaves the key out: the agent host is then this one.
    host = cfg.get("agent_ssh", "agent-host")
    if host is not None:
        lines.append(f'ssh = "{host}"')
    if cfg.get("agent_tools"):
        lines.append(f'tools = "{cfg["agent_tools"]}"')
    lines.append("")
    if cfg.get("metrics"):
        lines.append("[metrics]")
        for key, value in cfg["metrics"].items():
            lines.append(f'{key} = "{value}"')
        lines.append("")
    return "\n".join(lines)


def keeper_config_text(db: Path, cfg: dict) -> str:
    """The keeper's settings, as TOML.

    The keeper holds the pools and the profiles the lanes hold too: a
    pool's cap is one number, and the keeper is the one that counts it.
    """
    lines = [f'database = "{db}"', "",
             "[listen]", "host = \"127.0.0.1\"", "port = 0", "",
             "[pools]"]
    for name, size in cfg["pools"].items():
        lines.append(f'"{name}" = {size}')
    lines.append("")
    for name, body in cfg["profiles"].items():
        lines.append(f"[profiles.{name}]")
        for key, value in body.items():
            if isinstance(value, str):
                lines.append(f'{key} = "{value}"')
            else:
                lines.append(f"{key} = {value}")
        lines.append("")
    for role, token in TOKENS.items():
        lines.append("[[tokens]]")
        lines.append(f'role = "{role}"')
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        lines.append(f'sha256 = "{digest}"')
        lines.append("")
    return "\n".join(lines)


class Env:
    """One case's world: the keeper, the stubs, and the settings."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "stub-bin"
        self.bin.mkdir(parents=True)
        self.home = tmp / "home"
        self.home.mkdir()
        # The agent host keeps its tools in its own bin directory, and
        # the remote PATH names it: a stub the real tool shadows is no
        # stub at all.
        (self.home / "bin").symlink_to(self.bin)
        self.data = tmp / "data"
        self.data.mkdir(parents=True)
        self.config = tmp / "lanes.toml"
        self.keeper_config = tmp / "lane-keeper.toml"
        self.token_file = tmp / "lane-token"
        self.db = tmp / "lanes.db"
        self.worktree_root = tmp / "wt"
        self.worktree_root.mkdir(parents=True)
        self.clone = make_origin(tmp)
        self.origin = tmp / "origin.git"
        self.lane = REPO_ROOT / "bin" / "lane"
        self.token = TOKENS["writer"]
        self.keeper = None
        self.keeper_url = ""
        self._provider = None
        write_stub_tmux(self.bin)
        write_stub_gh(self.bin)
        write_stub_ssh(self.bin)
        write_stub_remote_prune(self.bin)
        install_lane_agent(self.bin)
        write_stub_harness(self.bin, "hermes-stub")
        write_stub_harness(self.bin, "pi-stub")
        write_stub_harness(self.bin, "claude-stub")
        self.write_config(self.default_config())
        self.start_keeper()

    def default_config(self) -> dict:
        """The settings every case starts from."""
        return {
            "tmux_session": "0",
            "worktree_root": str(self.worktree_root),
            "ready_seconds": 0,
            "pools": {"minimax": 4, "logan": 2, "claude": 4},
            "profiles": {
                "minimax": {"pool": "minimax", "cost": 1, "model": "MiniMax"},
                "flashnext512": {"pool": "logan", "cost": 2,
                                 "model": "flash-next-512k"},
                "opus": {"pool": "claude", "cost": 1, "model": "Opus 5.5"},
            },
            "harnesses": {
                "hermes": {"launch": "hermes-stub -p {profile} "
                                     "--session {session}"},
                "pi": {"launch": "pi-stub {window} {profile} "
                                 "--session {session}"},
                "claude": {"launch": "claude-stub {window} {profile} "
                                     "--session {session}"},
            },
            "repos": {REPO: {"clone": str(self.clone)}},
        }

    def write_config(self, cfg: dict) -> None:
        """Write the settings, and tell the stub gh where the worktree goes.

        The keeper's own settings are written with them: the pools and
        the profiles it holds are the ones the lanes hold.
        """
        self.cfg = cfg
        self.keeper_config.write_text(keeper_config_text(self.db, cfg))
        if self.keeper is not None:
            try:
                self.keeper.settings = lane_keeper.load_settings(
                    self.keeper_config)
            except lane_keeper.lane.Refusal:
                # A settings file the keeper cannot read is a case's own
                # doing: the keeper keeps the settings it had, and the
                # tool refuses the file before it asks for anything.
                pass
        self.config.write_text(config_text(cfg, self.keeper_url,
                                            str(self.token_file)))
        self.token_file.write_text(f"{self.token}\n")
        self.token_file.chmod(0o600)
        (self.data / "worktree_path").write_text(
            str(self.worktree_root / "tooling-5"))

    def start_keeper(self) -> None:
        """The keeper, in this process, on loopback."""
        self.keeper = lane_keeper.Keeper(
            lane_keeper.load_settings(self.keeper_config))
        self.server = lane_keeper.make_server(self.keeper.settings,
                                               self.keeper)
        self.port = self.server.server_address[1]
        self.keeper_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                        daemon=True)
        self.thread.start()
        self.write_config(self.cfg)

    @property
    def quota_provider(self) -> StubProvider:
        """The provider this case's quota fetch talks to."""
        if self._provider is None:
            self._provider = StubProvider()
        return self._provider

    def stop_keeper(self) -> None:
        """Stop the keeper, and any provider this case was served by."""
        if self._provider is not None:
            self._provider.close()
            self._provider = None
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        self.server = None

    def quota_env(self) -> dict:
        """The environment that points the quota fetch at a stub.

        Both endpoints, the timeout, and the state directory the fetch's
        own last-asked time lives in: a case that never names them asks
        no provider and writes nothing outside its own directory.
        """
        provider = self.quota_provider
        return {
            "LANE_QUOTA_ZAI_URL": f"{provider.url}/limit",
            "LANE_QUOTA_MINIMAX_URL": f"{provider.url}/remains",
            "LANE_QUOTA_CLAUDE_URL": f"{provider.url}/oauth/usage",
            "LANE_QUOTA_TIMEOUT": "2",
            "XDG_STATE_HOME": str(self.tmp / "state"),
        }

    def quota_expire(self) -> None:
        """Age the fetch time, so the next report asks the providers again.

        A case that runs the fetch more than once needs each run to be a
        real one: the throttle is otherwise what the second run reads.
        """
        path = (self.tmp / "state" / "agent-tools" / "lane-report"
                / "quota.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched_at": time.time() - 600}))

    def quota_rows(self) -> list[dict]:
        """The quota rows the keeper holds, as it answers them."""
        request = urllib.request.Request(f"{self.keeper_url}/api/now")
        request.add_header("Authorization", f"Bearer {TOKENS['reader']}")
        with urllib.request.urlopen(request, timeout=30) as answer:
            payload = json.loads(answer.read().decode("utf-8"))
            return list(payload.get("quotas") or [])

    def sibling(self, name: str) -> "Env":
        """Another world, for a case that needs a second one."""
        directory = self.tmp / name
        directory.mkdir()
        return Env(directory)

    @property
    def sockets(self) -> Path:
        """Where the agent host's tmux server keeps its sockets."""
        return self.home / ".tmux-sockets"

    def env(self, extra: dict | None = None) -> dict:
        """The environment the tool runs in.

        The socket directory is in it: the reporter runs on the agent
        host, where the server's sockets are, and its own environment
        names them.
        """
        env = os.environ.copy()
        env["PATH"] = f"{self.bin}:{env['PATH']}"
        env["HOME"] = str(self.home)
        env["STUB_DATA"] = str(self.data)
        env["TMUX_TMPDIR"] = str(self.sockets)
        env["LANE_CONFIG"] = str(self.config)
        env["LANE_PI_SETTLE"] = "0"
        env.pop("LANE_SESSION", None)
        if extra:
            env.update(extra)
        return env

    def run(self, *args: str, extra: dict | None = None,
            cwd: Path | None = None) -> subprocess.CompletedProcess:
        """Run the tool, from `cwd` when the case names one."""
        return subprocess.run([str(self.lane), *args], capture_output=True,
                              text=True, env=self.env(extra), cwd=cwd)

    def spawn(self, issue: int, harness: str = "hermes",
              profile: str = "minimax", session: str = "coord-a",
              extra: tuple = (), repo: str = REPO) -> subprocess.CompletedProcess:
        """Spawn a lane."""
        return self.run("spawn", "--repo", repo, "--issue", str(issue),
                        "--harness", harness, "--profile", profile,
                        "--session", session, *extra)

    def leases(self) -> list[dict]:
        """Every lease the tool has recorded, the released ones included."""
        result = self.run("list", "--json", "--all")
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def requests(self) -> list[dict]:
        """The requests the record holds: the ones waiting and the failed."""
        rows = []
        for line in self.run("list", "--json").stdout.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("kind") == "request":
                rows.append(row)
        return rows

    def waiting(self) -> list[dict]:
        """The requests waiting for a unit."""
        return [row for row in self.requests() if row["state"] == "queued"]

    def steps(self) -> list[str]:
        """The ordered steps the stubs recorded."""
        path = self.data / "steps.log"
        if not path.exists():
            return []
        return path.read_text().splitlines()

    def log(self, name: str) -> str:
        """One stub's log."""
        path = self.data / name
        return path.read_text() if path.exists() else ""

    def set_pane(self, window: str, text: str) -> None:
        """What a window shows."""
        self.sockets.mkdir(parents=True, exist_ok=True)
        (self.sockets / f"pane_{window}").write_text(text)

    def open_window(self, window: str, text: str = "") -> None:
        """A window the agent host's tmux server holds."""
        self.sockets.mkdir(parents=True, exist_ok=True)
        with (self.sockets / "windows").open("a") as handle:
            handle.write(f"{window}\n")
        if text:
            self.set_pane(window, text)

    def remove_window(self, window: str) -> None:
        """A window that is gone."""
        path = self.sockets / "windows"
        if not path.exists():
            return
        kept = [line for line in path.read_text().splitlines() if line != window]
        path.write_text("".join(f"{line}\n" for line in kept))


# ----- the helpers ----------------------------------------------------------

def git_out(directory: Path, *args: str) -> str:
    """What git says about a directory."""
    proc = subprocess.run(["git", "-C", str(directory), *args],
                          capture_output=True, text=True)
    return proc.stdout.strip()


def set_pr(env: Env, branch: str, number: int, state: str, head: str,
           created: float | None = None) -> None:
    """The pull request the stubbed gh answers with.

    `created` is when the pull request opened, in epoch seconds; left
    out, the record carries no `createdAt` at all.
    """
    name = branch.replace("/", "_")
    record = {"number": number, "state": state, "headRefOid": head,
              "mergedAt": None}
    if created is not None:
        record["createdAt"] = datetime.fromtimestamp(
            created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (env.data / f"pr_{name}.json").write_text(json.dumps([record]))


def lease_branch(issue: int, lease_id: int) -> str:
    """The branch a lease works on: its issue, and the lease that owns it."""
    return f"lane/{issue}-{lease_id}"


def keeper_call(env: Env, path: str, body: dict | None = None) -> dict:
    """One call to the keeper, as the writer makes it."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{env.keeper_url}{path}", data=data,
                                     method="POST" if data else "GET")
    request.add_header("Authorization", f"Bearer {env.token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as answer:
        return json.loads(answer.read().decode("utf-8"))


def keeper_status(env: Env, path: str,
                  body: dict | None = None) -> tuple[int, dict]:
    """One call to the keeper, and the answer with the status it came
    with. A refusal is an answer, not an exception."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{env.keeper_url}{path}", data=data,
                                     method="POST" if data else "GET")
    request.add_header("Authorization", f"Bearer {env.token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.status, json.loads(answer.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}


def claim_body(env: Env, issue: int = 5, window: str = "tooling-5") -> dict:
    """What a claim asks the keeper for."""
    return {
        "repo": REPO,
        "issue": issue,
        "harness": "hermes",
        "profile": "minimax",
        "branch": f"lane/{issue}",
        "base": "origin/main",
        "worktree": str(env.worktree_root / f"tooling-{issue}"),
        "clone": str(env.clone),
        "tmux_session": "0",
        "window": window,
        "session": "coord-a",
        "harness_session": "abc123",
    }


def lane_worktree(env: Env, issue: int) -> Path:
    """The worktree a lane for the issue works in."""
    return env.worktree_root / f"tooling-{issue}"


def table_columns(db: Path, table: str) -> list[sqlite3.Row]:
    """The columns a table carries, read without the tool."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(f"PRAGMA table_info({table})").fetchall()
    finally:
        conn.close()


def lease_row(env: Env, lease_id: int) -> dict:
    """One lease, read from the database without the tool.

    The tool reconciles when it reads, so a test that wants the state
    the tool wrote reads the row itself.
    """
    conn = sqlite3.connect(f"file:{env.db}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM leases WHERE id = ?",
                           (lease_id,)).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def stop_lane(env: Env, issue: int) -> None:
    """A lane whose window closed: its lease reads stopped."""
    env.remove_window(f"tooling-{issue}")
    env.leases()


def lease_rows(listing: subprocess.CompletedProcess) -> list[dict]:
    """The leases a listing printed, the requests left out."""
    rows = []
    for line in listing.stdout.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("kind") == "lease":
            rows.append(row)
    return rows


def launch_lines(env: Env) -> list[str]:
    """The commands the tool typed into a window, in order."""
    return [line for line in env.steps() if line.startswith("launch ")]


def window_lines(env: Env) -> list[str]:
    """The windows the tool opened, in order."""
    return [line for line in env.log("tmux.log").splitlines()
            if "new-window" in line]


def prune_calls(env: Env) -> dict[str, str]:
    """The prunes the stub recorded: the tree, and the repository it read.

    The prune runs on the agent host now, and it reads the repository it
    is given: the clone the lease names.
    """
    calls = {}
    for line in env.log("calls.log").splitlines():
        if not line.startswith("remote-prune "):
            continue
        words = line.partition(" cwd=")[0].split()
        tree = words[words.index("--tree") + 1] if "--tree" in words else ""
        calls[tree] = words[-1]
    return calls


def spawn_merged(env: Env, issue: int, number: int = 12,
                 session: str = "coord-a") -> str:
    """A lane whose pull request merged, and the head it merged at.

    An empty string says the lane could not be set up.
    """
    spawn = env.spawn(issue, session=session)
    if spawn.returncode != 0:
        return ""
    worktree = lane_worktree(env, issue)
    head = git_out(worktree, "rev-parse", "HEAD")
    # The lease just taken is the highest id the database holds.
    set_pr(env, lease_branch(issue, env.leases()[-1]["id"]), number, "MERGED",
           head)
    env.set_pane(f"tooling-{issue}", HERMES_IDLE)
    return head


def spawn_continuation(env: Env, issue: int = 5, number: int = 12,
                        base: str | None = None) -> int:
    """A lease continuing the pull request already open on its branch.

    An earlier lane pushed the branch and opened its pull request; a
    lease is then spawned with `--base <base or origin/<branch>>` to
    continue it, so its pull request is older than the lease. Returns
    the continuation's lease id, or 0 when a spawn failed.
    """
    branch = f"lane/{issue}"
    if env.spawn(issue).returncode != 0:
        return 0
    head = git_out(lane_worktree(env, issue), "rev-parse", "HEAD")
    env.set_pane(f"tooling-{issue}", HERMES_IDLE)
    if env.run("release", "1").returncode != 0:
        return 0
    # The branch the earlier lane left behind, on the remote only.
    subprocess.run(["git", "-C", str(env.origin), "update-ref",
                    f"refs/heads/{branch}", head], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(env.clone), "update-ref",
                    f"refs/remotes/origin/{branch}", head], check=True,
                   capture_output=True)
    opened = lease_row(env, 1)["created_at"]
    set_pr(env, branch, number, "MERGED", head, created=opened - 3600)
    second = env.spawn(issue, extra=("--branch", branch, "--base",
                                      base or f"origin/{branch}", "--worktree",
                                      str(env.worktree_root /
                                          f"tooling-{issue}-part-2")))
    if second.returncode != 0:
        return 0
    return env.leases()[-1]["id"]


def spawn_review(env: Env, issue: int, number: int,
                 state: str = "OPEN") -> str:
    """A review lane: leased on a pull request's number, holding nothing.

    The pull request under review hangs off `review/<number>`, the
    lane's worktree has that branch checked out at the base, and the
    lane's own branch is at the base as well.

    The head it cut is returned, or an empty string when the lane could
    not be set up.
    """
    spawn = env.spawn(issue)
    if spawn.returncode != 0:
        return ""
    worktree = lane_worktree(env, issue)
    head = git_out(worktree, "rev-parse", "HEAD")
    reviewed = f"review/{number}"
    subprocess.run(["git", "-C", str(env.clone), "branch", reviewed, head],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(worktree), "checkout", "-q", reviewed],
                   check=True, capture_output=True)
    set_pr(env, reviewed, number, state, head)
    env.set_pane(f"tooling-{issue}", HERMES_IDLE)
    return head


# ----- the cases ------------------------------------------------------------

def test_race(env: Env) -> list[str]:
    """Two spawns for the last pool unit: one wins, one is refused."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    # Five callers at once: the database is opened by all of them before
    # any of them has claimed anything, which is where a lock contention
    # shows up.
    procs = []
    for number in range(5):
        args = ["spawn", "--repo", REPO, "--issue", str(201 + number),
                "--harness", "hermes", "--profile", "minimax",
                "--session", "coord-a"]
        procs.append(subprocess.Popen([str(env.lane), *args],
                                      stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True,
                                      env=env.env()))
    results = [proc.communicate() for proc in procs]
    codes = [proc.returncode for proc in procs]
    failures = []
    if sorted(codes) != [0, 1, 1, 1, 1]:
        failures.append(f"race: expected one spawn to win and the rest to "
                        f"be refused, got {codes} "
                        f"{[r[1].strip() for r in results]}")
    refused = [r[1] for r, code in zip(results, codes) if code != 0]
    for stderr in refused:
        if "pool" not in stderr or "minimax" not in stderr:
            failures.append(f"race: the refusal did not name the pool: "
                            f"{stderr.strip()!r}")
    leases = env.leases()
    if len(leases) != 1:
        failures.append(f"race: expected one lease in the database, got "
                        f"{len(leases)}")
    return failures


def test_pool_sum(env: Env) -> list[str]:
    """A pool of two units: a lane that costs one refuses a lane that costs two."""
    cfg = env.default_config()
    cfg["pools"] = {"logan": 2}
    cfg["profiles"] = {
        "minimax": {"pool": "logan", "cost": 1, "model": "MiniMax"},
        "flashnext512": {"pool": "logan", "cost": 2, "model": "flash-next-512k"},
    }
    env.write_config(cfg)
    failures = []
    first = env.spawn(5, profile="minimax")
    if first.returncode != 0:
        failures.append(f"pool sum: the first spawn failed: {first.stderr.strip()!r}")
    second = env.spawn(6, profile="flashnext512")
    if second.returncode == 0:
        failures.append("pool sum: the second spawn was allowed past a full pool")
    elif "logan" not in second.stderr:
        failures.append(f"pool sum: the refusal did not name the pool: "
                        f"{second.stderr.strip()!r}")
    elif "lease 1" not in second.stderr:
        failures.append(f"pool sum: the refusal did not name the lease "
                        f"filling the pool: {second.stderr.strip()!r}")
    return failures


def test_pool_across_harnesses(env: Env) -> list[str]:
    """One pool across both harnesses: a pi lane cannot take a hermes lane's unit."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    first = env.spawn(5, harness="hermes", profile="minimax")
    if first.returncode != 0:
        failures.append(f"pool across harnesses: the hermes spawn failed: "
                        f"{first.stderr.strip()!r}")
    second = env.spawn(6, harness="pi", profile="minimax")
    if second.returncode == 0:
        failures.append("pool across harnesses: the pi spawn took a unit the "
                        "hermes lane already held")
    elif "minimax" not in second.stderr:
        failures.append(f"pool across harnesses: the refusal did not name "
                        f"the pool: {second.stderr.strip()!r}")
    return failures


def test_same_issue(env: Env) -> list[str]:
    """A live lease on an issue refuses a second lane on it, and only it."""
    failures = []
    first = env.spawn(5)
    if first.returncode != 0:
        failures.append(f"same issue: the first spawn failed: {first.stderr.strip()!r}")
    second = env.spawn(5)
    if second.returncode == 0:
        failures.append("same issue: a second lane took an issue that was "
                        "already leased")
    else:
        for expected in ("lease 1", "tooling-5", "coord-a"):
            if expected not in second.stderr:
                failures.append(f"same issue: the refusal did not name "
                                f"{expected!r}: {second.stderr.strip()!r}")
        if env.log("tmux.log").count("new-window") != 1:
            failures.append("same issue: the refused spawn opened a window")
    third = env.spawn(6)
    if third.returncode != 0:
        failures.append(f"same issue: another issue in the same repository "
                        f"was refused: {third.stderr.strip()!r}")
    return failures


def test_same_worktree(env: Env) -> list[str]:
    """A live lease on a worktree refuses a second lane in it, through a symlink too."""
    worktree = env.worktree_root / "shared"
    failures = []
    first = env.spawn(5, extra=("--worktree", str(worktree)))
    if first.returncode != 0:
        failures.append(f"same worktree: the first spawn failed: "
                        f"{first.stderr.strip()!r}")
    second = env.spawn(6, extra=("--worktree", str(worktree)))
    if second.returncode == 0:
        failures.append("same worktree: a second lane took a leased worktree")
    elif "lease 1" not in second.stderr:
        failures.append(f"same worktree: the refusal did not name the holder: "
                        f"{second.stderr.strip()!r}")
    link = env.tmp / "link"
    link.symlink_to(worktree)
    third = env.spawn(7, extra=("--worktree", str(link)))
    if third.returncode == 0:
        failures.append("same worktree: a symlink to a leased worktree was "
                        "allowed, so the worktree was compared by name")
    elif "lease 1" not in third.stderr:
        failures.append(f"same worktree: the symlink was refused for "
                        f"another reason than the lease: "
                        f"{third.stderr.strip()!r}")
    return failures


def test_released_frees(env: Env) -> list[str]:
    """A released lease holds no pool unit and blocks no issue."""
    failures = []
    first = env.spawn(5)
    if first.returncode != 0:
        failures.append(f"released frees: the first spawn failed: "
                        f"{first.stderr.strip()!r}")
    lease = env.leases()[0]["id"]
    released = env.run("release", str(lease))
    if released.returncode != 0:
        failures.append(f"released frees: the release failed: "
                        f"{released.stderr.strip()!r}")
    other = env.spawn(6)
    if other.returncode != 0:
        failures.append(f"released frees: another issue was refused after the "
                        f"release: {other.stderr.strip()!r}")
    again = env.spawn(5, extra=("--branch", "lane/5-again", "--worktree",
                                str(env.worktree_root / "again")))
    if again.returncode != 0:
        failures.append(f"released frees: the same issue was refused after "
                        f"the release: {again.stderr.strip()!r}")
    return failures


def test_step_failure(env: Env) -> list[str]:
    """A window that cannot be opened undoes the worktree and the label."""
    failures = []
    (env.data / "fail_new_window").write_text("")
    result = env.spawn(5)
    if result.returncode == 0:
        failures.append("step failure: the spawn reported success")
    elif "window" not in result.stderr:
        failures.append(f"step failure: the failure did not name the step: "
                        f"{result.stderr.strip()!r}")
    leases = env.leases()
    if leases:
        failures.append(f"step failure: the lease survived: {leases}")
    worktree = env.worktree_root / "tooling-5"
    if worktree.exists():
        failures.append("step failure: the worktree was left behind")
    if "--remove-label" not in env.log("gh.log"):
        failures.append("step failure: the label was not taken back off")
    return failures


def test_label_failure(env: Env) -> list[str]:
    """A label that cannot be set stops the spawn before the worktree."""
    failures = []
    (env.data / "fail_issue_edit").write_text("")
    result = env.spawn(5)
    if result.returncode == 0:
        failures.append("label failure: the spawn reported success")
    elif "label" not in result.stderr:
        failures.append(f"label failure: the failure did not name the step: "
                        f"{result.stderr.strip()!r}")
    leases = env.leases()
    if leases:
        failures.append(f"label failure: the lease survived: {leases}")
    if (env.worktree_root / "tooling-5").exists():
        failures.append("label failure: the worktree was cut anyway")
    if "new-window" in env.log("tmux.log"):
        failures.append("label failure: a window was opened anyway")
    if "kill-window" in env.log("tmux.log"):
        failures.append("label failure: the undo closed a window the spawn "
                        "never opened")
    return failures


def test_config(env: Env) -> list[str]:
    """A settings file the tool cannot act on is a refusal naming the key."""
    failures = []

    unknown = env.spawn(5, profile="nope")
    if unknown.returncode == 0:
        failures.append("config: an unknown profile was accepted")
    elif "profile" not in unknown.stderr or "nope" not in unknown.stderr:
        failures.append(f"config: the refusal did not name the profile: "
                        f"{unknown.stderr.strip()!r}")

    unknown_harness = env.spawn(5, harness="nope")
    if unknown_harness.returncode == 0:
        failures.append("config: an unknown harness was accepted")
    elif "harness" not in unknown_harness.stderr:
        failures.append(f"config: the refusal did not name the harness: "
                        f"{unknown_harness.stderr.strip()!r}")

    unknown_repo = env.run("spawn", "--repo", "other/repo", "--issue", "5",
                           "--harness", "hermes", "--profile", "minimax",
                           "--session", "coord-a")
    if unknown_repo.returncode == 0:
        failures.append("config: an unknown repository was accepted")
    elif "repo" not in unknown_repo.stderr:
        failures.append(f"config: the refusal did not name the repository: "
                        f"{unknown_repo.stderr.strip()!r}")

    cfg = env.default_config()
    cfg["profiles"]["minimax"]["pool"] = "nowhere"
    env.write_config(cfg)
    undefined_pool = env.spawn(5)
    if undefined_pool.returncode == 0:
        failures.append("config: a profile naming an undefined pool was accepted")
    elif "pool" not in undefined_pool.stderr or "nowhere" not in undefined_pool.stderr:
        failures.append(f"config: the refusal did not name the pool: "
                        f"{undefined_pool.stderr.strip()!r}")

    missing = env.run("spawn", "--repo", REPO, "--issue", "5", "--harness",
                      "hermes", "--profile", "minimax", "--session", "coord-a",
                      extra={"LANE_CONFIG": str(env.tmp / "absent.toml")})
    if missing.returncode == 0:
        failures.append("config: a missing settings file was accepted")
    elif "absent.toml" not in missing.stderr:
        failures.append(f"config: the refusal did not name the path: "
                        f"{missing.stderr.strip()!r}")
    return failures


def test_order(env: Env) -> list[str]:
    """The label, the worktree, the window, the harness: in that order."""
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"order: the spawn failed: {result.stderr.strip()!r}"]
    steps = env.steps()
    if len(steps) < 5:
        failures.append(f"order: expected five steps, got {steps}")
        return failures
    if not steps[0].startswith("label-create"):
        failures.append(f"order: the label was not the first step: {steps}")
    if steps[1] != "label-add worktree=missing":
        failures.append(f"order: the label was added after the worktree, or "
                        f"not at all: {steps}")
    if not steps[2].startswith("new-window tooling-5"):
        failures.append(f"order: the window was not the third step: {steps}")
    elif "worktree=present" not in steps[2]:
        failures.append(f"order: the window was opened before the worktree "
                        f"existed: {steps}")
    if not steps[3].startswith("launch hermes-stub -p minimax"):
        failures.append(f"order: the harness was not started by the fourth "
                        f"step: {steps}")
    if steps[4] != "enter Enter":
        failures.append(f"order: the Enter was not its own step: {steps}")
    if "hermes-stub: -p minimax" not in env.log("harness.log"):
        failures.append(f"order: the harness was not started with the "
                        f"profile: {env.log('harness.log')!r}")
    if "lease" not in result.stdout or "target 0:tooling-5" not in result.stdout:
        failures.append(f"order: the spawn did not report the lease and the "
                        f"target: {result.stdout!r}")
    return failures


def test_stopped(env: Env) -> list[str]:
    """A lane whose window is gone is stopped."""
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"stopped: the spawn failed: {result.stderr.strip()!r}"]
    env.remove_window("tooling-5")
    leases = env.leases()
    if not leases:
        return ["stopped: the lease was not recorded"]
    if leases[0]["state"] != "stopped":
        failures.append(f"stopped: the lease reads {leases[0]['state']!r} "
                        f"rather than 'stopped'")
    return failures


HERMES_IDLE = """\
some output
minimax ❯
⚕ MiniMax-M3 · 42% · ~/wt
"""

HERMES_BUSY = """\
some output
⚕ MiniMax-M3 · 42% · ~/wt
"""

HERMES_BUDGET = """\
⚠ Iteration budget reached (40/40) — stopping.
minimax ❯
⚕ MiniMax-M3 · 42% · ~/wt
"""

HERMES_APPROVAL = """\
Hermes needs your approval
  1. Allow once
  2. Deny
⚕ MiniMax-M3 · 42% · ~/wt
"""

HERMES_FALLBACK = """\
minimax ❯
⚕ Llama-3.2-3B · 42% · ~/wt
"""

HERMES_FLOOD = """\
⇒⇒⇒⇒⇒⇒
⇒⇒⇒⇒⇒⇒
⇒⇒⇒⇒⇒⇒
minimax ❯
⚕ MiniMax-M3 · 42% · ~/wt
"""

PI_CODE = """\
FLOOD_TOKEN = "⇒⇒⇒⇒⇒⇒"
>
⚕ MiniMax-M3 · 42%
"""

HERMES_ONE_FLOOD_LINE = """\
⇒⇒⇒⇒⇒⇒
minimax ❯
⚕ MiniMax-M3 · 42% · ~/wt
"""

PI_IDLE = """\
some output
>
⚕ MiniMax-M3 · 42%
"""

PI_BUSY = """\
Working...
>
⚕ MiniMax-M3 · 42%
"""

PI_FALLBACK = """\
>
⚕ Llama-3.2-3B · 42%
"""

PI_FLOOD = """\
⇒⇒⇒⇒⇒⇒
⇒⇒⇒⇒⇒⇒
⇒⇒⇒⇒⇒⇒
⚕ MiniMax-M3 · 42%
"""

CLAUDE_BUSY = """\
● Reading the brief.
✽ Sprouting… (1s · ↓ 52 tokens)
────────────────────────────────────────
❯ 
────────────────────────────────────────
  [Opus 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt
"""

CLAUDE_IDLE = """\
● Reading the brief.
✻ Cogitated for 2s · done 9:07 AM
────────────────────────────────────────
❯ 
────────────────────────────────────────
  [Opus 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle)
"""

CLAUDE_APPROVAL = """\
 Accessing workspace:
 /home/user/wt/tooling-357
 Quick safety check: Is this a project you created or one you trust?
 ❯ No, exit
   Yes, I trust this folder
 enter to confirm · esc to cancel
"""

CLAUDE_FALLBACK = """\
● Reading the brief.
✽ Sprouting… (1s · ↓ 52 tokens)
────────────────────────────────────────
❯ 
────────────────────────────────────────
  [Sonnet 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt
"""

CLAUDE_QUOTED_INTERRUPT = """\
● The brief explains that a busy lane prints esc to interrupt
────────────────────────────────────────
❯ 
────────────────────────────────────────
  [Opus 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle)
"""

CLAUDE_QUOTED_DIALOG = """\
● The brief explains that a dialog ends enter to confirm · esc to cancel
────────────────────────────────────────
❯ 
────────────────────────────────────────
  [Opus 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle)
"""

CLAUDE_BUSY_NOTICE = """\
────────────────────────────────────────────────────────────────────── cl-t357 ─
❯ 
────────────────────────────────────────────────────────────────────────────────
  [Opus 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt
                                        ✔ Update installed · /restart to apply
"""

CLAUDE_IDLE_NOTICE = """\
────────────────────────────────────────────────────────────────────── cl-t357 ─
❯ 
────────────────────────────────────────────────────────────────────────────────
  [Opus 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle)
                                        ✔ Update installed · /restart to apply
"""

CLAUDE_QUOTED_MODEL = """\
● The brief explains that the model is Opus 5.5
────────────────────────────────────────
❯ 
────────────────────────────────────────
  [Sonnet 5.5]
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt
"""


def test_states(env: Env) -> list[str]:
    """A lane's state is what its pane says."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 20
    cfg["pools"]["claude"] = 20
    env.write_config(cfg)
    cases = [
        ("hermes", "minimax", HERMES_IDLE, "idle"),
        ("hermes", "minimax", HERMES_BUSY, "busy"),
        ("hermes", "minimax", HERMES_BUDGET, "budget"),
        ("hermes", "minimax", HERMES_APPROVAL, "approval"),
        ("hermes", "minimax", HERMES_FALLBACK, "fallback"),
        ("hermes", "minimax", HERMES_FLOOD, "flood"),
        ("hermes", "minimax", HERMES_ONE_FLOOD_LINE, "idle"),
        ("pi", "minimax", PI_CODE, "idle"),
        ("pi", "minimax", PI_IDLE, "idle"),
        ("pi", "minimax", PI_BUSY, "busy"),
        ("pi", "minimax", PI_FALLBACK, "fallback"),
        ("pi", "minimax", PI_FLOOD, "flood"),
        ("claude", "opus", CLAUDE_BUSY, "busy"),
        ("claude", "opus", CLAUDE_IDLE, "idle"),
        ("claude", "opus", CLAUDE_APPROVAL, "approval"),
        ("claude", "opus", CLAUDE_FALLBACK, "fallback"),
        ("claude", "opus", CLAUDE_QUOTED_INTERRUPT, "idle"),
        ("claude", "opus", CLAUDE_QUOTED_DIALOG, "idle"),
        ("claude", "opus", CLAUDE_BUSY_NOTICE, "busy"),
        ("claude", "opus", CLAUDE_IDLE_NOTICE, "idle"),
        ("claude", "opus", CLAUDE_QUOTED_MODEL, "fallback"),
    ]
    failures = []
    for number, (harness, profile, pane, expected) in enumerate(cases):
        issue = 300 + number
        window = f"tooling-{issue}"
        result = env.spawn(issue, harness=harness, profile=profile)
        if result.returncode != 0:
            failures.append(f"states: the {harness} spawn failed: "
                            f"{result.stderr.strip()!r}")
            continue
        env.set_pane(window, pane)
        leases = {lease["window"]: lease for lease in env.leases()}
        lease = leases.get(window)
        if lease is None:
            failures.append(f"states: the {harness} lease for {window} is gone")
            continue
        if lease["state"] != expected:
            failures.append(f"states: the {harness} lane reads "
                            f"{lease['state']!r} rather than {expected!r} "
                            f"for this pane:\n{pane}")
    return failures


def captures_of(env: Env, window: str) -> int:
    """How many times a window was captured."""
    return sum(1 for line in env.log("tmux.log").splitlines()
               if "capture-pane" in line and f":{window}" in line)


def test_claude_reads_one_capture(env: Env) -> list[str]:
    """A claude lane is read from one capture, and a pi lane from two.

    The claude marker stays on screen for the whole turn, so one
    capture tells a busy lane from an idle one.
    """
    failures = []
    claude = env.spawn(401, harness="claude", profile="opus")
    if claude.returncode != 0:
        return [f"claude capture: the claude spawn failed: "
                f"{claude.stderr.strip()!r}"]
    pi = env.spawn(402, harness="pi")
    if pi.returncode != 0:
        return [f"claude capture: the pi spawn failed: {pi.stderr.strip()!r}"]
    env.set_pane("tooling-401", CLAUDE_BUSY)
    env.set_pane("tooling-402", PI_BUSY)
    env.run("list", "--json", "--all")
    reads = {window: captures_of(env, window)
             for window in ("tooling-401", "tooling-402")}
    if reads["tooling-401"] != 1:
        failures.append(f"claude capture: the claude lane was captured "
                        f"{reads['tooling-401']} times rather than once")
    if reads["tooling-402"] != 2:
        failures.append(f"claude capture: the pi lane was captured "
                        f"{reads['tooling-402']} times rather than twice")
    return failures


def test_set_state_released(env: Env) -> list[str]:
    """set_state never moves a released lease out of its ending.

    Every caller gets the same floor, so neither branch of the write
    revives a released row.
    """
    failures = []
    conn = lane.open_db(env.db)
    cursor = conn.execute(
        "INSERT INTO leases (repo, issue, harness, profile, model, pool, "
        "cost, branch, base, worktree, clone, tmux_session, window, "
        "session, state, state_since, created_at, window_opened_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (REPO, 77, "hermes", "minimax", "MiniMax", "minimax", 1,
         "lane/77", "origin/main", str(env.tmp / "wt" / "tooling-77"),
         str(env.clone), "0", "tooling-77", "coord-a", "busy", 100.0,
         100.0, 200.0))
    lease = int(cursor.lastrowid)
    lane.set_state(conn, lease, lane.RELEASED)
    ended = conn.execute("SELECT state, state_since FROM leases "
                         "WHERE id = ?", (lease,)).fetchone()
    for state, opened_at in (("idle", None), ("busy", 200.0),
                             (lane.RELEASED, None)):
        lane.set_state(conn, lease, state, opened_at=opened_at)
    after = conn.execute("SELECT state, state_since FROM leases "
                         "WHERE id = ?", (lease,)).fetchone()
    conn.close()
    if after["state"] != lane.RELEASED or after["state_since"] != ended["state_since"]:
        failures.append(f"set state released: the ending was written over: "
                        f"{dict(after)}")
    return failures


def test_release_twice(env: Env) -> list[str]:
    """Releasing a released lease retries the label and succeeds."""
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"release twice: the spawn failed: {result.stderr.strip()!r}"]
    lease = env.leases()[0]["id"]
    first = env.run("release", str(lease))
    if first.returncode != 0:
        failures.append(f"release twice: the first release failed: "
                        f"{first.stderr.strip()!r}")
    removals = env.log("gh.log").count("--remove-label")
    if removals != 1:
        failures.append(f"release twice: the label was removed {removals} "
                        f"times, not once")
    second = env.run("release", str(lease))
    if second.returncode != 0:
        failures.append(f"release twice: the second release failed: "
                        f"{second.stderr.strip()!r}")
    removals = env.log("gh.log").count("--remove-label")
    if removals != 2:
        failures.append(f"release twice: the label was removed {removals} "
                        f"times, not twice")
    if "kill-window tooling-5" not in env.steps():
        failures.append(f"release twice: the window was not closed: "
                        f"{env.steps()}")
    return failures


def test_read_under_a_write_lock(env: Env) -> list[str]:
    """A spawn while another caller holds the write lock waits for it.

    The lock is held the way a claim holds it, on a database the tool is
    about to open: two sessions opening the database at the same moment is
    the case the tool exists for.
    """
    failures = []
    holder = sqlite3.connect(env.db, isolation_level=None, timeout=30)
    holder.execute("PRAGMA busy_timeout = 30000")
    holder.execute("CREATE TABLE IF NOT EXISTS placeholder (a)")
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO placeholder VALUES (1)")
    spawner = subprocess.Popen(
        [str(env.lane), "spawn", "--repo", REPO, "--issue", "5", "--harness",
         "hermes", "--profile", "minimax", "--session", "coord-a"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env())
    time.sleep(0.5)
    holder.execute("COMMIT")
    holder.close()
    _, err = spawner.communicate()
    if spawner.returncode != 0:
        failures.append(f"read under a write lock: the spawn failed: "
                        f"{err.strip()!r}")
    return failures


def test_stopped_holds_no_pool_unit(env: Env) -> list[str]:
    """A lane whose window is gone gives its pool unit back, and keeps its issue.

    The pool counts lanes that can be running, and a stopped lane still
    holds its issue, so a second lane cannot start there.
    """
    failures = []

    world = env.sibling("stopped")
    cfg = world.default_config()
    cfg["pools"]["minimax"] = 1
    world.write_config(cfg)
    first = world.spawn(1)
    if first.returncode != 0:
        return [f"stopped pool: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    world.remove_window("tooling-1")
    world.leases()
    other = world.spawn(2)
    if other.returncode != 0:
        failures.append(f"stopped pool: a stopped lane still held its pool "
                        f"unit: {other.stderr.strip()!r}")
    same = world.spawn(1)
    if same.returncode == 0:
        failures.append("stopped pool: a stopped lane let a second lane take "
                        "its issue")
    elif "lease 1" not in same.stderr:
        failures.append(f"stopped pool: the refusal did not name the holder: "
                        f"{same.stderr.strip()!r}")

    world = env.sibling("idle")
    cfg = world.default_config()
    cfg["pools"]["minimax"] = 1
    world.write_config(cfg)
    first = world.spawn(1)
    if first.returncode != 0:
        failures.append(f"stopped pool: the idle spawn failed: "
                        f"{first.stderr.strip()!r}")
    else:
        world.set_pane("tooling-1", HERMES_IDLE)
        other = world.spawn(2)
        if other.returncode == 0:
            failures.append("stopped pool: an idle lane gave its pool unit up")
        elif "minimax" not in other.stderr:
            failures.append(f"stopped pool: the refusal did not name the "
                            f"pool: {other.stderr.strip()!r}")

    world = env.sibling("released")
    cfg = world.default_config()
    cfg["pools"]["minimax"] = 1
    world.write_config(cfg)
    first = world.spawn(1)
    if first.returncode != 0:
        failures.append(f"stopped pool: the released spawn failed: "
                        f"{first.stderr.strip()!r}")
    else:
        world.run("release", str(world.leases()[0]["id"]))
        again = world.spawn(1, extra=("--branch", "lane/1-again",
                                      "--worktree",
                                      str(world.worktree_root / "again")))
        if again.returncode != 0:
            failures.append(f"stopped pool: a released lane still held its "
                            f"issue: {again.stderr.strip()!r}")
    return failures


def test_spawn_reconciles(env: Env) -> list[str]:
    """A spawn notices a closed window without a list in between."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    first = env.spawn(1)
    if first.returncode != 0:
        return [f"spawn reconciles: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    env.remove_window("tooling-1")
    second = env.spawn(2)
    if second.returncode != 0:
        failures.append(f"spawn reconciles: a closed window still held its "
                        f"pool unit: {second.stderr.strip()!r}")
    return failures


def test_same_window(env: Env) -> list[str]:
    """Two live leases cannot share a window name.

    A window name is a tmux target, and an ambiguous target is a tool
    acting on whichever lane tmux picks.
    """
    failures = []
    first = env.spawn(5, extra=("--window", "shared"))
    if first.returncode != 0:
        return [f"same window: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    second = env.spawn(6, extra=("--window", "shared"))
    if second.returncode == 0:
        failures.append("same window: a second lease took a live window name")
    elif "lease 1" not in second.stderr:
        failures.append(f"same window: the refusal did not name the holder: "
                        f"{second.stderr.strip()!r}")
    return failures


def test_old_database(env: Env) -> list[str]:
    """A database from an earlier version is brought up to date.

    The schema is created with CREATE TABLE IF NOT EXISTS, so a database
    that already carries the table keeps the shape it was made with, and
    the columns added since are added on the way in.
    """
    failures = []
    first = env.spawn(5)
    if first.returncode != 0:
        return [f"old database: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    older = sqlite3.connect(env.db, isolation_level=None, timeout=30)
    older.execute("ALTER TABLE leases DROP COLUMN window_opened_at")
    older.close()
    listing = env.run("list", "--json")
    if listing.returncode != 0:
        failures.append(f"old database: the read failed: "
                        f"{listing.stderr.strip()!r}")
    again = env.spawn(6)
    if again.returncode != 0:
        failures.append(f"old database: the spawn failed: "
                        f"{again.stderr.strip()!r}")
    return failures


def leases_in(env: Env) -> int:
    """How many leases the database holds, read without the tool."""
    try:
        conn = sqlite3.connect(f"file:{env.db}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return 0
    try:
        return conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def test_claim_in_flight(env: Env) -> list[str]:
    """A lease still opening its window keeps its pool unit.

    The claim comes before the window, so a second caller that reconciles
    in between has to see the first lane as starting.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    (env.data / "hold_new_window").write_text("")
    first = subprocess.Popen(
        [str(env.lane), "spawn", "--repo", REPO, "--issue", "1", "--harness",
         "hermes", "--profile", "minimax", "--session", "coord-a"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and not leases_in(env):
        time.sleep(0.05)
    second = env.spawn(2)
    (env.data / "release_new_window").write_text("")
    _, err = first.communicate()
    if second.returncode == 0:
        failures.append("claim in flight: a lane whose window was not open "
                        "yet gave its pool unit up")
    elif "minimax" not in second.stderr:
        failures.append(f"claim in flight: the refusal did not name the "
                        f"pool: {second.stderr.strip()!r}")
    if first.returncode != 0:
        failures.append(f"claim in flight: the first spawn failed: "
                        f"{err.strip()!r}")
    return failures


def branch_exists(world: Env, branch: str) -> bool:
    """Whether the clone still carries a branch."""
    proc = subprocess.run(["git", "-C", str(world.clone), "rev-parse",
                           "--verify", "--quiet", f"refs/heads/{branch}"],
                          capture_output=True, text=True)
    return proc.returncode == 0


def test_interrupted(env: Env) -> list[str]:
    """A spawn that is interrupted undoes what it did.

    A signal is an ending like any other: the lane that was half built
    leaves no lease, no window, no worktree and no label behind, and the
    exit status still says how the spawn ended.
    """
    failures = []

    def spawn(world: Env, issue: int) -> subprocess.CompletedProcess:
        proc = subprocess.Popen(
            [str(world.lane), "spawn", "--repo", REPO, "--issue", str(issue),
             "--harness", "hermes", "--profile", "minimax", "--session",
             "coord-a"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=world.env())
        out, err = proc.communicate()
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    # Interrupted during the label: the label goes back off.
    world = env.sibling("label")
    (world.data / "kill_on_issue_edit").write_text("")
    result = spawn(world, 1)
    if result.returncode != 143:
        failures.append(f"interrupted: the exit status was "
                        f"{result.returncode}, not 143")
    if world.leases():
        failures.append(f"interrupted: the lease survived the label: "
                        f"{world.leases()}")
    if "--remove-label" not in world.log("gh.log"):
        failures.append(f"interrupted: the label was not taken back off: "
                        f"{world.log('gh.log')!r}")

    # Interrupted during the worktree: no worktree, no branch, no label.
    world = env.sibling("worktree")
    write_stub_git(world.bin)
    (world.data / "kill_on_fetch").write_text("")
    result = spawn(world, 1)
    if result.returncode != 143:
        failures.append(f"interrupted: the exit status was "
                        f"{result.returncode}, not 143")
    if world.leases():
        failures.append(f"interrupted: the lease survived the worktree: "
                        f"{world.leases()}")
    if (world.worktree_root / "tooling-1").exists():
        failures.append("interrupted: the worktree was left behind")
    if branch_exists(world, lease_branch(1, 1)):
        failures.append("interrupted: the branch was left behind")
    if "--remove-label" not in world.log("gh.log"):
        failures.append(f"interrupted: the label was not taken back off: "
                        f"{world.log('gh.log')!r}")

    # Interrupted after the worktree was cut: the worktree and the branch
    # go, and the label with them.
    world = env.sibling("worktree-cut")
    write_stub_git(world.bin)
    (world.data / "kill_on_worktree_add").write_text("")
    result = spawn(world, 1)
    if result.returncode != 143:
        failures.append(f"interrupted: the exit status was "
                        f"{result.returncode}, not 143")
    if world.leases():
        failures.append(f"interrupted: the lease survived the worktree: "
                        f"{world.leases()}")
    if (world.worktree_root / "tooling-1").exists():
        failures.append("interrupted: the worktree was left behind")
    if branch_exists(world, lease_branch(1, 1)):
        failures.append("interrupted: the branch was left behind")
    if "--remove-label" not in world.log("gh.log"):
        failures.append(f"interrupted: the label was not taken back off: "
                        f"{world.log('gh.log')!r}")

    # Interrupted after the window opened: the window closes, and the
    # worktree and the label go with it.
    world = env.sibling("window")
    write_stub_git(world.bin)
    (world.data / "kill_on_new_window").write_text("")
    result = spawn(world, 1)
    if result.returncode != 143:
        failures.append(f"interrupted: the exit status was "
                        f"{result.returncode}, not 143")
    if world.leases():
        failures.append(f"interrupted: the lease survived the window: "
                        f"{world.leases()}")
    windows = (world.sockets / "windows")
    if windows.exists() and "tooling-1" in windows.read_text():
        failures.append("interrupted: the window was left open")
    if (world.worktree_root / "tooling-1").exists():
        failures.append("interrupted: the worktree was left behind")
    if branch_exists(world, lease_branch(1, 1)):
        failures.append("interrupted: the branch was left behind")
    if "--remove-label" not in world.log("gh.log"):
        failures.append(f"interrupted: the label was not taken back off: "
                        f"{world.log('gh.log')!r}")
    # The undo runs backwards: the window closes before the worktree it
    # holds goes, and the label comes off last.
    calls = world.log("calls.log")
    order = [calls.find(name) for name in
             ("kill-window", "worktree remove", "--remove-label")]
    if -1 in order or order != sorted(order):
        failures.append(f"interrupted: the undo ran in the wrong order: "
                        f"{calls!r}")
    return failures


def test_refuses_taken_places(env: Env) -> list[str]:
    """A spawn whose place is taken by something unleased is refused.

    The claim refuses the places a live lease holds and names the
    holder. These are the places nothing leased: a worktree cut by
    hand, a branch from an earlier run, a window a person opened.
    """
    failures = []

    world = env.sibling("worktree")
    taken = world.worktree_root / "tooling-1"
    taken.mkdir(parents=True)
    (taken / "notes").write_text("mine\n")
    result = world.spawn(1)
    if result.returncode == 0:
        failures.append("taken places: a spawn took a worktree path that "
                        "was already there")
    elif "worktree" not in result.stderr:
        failures.append(f"taken places: the refusal did not name the "
                        f"worktree: {result.stderr.strip()!r}")
    if world.leases():
        failures.append(f"taken places: the refused spawn left a lease: "
                        f"{world.leases()}")
    if "--add-label" in world.log("gh.log"):
        failures.append("taken places: the refused spawn added the label")
    if "new-window" in world.log("tmux.log"):
        failures.append("taken places: the refused spawn opened a window")
    if not (taken / "notes").exists():
        failures.append("taken places: the worktree path was touched")

    # A default branch names a lease not yet taken, so only a named
    # branch runs into one cut by hand.
    world = env.sibling("branch")
    hand = "lane/hand-cut"
    subprocess.run(["git", "-C", str(world.clone), "branch", hand],
                   check=True, capture_output=True)
    result = world.spawn(1, extra=("--branch", hand))
    if result.returncode == 0:
        failures.append("taken places: a spawn took a branch that was "
                        "already there")
    elif "branch" not in result.stderr:
        failures.append(f"taken places: the refusal did not name the branch: "
                        f"{result.stderr.strip()!r}")
    if world.leases():
        failures.append(f"taken places: the refused spawn left a lease: "
                        f"{world.leases()}")
    if "--add-label" in world.log("gh.log"):
        failures.append("taken places: the refused spawn added the label")
    if "new-window" in world.log("tmux.log"):
        failures.append("taken places: the refused spawn opened a window")
    if not branch_exists(world, hand):
        failures.append("taken places: the branch was touched")

    world = env.sibling("window")
    world.open_window("tooling-1")
    result = world.spawn(1)
    if result.returncode == 0:
        failures.append("taken places: a spawn took a window name that was "
                        "already open")
    elif "window" not in result.stderr:
        failures.append(f"taken places: the refusal did not name the window: "
                        f"{result.stderr.strip()!r}")
    if world.leases():
        failures.append(f"taken places: the refused spawn left a lease: "
                        f"{world.leases()}")
    if "--add-label" in world.log("gh.log"):
        failures.append("taken places: the refused spawn added the label")
    if "new-window" in world.log("tmux.log"):
        failures.append("taken places: the refused spawn opened a window")
    if "tooling-1" not in (world.sockets / "windows").read_text():
        failures.append("taken places: the window was closed")
    return failures


def test_undo_leaves_a_leased_branch(env: Env) -> list[str]:
    """A failed spawn leaves a branch another lane holds alone.

    The branch is refused before the claim when nothing holds it. A
    lane's own branch is held, so the refusal falls to the cut, and the
    undo has to leave that branch alone. The worktree goes first, because
    git protects a checked-out branch from deletion.
    """
    failures = []
    first = env.spawn(1)
    if first.returncode != 0:
        return [f"leased branch: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    subprocess.run(["git", "-C", str(env.clone), "worktree", "remove",
                    "--force", str(env.worktree_root / "tooling-1")],
                   check=True, capture_output=True)
    second = env.spawn(2, extra=("--branch", lease_branch(1, 1)))
    if second.returncode == 0:
        failures.append("leased branch: a second lane took a branch that "
                        "was already there")
    if not branch_exists(env, lease_branch(1, 1)):
        failures.append("leased branch: the branch of the first lane was "
                        "deleted")
    leases = env.leases()
    if len(leases) != 1 or leases[0]["issue"] != 1:
        failures.append(f"leased branch: the leases are {leases}")
    return failures


def test_branch_names_the_lease(env: Env) -> list[str]:
    """Each lease on an issue cuts its own branch, named for itself.

    An issue with several parts is normal: one lane merges, the next
    part starts. Sharing the first part's branch would share its pull
    request, and the second lane would report a merge it never made.
    """
    failures = []
    first = env.spawn(5)
    if first.returncode != 0:
        return [f"branch per lease: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    if lease_row(env, 1).get("branch") != lease_branch(5, 1):
        failures.append(f"branch per lease: lease 1 holds "
                        f"{lease_row(env, 1).get('branch')!r}, not "
                        f"{lease_branch(5, 1)!r}")
    if not branch_exists(env, lease_branch(5, 1)):
        failures.append(f"branch per lease: {lease_branch(5, 1)} was not cut")
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"branch per lease: the release failed: "
                        f"{released.stderr.strip()!r}")
        return failures
    second = env.spawn(5, extra=("--worktree",
                                 str(env.worktree_root / "tooling-5-part-2")))
    if second.returncode != 0:
        failures.append(f"branch per lease: the second lease did not start, "
                        f"so the worktree add failed on the branch that was "
                        f"there: {second.stderr.strip()!r}")
        return failures
    if lease_row(env, 2).get("branch") != lease_branch(5, 2):
        failures.append(f"branch per lease: lease 2 holds "
                        f"{lease_row(env, 2).get('branch')!r}, not "
                        f"{lease_branch(5, 2)!r}")
    if not branch_exists(env, lease_branch(5, 2)):
        failures.append(f"branch per lease: {lease_branch(5, 2)} was not cut")
    return failures


def test_explicit_branch_is_kept(env: Env) -> list[str]:
    """A branch given on the command line is the branch the lane works on."""
    failures = []
    result = env.spawn(5, extra=("--branch", "custom"))
    if result.returncode != 0:
        return [f"explicit branch: the spawn failed: "
                f"{result.stderr.strip()!r}"]
    if lease_row(env, 1).get("branch") != "custom":
        failures.append(f"explicit branch: the lease holds "
                        f"{lease_row(env, 1).get('branch')!r}, not 'custom'")
    if not branch_exists(env, "custom"):
        failures.append("explicit branch: custom was not cut")
    if branch_exists(env, lease_branch(5, 1)):
        failures.append("explicit branch: the default was cut as well")
    return failures


def test_finish_merged(env: Env) -> list[str]:
    """A merged lane comes down: window, worktree, branch, caches, lease."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish merged: the spawn failed"]
    worktree = lane_worktree(env, 5)
    result = env.run("finish", "1")
    if result.returncode != 0:
        return [f"finish merged: the finish failed: {result.stderr.strip()!r}"]
    if "tooling-5" in (env.sockets / "windows").read_text():
        failures.append("finish merged: the window is still open")
    if worktree.exists():
        failures.append("finish merged: the worktree is still there")
    if branch_exists(env, lease_branch(5, 1)):
        failures.append("finish merged: the branch is still there")
    if "remote-prune --prune --tree tooling_5" not in env.log("calls.log"):
        failures.append(f"finish merged: the builder caches were not pruned "
                        f"under the tree's name: {env.log('calls.log')!r}")
    leases = env.leases()
    if not leases or leases[0]["state"] != "released":
        failures.append(f"finish merged: the lease was not released: {leases}")
    elif leases[0].get("outcome") != "merged":
        failures.append(f"finish merged: the lane was not recorded as "
                        f"merged: {leases[0]}")
    if "--remove-label" not in env.log("gh.log"):
        failures.append("finish merged: the label was not taken off")
    return failures


def test_finish_tracking_ref(env: Env) -> list[str]:
    """A merged lane whose remote branch is gone takes its tracking ref too.

    Another lane's tracking ref stays: a prune that dropped every stale
    ref in the clone would take other lanes' work with it.
    """
    failures = []
    head = spawn_merged(env, 5)
    if not head:
        return ["finish tracking ref: the spawn failed"]
    branch = lease_branch(5, 1)
    subprocess.run(["git", "-C", str(env.clone), "push", "-q", "origin",
                    branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(env.origin), "update-ref", "-d",
                    f"refs/heads/{branch}"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(env.clone), "update-ref",
                    "refs/remotes/origin/other", head], check=True,
                   capture_output=True)
    refs = git_out(env.clone, "for-each-ref", "--format=%(refname)",
                   "refs/remotes/origin")
    if f"refs/remotes/origin/{branch}" not in refs:
        return [f"finish tracking ref: the clone carries no tracking ref: "
                f"{refs}"]
    result = env.run("finish", "1")
    if result.returncode != 0:
        return [f"finish tracking ref: the finish failed: "
                f"{result.stderr.strip()!r}"]
    refs = git_out(env.clone, "for-each-ref", "--format=%(refname)",
                   "refs/remotes/origin")
    if f"refs/remotes/origin/{branch}" in refs:
        failures.append("finish tracking ref: the tracking ref of the "
                        "finished branch is still there")
    if "refs/remotes/origin/other" not in refs:
        failures.append(f"finish tracking ref: another lane's tracking ref "
                        f"was dropped: {refs}")
    return failures


def test_finish_processes(env: Env) -> list[str]:
    """A process still working in the lane's worktree goes with the lane."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish processes: the spawn failed"]
    inside = subprocess.Popen(["sleep", "600"], cwd=str(lane_worktree(env, 5)),
                              start_new_session=True)
    elsewhere = subprocess.Popen(["sleep", "600"], cwd=str(env.tmp),
                                 start_new_session=True)
    try:
        result = env.run("finish", "1")
        if result.returncode != 0:
            return [f"finish processes: the finish failed: "
                    f"{result.stderr.strip()!r}"]
        if inside.poll() is None:
            failures.append("finish processes: the process working in the "
                            "worktree is still running")
        if str(inside.pid) not in result.stdout:
            failures.append(f"finish processes: the process was not reported: "
                            f"{result.stdout!r}")
        if elsewhere.poll() is not None:
            failures.append("finish processes: a process outside the worktree "
                            "was stopped")
    finally:
        for process in (inside, elsewhere):
            if process.poll() is None:
                process.kill()
    return failures


def untouched(env: Env, issue: int, failures: list[str], why: str) -> None:
    """Nothing about the lane was touched."""
    if not lane_worktree(env, issue).exists():
        failures.append(f"{why}: the worktree is gone")
    if not branch_exists(env, lease_branch(issue, 1)):
        failures.append(f"{why}: the branch is gone")
    if f"tooling-{issue}" not in (env.sockets / "windows").read_text():
        failures.append(f"{why}: the window was closed")
    leases = env.leases()
    if not leases or leases[0]["state"] == "released":
        failures.append(f"{why}: the lease was released")
    if "--remove-label" in env.log("gh.log"):
        failures.append(f"{why}: the label was taken off")
    if "remote-prune" in env.log("calls.log"):
        failures.append(f"{why}: the builder caches were pruned")


def test_finish_open_pr(env: Env) -> list[str]:
    """An open pull request leaves the lane alone.

    The lane pushed the branch the pull request hangs off, so it holds
    work the remote carries.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish open pr: the spawn failed"]
    head = git_out(lane_worktree(env, 5), "rev-parse", "HEAD")
    subprocess.run(["git", "-C", str(env.clone), "push", "-q", "origin",
                    lease_branch(5, 1)], check=True, capture_output=True)
    set_pr(env, lease_branch(5, 1), 12, "OPEN", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish open pr: the lane was taken down with an "
                        "open pull request")
    elif "OPEN" not in result.stderr:
        failures.append(f"finish open pr: the refusal did not name the pull "
                        f"request's state: {result.stderr.strip()!r}")
    untouched(env, 5, failures, "finish open pr")
    return failures


def test_finish_busy(env: Env) -> list[str]:
    """A lane that is still working is left alone."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish busy: the spawn failed"]
    env.set_pane("tooling-5", HERMES_BUSY)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish busy: the lane was taken down while it was "
                        "still working")
    elif "busy" not in result.stderr:
        failures.append(f"finish busy: the refusal did not name the state: "
                        f"{result.stderr.strip()!r}")
    untouched(env, 5, failures, "finish busy")
    return failures


def test_finish_dirty(env: Env) -> list[str]:
    """A worktree with changes in it is left alone."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish dirty: the spawn failed"]
    worktree = lane_worktree(env, 5)
    (worktree / "notes").write_text("work in progress\n")
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish dirty: the lane was taken down with changes "
                        "in the worktree")
    elif str(worktree) not in result.stderr:
        failures.append(f"finish dirty: the refusal did not name the dirty "
                        f"worktree: {result.stderr.strip()!r}")
    untouched(env, 5, failures, "finish dirty")
    return failures


def test_finish_head_mismatch(env: Env) -> list[str]:
    """A worktree that is ahead of the pull request's head is refused."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish head mismatch: the spawn failed"]
    worktree = lane_worktree(env, 5)
    subprocess.run(["git", "-C", str(worktree), "-c", "user.email=t@example.com",
                    "-c", "user.name=T", "commit", "--allow-empty", "-q",
                    "-m", "wip"], check=True, capture_output=True)
    ahead = git_out(worktree, "rev-parse", "HEAD")
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish head mismatch: the lane was taken down with "
                        "commits the pull request does not carry")
    elif ahead not in result.stderr:
        failures.append(f"finish head mismatch: the refusal did not name the "
                        f"head it found: {result.stderr.strip()!r}")
    untouched(env, 5, failures, "finish head mismatch")
    return failures


def test_finish_no_pr(env: Env) -> list[str]:
    """A lane that holds nothing and opened no pull request comes down.

    The lane holds nothing: no commit beyond its base, no branch on the
    remote, a clean worktree. Nothing to lose, so the lane goes down
    (#331).
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish no pr: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "1")
    if result.returncode != 0:
        return [f"finish no pr: the finish failed: {result.stderr.strip()!r}"]
    if lane_worktree(env, 5).exists():
        failures.append("finish no pr: the worktree is still there")
    if branch_exists(env, lease_branch(5, 1)):
        failures.append("finish no pr: the branch is still there")
    row = lease_row(env, 1)
    if row.get("state") != "released":
        failures.append(f"finish no pr: the lease was not released: {row}")
    elif row.get("outcome") != "released":
        failures.append(f"finish no pr: the lane was not recorded as "
                        f"released: {row}")
    return failures


def test_finish_review_lane(env: Env) -> list[str]:
    """A review lane that holds nothing comes down (#331).

    The lane was leased on the number of the pull request under review,
    so the lookup finds that pull request, and the pull request belongs
    to someone else. The lane holds nothing: no commit beyond its base,
    no branch on the remote, a clean worktree. With no pull request of
    its own to wait for, the lane comes down, and the branch under
    review stays.
    """
    failures = []
    if not spawn_review(env, 330, 330):
        return ["finish review lane: the spawn failed"]
    result = env.run("finish", "1")
    if result.returncode != 0:
        return [f"finish review lane: the finish failed: "
                f"{result.stderr.strip()!r}"]
    if lane_worktree(env, 330).exists():
        failures.append("finish review lane: the worktree is still there")
    if branch_exists(env, lease_branch(330, 1)):
        failures.append("finish review lane: the lane's branch is still "
                        "there")
    if not branch_exists(env, "review/330"):
        failures.append("finish review lane: the branch under review was "
                        "deleted")
    row = lease_row(env, 1)
    if row.get("state") != "released":
        failures.append(f"finish review lane: the lease was not released: "
                        f"{row}")
    elif row.get("outcome") != "released":
        failures.append(f"finish review lane: the lane was not recorded as "
                        f"released: {row}")
    return failures


def test_finish_review_lane_dirty(env: Env) -> list[str]:
    """A review lane with changes in its worktree is left alone.

    The worktree holds work the lane never pushed, and there is nowhere
    else to keep it.
    """
    failures = []
    if not spawn_review(env, 330, 330):
        return ["finish review lane dirty: the spawn failed"]
    worktree = lane_worktree(env, 330)
    (worktree / "notes").write_text("work in progress\n")
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish review lane dirty: the lane was taken down "
                        "with changes in the worktree")
    elif "ERR worktree:" not in result.stderr:
        failures.append("finish review lane dirty: the refusal did not name "
                        f"the worktree: {result.stderr.strip()!r}")
    untouched(env, 330, failures, "finish review lane dirty")
    return failures


def test_finish_review_lane_commits(env: Env) -> list[str]:
    """A review lane that committed and did not push is left alone.

    The commit is in the worktree and nowhere else: taking the lane
    down would take it with it.
    """
    failures = []
    if not spawn_review(env, 330, 330):
        return ["finish review lane commits: the spawn failed"]
    worktree = lane_worktree(env, 330)
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "wip"], check=True,
                   capture_output=True)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish review lane commits: the lane was taken "
                        "down with a commit it never pushed")
    elif "OPEN" not in result.stderr:
        failures.append("finish review lane commits: the refusal did not "
                        f"name the pull request's state: "
                        f"{result.stderr.strip()!r}")
    untouched(env, 330, failures, "finish review lane commits")
    return failures


def test_finish_detached_head_commit(env: Env) -> list[str]:
    """A lane that committed and left its head behind is left alone.

    The commit is on the lane's branch and nowhere else, and the
    cleanup deletes that branch: taking the lane down would take the
    commit with it.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish detached head: the spawn failed"]
    worktree = lane_worktree(env, 5)
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "wip"], check=True,
                   capture_output=True)
    ahead = git_out(worktree, "rev-parse", "HEAD")
    base = git_out(env.clone, "rev-parse", "origin/main")
    subprocess.run(["git", "-C", str(worktree), "checkout", "-q", "--detach",
                    base], check=True, capture_output=True)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish detached head: the lane was taken down with "
                        "a commit on its branch")
    elif lease_branch(5, 1) not in result.stderr:
        failures.append("finish detached head: the refusal did not name the "
                        f"branch: {result.stderr.strip()!r}")
    if not lane_worktree(env, 5).exists():
        failures.append("finish detached head: the worktree is gone")
    if git_out(env.clone, "rev-parse", lease_branch(5, 1)) != ahead:
        failures.append("finish detached head: the branch lost its commit")
    if "tooling-5" not in (env.sockets / "windows").read_text():
        failures.append("finish detached head: the window was closed")
    row = lease_row(env, 1)
    if row.get("state") == "released":
        failures.append(f"finish detached head: the lease was released: "
                        f"{row}")
    return failures


def test_finish_renamed_branch_away(env: Env) -> list[str]:
    """A lane that renamed its branch away is left alone.

    The branch the cleanup would delete is gone, and the commit is on
    the branch the lane renamed it to: the finish refuses before it
    removes anything.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish renamed away: the spawn failed"]
    worktree = lane_worktree(env, 5)
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "wip"], check=True,
                   capture_output=True)
    ahead = git_out(worktree, "rev-parse", "HEAD")
    subprocess.run(["git", "-C", str(worktree), "branch", "-q", "-m", "away"],
                   check=True, capture_output=True)
    base = git_out(env.clone, "rev-parse", "origin/main")
    subprocess.run(["git", "-C", str(worktree), "checkout", "-q", "-b",
                    "scratch", base], check=True, capture_output=True)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish renamed away: the lane was taken down with "
                        "its branch renamed away")
    elif lease_branch(5, 1) not in result.stderr:
        failures.append("finish renamed away: the refusal did not name the "
                        f"branch: {result.stderr.strip()!r}")
    if not lane_worktree(env, 5).exists():
        failures.append("finish renamed away: the worktree is gone")
    if git_out(env.clone, "rev-parse", "away") != ahead:
        failures.append("finish renamed away: the renamed branch lost its "
                        "commit")
    if "tooling-5" not in (env.sockets / "windows").read_text():
        failures.append("finish renamed away: the window was closed")
    row = lease_row(env, 1)
    if row.get("state") == "released":
        failures.append(f"finish renamed away: the lease was released: "
                        f"{row}")
    return failures


def test_finish_busy_review_lane(env: Env) -> list[str]:
    """A lane that is still working is left alone.

    The lane holds nothing, but it is running: it may be about to hold
    something.
    """
    failures = []
    if not spawn_review(env, 330, 330):
        return ["finish busy review lane: the spawn failed"]
    env.set_pane("tooling-330", HERMES_BUSY)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish busy review lane: the lane was taken down "
                        "while it was still working")
    elif "ERR state:" not in result.stderr:
        failures.append("finish busy review lane: the refusal did not name "
                        f"the state: {result.stderr.strip()!r}")
    untouched(env, 330, failures, "finish busy review lane")
    return failures


def test_finish_busy_dirty_review_lane(env: Env) -> list[str]:
    """A busy lane is refused as busy, whatever its worktree holds.

    The lane is still working, so it is refused as busy before its
    worktree is judged.
    """
    failures = []
    if not spawn_review(env, 330, 330):
        return ["finish busy dirty review lane: the spawn failed"]
    (lane_worktree(env, 330) / "notes").write_text("work in progress\n")
    env.set_pane("tooling-330", HERMES_BUSY)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish busy dirty review lane: the lane was taken "
                        "down while it was still working")
    elif "ERR state:" not in result.stderr:
        failures.append("finish busy dirty review lane: the refusal did not "
                        f"name the state: {result.stderr.strip()!r}")
    untouched(env, 330, failures, "finish busy dirty review lane")
    return failures


def test_finish_closed_pr(env: Env) -> list[str]:
    """A closed pull request is refused without `--abandon`.

    The lane holds nothing, but a closed pull request is taken down
    with `lane finish --abandon`, and that is the operator's call.
    """
    failures = []
    if not spawn_review(env, 330, 330, state="CLOSED"):
        return ["finish closed pr: the spawn failed"]
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish closed pr: the lane was taken down with a "
                        "closed pull request")
    elif "ERR pr:" not in result.stderr or "CLOSED" not in result.stderr:
        failures.append("finish closed pr: the refusal did not name the "
                        f"pull request's state: {result.stderr.strip()!r}")
    untouched(env, 330, failures, "finish closed pr")
    return failures


def test_finish_unresolvable_base(env: Env) -> list[str]:
    """A lane whose base cannot be resolved is left alone.

    The base is what says what the lane holds, and a base nobody can
    resolve proves nothing: the lane is refused, and its branch and
    worktree are left standing.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish unresolvable base: the spawn failed"]
    worktree = lane_worktree(env, 5)
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "wip"], check=True,
                   capture_output=True)
    ahead = git_out(worktree, "rev-parse", "HEAD")
    base = git_out(env.clone, "rev-parse", "origin/main")
    subprocess.run(["git", "-C", str(worktree), "reset", "-q", "--hard", base],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(env.clone), "update-ref", "-d",
                    "refs/remotes/origin/main"], check=True,
                   capture_output=True)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "1")
    if result.returncode == 0:
        failures.append("finish unresolvable base: the lane was taken down "
                        "with a base nobody can resolve")
    elif lease_branch(5, 1) not in result.stderr:
        failures.append("finish unresolvable base: the refusal did not name "
                        f"the branch: {result.stderr.strip()!r}")
    if not lane_worktree(env, 5).exists():
        failures.append("finish unresolvable base: the worktree is gone")
    if not branch_exists(env, lease_branch(5, 1)):
        failures.append("finish unresolvable base: the branch is gone")
    if git_out(env.clone, "rev-parse",
               f"{lease_branch(5, 1)}@{{1}}") != ahead:
        failures.append("finish unresolvable base: the branch lost its "
                        "commit")
    if "tooling-5" not in (env.sockets / "windows").read_text():
        failures.append("finish unresolvable base: the window was closed")
    row = lease_row(env, 1)
    if row.get("state") == "released":
        failures.append(f"finish unresolvable base: the lease was released: "
                        f"{row}")
    return failures


def test_finish_merged_holding_work(env: Env) -> list[str]:
    """A merged lane that pushed its work comes down as merged.

    The lane holds work the remote carries, so it is a merged lane and
    not a lane that holds nothing: the ending it records is the one it
    had.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish merged holding work: the spawn failed"]
    worktree = lane_worktree(env, 5)
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "work"], check=True,
                   capture_output=True)
    head = git_out(worktree, "rev-parse", "HEAD")
    branch = lease_branch(5, 1)
    subprocess.run(["git", "-C", str(env.clone), "push", "-q", "origin",
                    branch], check=True, capture_output=True)
    set_pr(env, branch, 21, "MERGED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "1")
    if result.returncode != 0:
        return [f"finish merged holding work: the finish failed: "
                f"{result.stderr.strip()!r}"]
    if worktree.exists():
        failures.append("finish merged holding work: the worktree is still "
                        "there")
    row = lease_row(env, 1)
    if row.get("state") != "released":
        failures.append(f"finish merged holding work: the lease was not "
                        f"released: {row}")
    elif row.get("outcome") != "merged":
        failures.append(f"finish merged holding work: the lane was not "
                        f"recorded as merged: {row}")
    return failures


def test_finish_merged_leaves_a_review_lane(env: Env) -> list[str]:
    """The `--merged` sweep leaves a review lane alone.

    A sweep takes down the lanes whose pull requests merged. A review
    still running is none of them, so the sweep leaves a lane holding
    nothing alone as well.
    """
    failures = []
    if not spawn_review(env, 330, 330):
        return ["finish merged review lane: the spawn failed"]
    result = env.run("finish", "--merged", extra={"LANE_SESSION": "coord-a"})
    if result.returncode != 0:
        failures.append(f"finish merged review lane: the sweep failed: "
                        f"{result.stderr.strip()!r}")
    if not lane_worktree(env, 330).exists():
        failures.append("finish merged review lane: the worktree is gone")
    if not branch_exists(env, lease_branch(330, 1)):
        failures.append("finish merged review lane: the lane's branch is "
                        "gone")
    row = lease_row(env, 1)
    if row.get("state") == "released":
        failures.append(f"finish merged review lane: the lease was "
                        f"released: {row}")
    return failures


def test_finish_renamed_branch(env: Env) -> list[str]:
    """A pull request pushed from a renamed branch finishes the lane (#292).

    The recorded branch carries none; the worktree's own branch carries
    the merged one. The rename is a real `git branch -m`, so the
    recorded name is gone by the time finish cleans up.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish renamed branch: the spawn failed"]
    worktree = lane_worktree(env, 5)
    head = git_out(worktree, "rev-parse", "HEAD")
    renamed = "lane/158a-backup-restore"
    subprocess.run(["git", "-C", str(worktree), "branch", "-q", "-m",
                    renamed], check=True, capture_output=True)
    set_pr(env, renamed, 14, "MERGED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    leases = env.leases()
    if not leases or leases[0].get("pr") != 14:
        failures.append(f"finish renamed branch: the list's PR column did "
                        f"not show the renamed branch's pull request: "
                        f"{leases}")
    result = env.run("finish", "1")
    if result.returncode != 0:
        failures.append(f"finish renamed branch: the finish failed: "
                        f"{result.stderr.strip()!r}")
        return failures
    if worktree.exists():
        failures.append("finish renamed branch: the worktree is still there")
    if branch_exists(env, lease_branch(5, 1)):
        failures.append("finish renamed branch: the branch is still there")
    if branch_exists(env, renamed):
        failures.append("finish renamed branch: the renamed branch is still "
                        "there")
    if "remote-prune --prune --tree tooling_5" not in env.log("calls.log"):
        failures.append(f"finish renamed branch: the builder caches were not "
                        f"pruned: {env.log('calls.log')!r}")
    leases = env.leases()
    if not leases or leases[0]["state"] != "released":
        failures.append(f"finish renamed branch: the lease was not released: "
                        f"{leases}")
    elif leases[0].get("outcome") != "merged":
        failures.append(f"finish renamed branch: the lease was not recorded "
                        f"finished as merged: {leases[0]}")
    return failures


def test_finish_abandon_renamed_branch(env: Env) -> list[str]:
    """`--abandon` takes a renamed branch down too.

    The remote-branch lookup and the cleanup follow the branch the
    closed pull request hangs off, not the name the spawn recorded.
    """
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish abandon renamed branch: the spawn failed"]
    worktree = lane_worktree(env, 5)
    head = git_out(worktree, "rev-parse", "HEAD")
    renamed = "lane/158a-backup-restore"
    subprocess.run(["git", "-C", str(worktree), "branch", "-q", "-m",
                    renamed], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(env.clone), "push", "-q", "origin",
                    renamed], check=True, capture_output=True)
    set_pr(env, renamed, 15, "CLOSED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "--abandon", "1")
    if result.returncode != 0:
        failures.append(f"finish abandon renamed branch: the finish failed: "
                        f"{result.stderr.strip()!r}")
        return failures
    if worktree.exists():
        failures.append("finish abandon renamed branch: the worktree is "
                        "still there")
    if branch_exists(env, renamed):
        failures.append("finish abandon renamed branch: the renamed branch "
                        "is still there")
    if not git_out(env.clone, "ls-remote", "origin",
                   f"refs/heads/{renamed}"):
        failures.append("finish abandon renamed branch: the remote branch "
                        "was deleted")
    leases = env.leases()
    if not leases or leases[0]["state"] != "released":
        failures.append(f"finish abandon renamed branch: the lease was not "
                        f"released: {leases}")
    return failures


def test_finish_abandon(env: Env) -> list[str]:
    """A closed pull request takes the lane down and keeps the branch."""
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish abandon: the spawn failed"]
    worktree = lane_worktree(env, 5)
    head = git_out(worktree, "rev-parse", "HEAD")
    branch = lease_branch(5, 1)
    subprocess.run(["git", "-C", str(env.clone), "push", "-q", "origin",
                    branch], check=True, capture_output=True)
    set_pr(env, branch, 13, "CLOSED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "--abandon", "1")
    if result.returncode != 0:
        return [f"finish abandon: the finish failed: {result.stderr.strip()!r}"]
    if worktree.exists():
        failures.append("finish abandon: the worktree is still there")
    if branch_exists(env, branch):
        failures.append("finish abandon: the local branch is still there")
    if not git_out(env.clone, "ls-remote", "origin", f"refs/heads/{branch}"):
        failures.append("finish abandon: the remote branch was deleted")
    leases = env.leases()
    if not leases or leases[0]["state"] != "released":
        failures.append(f"finish abandon: the lease was not released: {leases}")
    return failures


def test_finish_abandon_ahead(env: Env) -> list[str]:
    """A lane ahead of the remote branch is left alone."""
    failures = []
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return ["finish abandon ahead: the spawn failed"]
    worktree = lane_worktree(env, 5)
    head = git_out(worktree, "rev-parse", "HEAD")
    branch = lease_branch(5, 1)
    subprocess.run(["git", "-C", str(env.clone), "push", "-q", "origin",
                    branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(worktree), "-c", "user.email=t@example.com",
                    "-c", "user.name=T", "commit", "--allow-empty", "-q",
                    "-m", "wip"], check=True, capture_output=True)
    ahead = git_out(worktree, "rev-parse", "HEAD")
    set_pr(env, branch, 13, "CLOSED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "--abandon", "1")
    if result.returncode == 0:
        failures.append("finish abandon ahead: the lane was taken down with "
                        "work the remote does not carry")
    elif ahead not in result.stderr:
        failures.append(f"finish abandon ahead: the refusal did not name the "
                        f"head it found: {result.stderr.strip()!r}")
    untouched(env, 5, failures, "finish abandon ahead")
    return failures


def test_finish_abandon_merged(env: Env) -> list[str]:
    """`--abandon` on a merged pull request points at the plain finish."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish abandon merged: the spawn failed"]
    result = env.run("finish", "--abandon", "1")
    if result.returncode == 0:
        failures.append("finish abandon merged: a merged pull request was "
                        "abandoned")
    elif "lane finish" not in result.stderr:
        failures.append(f"finish abandon merged: the refusal did not point "
                        f"at the plain finish: {result.stderr.strip()!r}")
    untouched(env, 5, failures, "finish abandon merged")
    return failures


def test_finish_prune_fails(env: Env) -> list[str]:
    """A prune that fails is reported, and the lane still comes down."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish prune fails: the spawn failed"]
    (env.data / "fail_remote_prune").write_text("")
    result = env.run("finish", "1")
    if result.returncode != 0:
        failures.append(f"finish prune fails: the finish failed: "
                        f"{result.stderr.strip()!r}")
    if "caches" not in result.stderr:
        failures.append(f"finish prune fails: the failure was not reported: "
                        f"{result.stderr.strip()!r}")
    if lane_worktree(env, 5).exists():
        failures.append("finish prune fails: the worktree is still there")
    leases = env.leases()
    if not leases or leases[0]["state"] != "released":
        failures.append(f"finish prune fails: the lease was not released: "
                        f"{leases}")
    return failures


def test_finish_prune_in_the_clone(env: Env) -> list[str]:
    """A finish started outside the repository still prunes the caches.

    The prune reads the repository it runs in, so it runs in the clone
    the lease names.
    """
    failures = []
    if not spawn_merged(env, 5):
        return ["finish prune in the clone: the spawn failed"]
    outside = env.tmp / "outside"
    outside.mkdir()
    result = env.run("finish", "1", cwd=outside)
    if result.returncode != 0:
        return [f"finish prune in the clone: the finish failed: "
                f"{result.stderr.strip()!r}"]
    calls = prune_calls(env)
    clone = os.path.realpath(str(env.clone))
    if calls.get("tooling_5") != clone:
        failures.append(f"finish prune in the clone: the prune ran in "
                        f"{calls.get('tooling_5')!r} rather than in the "
                        f"lease's clone {clone!r}")
    return failures


def test_finish_merged_prunes_each_clone(env: Env) -> list[str]:
    """Two lanes in two clones: each prune runs in its own lease's clone."""
    failures = []
    second = env.tmp / "second"
    second.mkdir()
    other_clone = make_origin(second)
    cfg = env.default_config()
    cfg["repos"]["stickythistle/other"] = {"clone": str(other_clone)}
    env.write_config(cfg)
    if not spawn_merged(env, 5):
        return ["finish merged clones: the first spawn failed"]
    spawn = env.spawn(9, repo="stickythistle/other")
    if spawn.returncode != 0:
        return [f"finish merged clones: the second spawn failed: "
                f"{spawn.stderr.strip()!r}"]
    other_worktree = env.worktree_root / "other-9"
    head = git_out(other_worktree, "rev-parse", "HEAD")
    set_pr(env, lease_branch(9, 2), 19, "MERGED", head)
    env.set_pane("other-9", HERMES_IDLE)
    result = env.run("finish", "--merged", extra={"LANE_SESSION": "coord-a"})
    if result.returncode != 0:
        return [f"finish merged clones: the finish failed: "
                f"{result.stderr.strip()!r}"]
    calls = prune_calls(env)
    wanted = {"tooling_5": os.path.realpath(str(env.clone)),
              "other_9": os.path.realpath(str(other_clone))}
    for tree, clone in wanted.items():
        if calls.get(tree) != clone:
            failures.append(f"finish merged clones: the prune for {tree} ran "
                            f"in {calls.get(tree)!r} rather than in {clone!r}")
    return failures


def test_finish_merged_lanes(env: Env) -> list[str]:
    """`--merged` takes down every lane whose pull request merged."""
    failures = []
    for issue in (5, 6, 7):
        if not spawn_merged(env, issue, number=10 + issue):
            return [f"finish merged lanes: the spawn for {issue} failed"]
    set_pr(env, lease_branch(7, 3), 17, "OPEN",
           git_out(lane_worktree(env, 7), "rev-parse", "HEAD"))
    result = env.run("finish", "--merged", extra={"LANE_SESSION": "coord-a"})
    if result.returncode != 0:
        failures.append(f"finish merged lanes: the finish failed: "
                        f"{result.stderr.strip()!r}")
    for number, issue in enumerate((5, 6), start=1):
        if lane_worktree(env, issue).exists():
            failures.append(f"finish merged lanes: the worktree for {issue} "
                            f"is still there")
        if branch_exists(env, lease_branch(issue, number)):
            failures.append(f"finish merged lanes: the branch for {issue} is "
                            f"still there")
    if not lane_worktree(env, 7).exists():
        failures.append("finish merged lanes: the open lane's worktree is gone")
    if not branch_exists(env, lease_branch(7, 3)):
        failures.append("finish merged lanes: the open lane's branch is gone")
    leases = {lease["id"]: lease for lease in env.leases()}
    for number in (1, 2):
        if leases.get(number, {}).get("state") != "released":
            failures.append(f"finish merged lanes: lease {number} was not "
                            f"released: {leases}")
    if leases.get(3, {}).get("state") == "released":
        failures.append("finish merged lanes: the open lane was released")
    return failures


def test_finish_merged_only_the_callers_session(env: Env) -> list[str]:
    """`--merged` takes down only the caller's session's merged lanes."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish merged session: the caller's spawn failed"]
    if not spawn_merged(env, 6, number=13, session="coord-b"):
        return ["finish merged session: the other session's spawn failed"]
    result = env.run("finish", "--merged", extra={"LANE_SESSION": "coord-a"})
    if result.returncode != 0:
        failures.append(f"finish merged session: the finish failed: "
                        f"{result.stderr.strip()!r}")
    if lane_worktree(env, 5).exists():
        failures.append("finish merged session: the caller's worktree is "
                        "still there")
    if not lane_worktree(env, 6).exists():
        failures.append("finish merged session: the other session's "
                        "worktree is gone")
    if not branch_exists(env, lease_branch(6, 2)):
        failures.append("finish merged session: the other session's branch "
                        "is gone")
    leases = {lease["id"]: lease for lease in env.leases()}
    if leases.get(1, {}).get("state") != "released":
        failures.append(f"finish merged session: the caller's lease was not "
                        f"released: {leases}")
    if leases.get(2, {}).get("state") == "released":
        failures.append("finish merged session: the other session's lease "
                        "was released")
    # Every session's lanes only when the caller says so.
    result = env.run("finish", "--merged", "--all-sessions")
    if result.returncode != 0:
        failures.append(f"finish merged session: the all-session sweep "
                        f"failed: {result.stderr.strip()!r}")
    if lane_worktree(env, 6).exists():
        failures.append("finish merged session: the all-session sweep left "
                        "the other session's worktree")
    return failures


def test_finish_merged_refusals(env: Env) -> list[str]:
    """A lease and `--merged` together, and a sweep with no session."""
    failures = []
    if not spawn_merged(env, 5):
        return ["finish refusals: the spawn failed"]
    both = env.run("finish", "1", "--merged")
    if both.returncode != 2:
        failures.append(f"finish refusals: a lease and --merged was not "
                        f"refused with exit 2: {both.returncode} "
                        f"{both.stderr.strip()!r}")
    if "--merged" not in both.stderr:
        failures.append(f"finish refusals: the refusal did not say what "
                        f"clashed: {both.stderr.strip()!r}")
    leases = env.leases()
    if leases and leases[0]["state"] == "released":
        failures.append("finish refusals: the refused lease was taken down")
    if not lane_worktree(env, 5).exists():
        failures.append("finish refusals: the refused lane's worktree is gone")
    # The sweep covers every session, so it refuses to guess whose.
    unclaimed = env.run("finish", "--merged")
    if unclaimed.returncode == 0:
        failures.append(f"finish refusals: the sweep ran with no session: "
                        f"{unclaimed.stderr.strip()!r}")
    if "LANE_SESSION" not in unclaimed.stderr:
        failures.append(f"finish refusals: the refusal did not name "
                        f"LANE_SESSION: {unclaimed.stderr.strip()!r}")
    leases = env.leases()
    if leases and leases[0]["state"] == "released":
        failures.append("finish refusals: the refused sweep took the lane "
                        "down")
    return failures


def test_list_pr(env: Env) -> list[str]:
    """The list says which lanes are finished."""
    failures = []
    if not spawn_merged(env, 5):
        return ["list pr: the spawn failed"]
    spawn = env.spawn(6)
    if spawn.returncode != 0:
        return ["list pr: the second spawn failed"]
    set_pr(env, lease_branch(6, 2), 21, "OPEN",
           git_out(lane_worktree(env, 6), "rev-parse", "HEAD"))
    env.set_pane("tooling-6", HERMES_IDLE)
    leases = {lease["id"]: lease for lease in env.leases()}
    if leases.get(1, {}).get("pr") != 12:
        failures.append(f"list pr: the merged lane does not show its pull "
                        f"request: {leases}")
    if leases.get(1, {}).get("pr_state") != "MERGED":
        failures.append(f"list pr: the merged lane does not read as merged: "
                        f"{leases}")
    if leases.get(2, {}).get("pr") != 21:
        failures.append(f"list pr: the open lane does not show its pull "
                        f"request: {leases}")
    if leases.get(2, {}).get("pr_state") != "OPEN":
        failures.append(f"list pr: the open lane does not read as open: "
                        f"{leases}")
    listing = env.run("list")
    if "MERGED" not in listing.stdout:
        failures.append(f"list pr: the list does not show the pull request's "
                        f"state: {listing.stdout!r}")
    return failures


def test_list_hides_the_released_lanes(env: Env) -> list[str]:
    """The list shows the lanes that are live, and `--all` the ones that ended.

    The record keeps every lease, and a list that carries them all
    buries the lane that is running.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["list released: the spawn failed"]
    if env.spawn(6).returncode != 0:
        return ["list released: the second spawn failed"]
    released = env.run("release", "1")
    if released.returncode != 0:
        return [f"list released: the release failed: "
                f"{released.stderr.strip()!r}"]
    listing = env.run("list")
    if listing.returncode != 0:
        failures.append(f"list released: the list failed: "
                        f"{listing.stderr.strip()!r}")
    if "tooling-5" in listing.stdout:
        failures.append(f"list released: the released lane is shown: "
                        f"{listing.stdout!r}")
    if "tooling-6" not in listing.stdout:
        failures.append(f"list released: the live lane is not shown: "
                        f"{listing.stdout!r}")
    rows = lease_rows(env.run("list", "--json"))
    if [row["id"] for row in rows] != [2]:
        failures.append(f"list released: the JSON list carries more than the "
                        f"live lane: {rows!r}")
    listing = env.run("list", "--all")
    if "tooling-5" not in listing.stdout or "tooling-6" not in listing.stdout:
        failures.append(f"list released: `--all` does not show both lanes: "
                        f"{listing.stdout!r}")
    rows = lease_rows(env.run("list", "--json", "--all"))
    if [row["id"] for row in rows] != [1, 2]:
        failures.append(f"list released: `--all` does not show both leases "
                        f"in JSON: {rows!r}")
    states = {row["id"]: row["state"] for row in rows}
    if states.get(1) != "released":
        failures.append(f"list released: the ended lease does not read as "
                        f"released: {states!r}")
    return failures


def test_list_with_no_live_lane(env: Env) -> list[str]:
    """A list with no live lane prints its header and no rows."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["list no live: the spawn failed"]
    released = env.run("release", "1")
    if released.returncode != 0:
        return [f"list no live: the release failed: "
                f"{released.stderr.strip()!r}"]
    listing = env.run("list")
    if listing.returncode != 0:
        failures.append(f"list no live: the list failed: "
                        f"{listing.stderr.strip()!r}")
    if "REPO#ISSUE" not in listing.stdout:
        failures.append(f"list no live: the list has no header: "
                        f"{listing.stdout!r}")
    if "tooling-5" in listing.stdout:
        failures.append(f"list no live: the released lane is shown: "
                        f"{listing.stdout!r}")
    if lease_rows(env.run("list", "--json")):
        failures.append("list no live: the JSON list carries a lease")
    return failures


def test_list_shows_a_stopped_lane(env: Env) -> list[str]:
    """A stopped lane is shown: only the released lanes are left out."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["list stopped: the spawn failed"]
    stop_lane(env, 5)
    listing = env.run("list")
    if listing.returncode != 0:
        failures.append(f"list stopped: the list failed: "
                        f"{listing.stderr.strip()!r}")
    if "tooling-5" not in listing.stdout:
        failures.append(f"list stopped: the stopped lane is not shown: "
                        f"{listing.stdout!r}")
    rows = lease_rows(env.run("list", "--json"))
    if [row["id"] for row in rows] != [1]:
        failures.append(f"list stopped: the JSON list does not carry the "
                        f"stopped lane: {rows!r}")
    if rows and rows[0]["state"] != "stopped":
        failures.append(f"list stopped: the lane does not read as stopped: "
                        f"{rows!r}")
    return failures


def test_pr_created_before_the_lease(env: Env) -> list[str]:
    """A lease reports only a pull request opened after it.

    A lease that takes up a branch name an earlier lane used would
    otherwise report that lane's pull request as its own, a merged one
    included.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["pr before lease: the first spawn failed"]
    released = env.run("release", "1")
    if released.returncode != 0:
        return [f"pr before lease: the release failed: "
                f"{released.stderr.strip()!r}"]
    # The lane is handed a branch an earlier lane used, which the
    # default stopped handing out: the lookup still has to see past the
    # pull request that came with it.
    second = env.spawn(5, extra=("--branch", "lane/5", "--worktree",
                                 str(env.worktree_root / "tooling-5-part-2")))
    if second.returncode != 0:
        return [f"pr before lease: the second spawn failed: "
                f"{second.stderr.strip()!r}"]
    opened = lease_row(env, 2)["created_at"]
    head = git_out(env.clone, "rev-parse", "HEAD")
    set_pr(env, "lane/5", 12, "MERGED", head, created=opened - 3600)
    leases = {lease["id"]: lease for lease in env.leases()}
    if leases.get(2, {}).get("pr") is not None:
        failures.append(f"pr before lease: lease 2 reports a pull request "
                        f"opened before it: {leases.get(2)}")
    set_pr(env, "lane/5", 12, "MERGED", head, created=opened + 60)
    leases = {lease["id"]: lease for lease in env.leases()}
    if leases.get(2, {}).get("pr") != 12:
        failures.append(f"pr before lease: the pull request opened after the "
                        f"lease is not reported: {leases.get(2)}")
    if "createdAt" not in env.log("gh.log"):
        failures.append("pr before lease: the tool never asked gh for the "
                        "createdAt it filters on")
    return failures


def test_finish_continuation_pr(env: Env) -> list[str]:
    """A continuation lease finishes the pull request it took over (#327).

    The lease was cut from `origin/<its branch>` to continue the pull
    request already open there, so that pull request is older than the
    lease by design.
    """
    failures = []
    lease_id = spawn_continuation(env, 5)
    if lease_id == 0:
        return ["finish continuation: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", str(lease_id))
    if result.returncode != 0:
        return [f"finish continuation: the finish failed: "
                f"{result.stderr.strip()!r}"]
    worktree = env.worktree_root / "tooling-5-part-2"
    if worktree.exists():
        failures.append("finish continuation: the worktree is still there")
    if branch_exists(env, "lane/5"):
        failures.append("finish continuation: the branch is still there")
    row = lease_row(env, lease_id)
    if row.get("state") != "released":
        failures.append(f"finish continuation: the lease was not released: "
                        f"{row}")
    elif row.get("outcome") != "merged":
        failures.append(f"finish continuation: the lane was not recorded as "
                        f"merged: {row}")
    return failures


def test_finish_reused_branch_ignores_older_pr(env: Env) -> list[str]:
    """A fresh lease on a reused branch ignores the PR opened before it.

    Its base is another ref, and the lane holds a commit, so `finish`
    refuses it for having no pull request of its own (#327).
    """
    failures = []
    branch = "lane/5"
    if env.spawn(5).returncode != 0:
        return ["finish reused branch: the first spawn failed"]
    opened = lease_row(env, 1)["created_at"]
    head = git_out(lane_worktree(env, 5), "rev-parse", "HEAD")
    set_pr(env, branch, 12, "MERGED", head, created=opened - 3600)
    env.set_pane("tooling-5", HERMES_IDLE)
    if env.run("release", "1").returncode != 0:
        return ["finish reused branch: the release failed"]
    second = env.spawn(5, extra=("--branch", branch, "--worktree",
                                 str(env.worktree_root / "tooling-5-part-2")))
    if second.returncode != 0:
        return [f"finish reused branch: the second spawn failed: "
                f"{second.stderr.strip()!r}"]
    worktree = env.worktree_root / "tooling-5-part-2"
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "wip"],
                   check=True, capture_output=True)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", "2")
    if result.returncode == 0:
        failures.append("finish reused branch: the lane was taken down as "
                        "if it held the older pull request")
    elif f"no pull request for branch {branch}" not in result.stderr:
        failures.append(f"finish reused branch: the refusal did not name the "
                        f"missing pull request: {result.stderr.strip()!r}")
    if not worktree.exists():
        failures.append("finish reused branch: the worktree is gone")
    if lease_row(env, 2).get("state") == "released":
        failures.append(f"finish reused branch: the lease was released")
    return failures


def test_report_continuation_pr(env: Env) -> list[str]:
    """The reporter sees a continuation lease's older pull request (#327)."""
    failures = []
    lease_id = spawn_continuation(env, 5)
    if lease_id == 0:
        return ["report continuation: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    result = env.run("report")
    if result.returncode != 0:
        failures.append(f"report continuation: the report failed: "
                        f"{result.stderr.strip()!r}")
    lease = next((row for row in keeper_now(env)
                  if row["id"] == lease_id), None)
    if lease is None:
        failures.append("report continuation: the keeper holds no live lease")
    elif lease.get("pr") != 12:
        failures.append(f"report continuation: the lease records no pull "
                        f"request: {lease}")
    return failures


def test_finish_continuation_from_renamed_branch(env: Env) -> list[str]:
    """A continuation that pushed from another branch finishes that PR.

    The continued pull request is found through the cutoff-free
    recorded branch, but the worktree's branch is the lane's own work,
    so it is looked up first (#327 round 2).
    """
    failures = []
    lease_id = spawn_continuation(env, 5)
    if lease_id == 0:
        return ["finish renamed continuation: the spawn failed"]
    worktree = env.worktree_root / "tooling-5-part-2"
    subprocess.run(["git", "-C", str(worktree), "checkout", "-q", "-b",
                    "lane/5b"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(worktree), "-c",
                    "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "--allow-empty", "-q", "-m", "wip"],
                   check=True, capture_output=True)
    head = git_out(worktree, "rev-parse", "HEAD")
    opened = lease_row(env, lease_id)["created_at"]
    set_pr(env, "lane/5b", 20, "MERGED", head, created=opened + 60)
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", str(lease_id))
    if result.returncode != 0:
        return [f"finish renamed continuation: the finish failed: "
                f"{result.stderr.strip()!r}"]
    if worktree.exists():
        failures.append("finish renamed continuation: the worktree is "
                        "still there")
    if branch_exists(env, "lane/5b"):
        failures.append("finish renamed continuation: the branch is still "
                        "there")
    row = lease_row(env, lease_id)
    if row.get("state") != "released":
        failures.append(f"finish renamed continuation: the lease was not "
                        f"released: {row}")
    elif row.get("outcome") != "merged":
        failures.append(f"finish renamed continuation: the lane was not "
                        f"recorded as merged: {row}")
    elif row.get("pr") != 20:
        failures.append(f"finish renamed continuation: the lease records "
                        f"pull request {row.get('pr')} rather than 20: {row}")
    return failures


def test_finish_continuation_refs_spelling(env: Env) -> list[str]:
    """A `refs/remotes/origin/<branch>` base continues the branch too.

    The full spelling names the same ref, so the same continuation
    rules apply (#327 round 2).
    """
    failures = []
    lease_id = spawn_continuation(env, 5,
                                  base="refs/remotes/origin/lane/5")
    if lease_id == 0:
        return ["finish refs spelling: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    result = env.run("finish", str(lease_id))
    if result.returncode != 0:
        return [f"finish refs spelling: the finish failed: "
                f"{result.stderr.strip()!r}"]
    worktree = env.worktree_root / "tooling-5-part-2"
    if worktree.exists():
        failures.append("finish refs spelling: the worktree is still there")
    row = lease_row(env, lease_id)
    if row.get("state") != "released":
        failures.append(f"finish refs spelling: the lease was not "
                        f"released: {row}")
    elif row.get("outcome") != "merged":
        failures.append(f"finish refs spelling: the lane was not recorded "
                        f"as merged: {row}")
    return failures


def test_spawn_session(env: Env) -> list[str]:
    """A spawn gives the lane a session id, and its window the lease.

    The session id is the harness's own name for the conversation: the
    same id resumes the lane, and the lease is what the launcher in the
    window checks.
    """
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"spawn session: the spawn failed: {result.stderr.strip()!r}"]
    lease = env.leases()[0]
    session = lease.get("harness_session") or ""
    if not session:
        failures.append("spawn session: the lease records no session id")
    launches = launch_lines(env)
    if len(launches) != 1 or session not in launches[0]:
        failures.append(f"spawn session: the launch does not carry the "
                        f"session id: {launches}")
    windows = window_lines(env)
    if len(windows) != 1 or f"-e LANE_LEASE={lease['id']}" not in windows[0]:
        failures.append(f"spawn session: the window does not carry the "
                        f"lease: {windows}")
    return failures


def test_spawn_gh_config_dir(env: Env) -> list[str]:
    """A repository that names a gh config dir gets it in its window.

    The directory is set beside the lease on spawn and on resume, so
    every gh call in the lane acts as the login it holds.
    """
    failures = []
    gh_dir = env.worktree_root / "gh-config"
    gh_dir.mkdir(parents=True, exist_ok=True)
    cfg = env.default_config()
    cfg["repos"][REPO]["gh_config_dir"] = str(gh_dir)
    env.write_config(cfg)
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"gh config dir: the spawn failed: {result.stderr.strip()!r}"]
    lease = env.leases()[0]
    windows = window_lines(env)
    if len(windows) != 1 \
            or f"-e LANE_LEASE={lease['id']}" not in windows[0] \
            or f"-e GH_CONFIG_DIR={gh_dir}" not in windows[0]:
        failures.append(f"gh config dir: the window does not carry it: "
                        f"{windows}")
    stop_lane(env, 5)
    resumed = env.run("resume", str(lease["id"]))
    if resumed.returncode != 0:
        failures.append(f"gh config dir: the resume failed: "
                        f"{resumed.stderr.strip()!r}")
        return failures
    windows = window_lines(env)
    if len(windows) != 2 \
            or f"-e GH_CONFIG_DIR={gh_dir}" not in windows[1] \
            or f"-e LANE_LEASE={lease['id']}" not in windows[1]:
        failures.append(f"gh config dir: the resumed window does not "
                        f"carry it: {windows[1:]}")
    return failures


def test_spawn_expands_a_tilde_in_gh_config_dir(env: Env) -> list[str]:
    """A `~` in gh_config_dir is expanded, as it is for `clone`."""
    failures = []
    cfg = env.default_config()
    cfg["repos"][REPO]["gh_config_dir"] = "~/.config/gh-example-human"
    env.write_config(cfg)
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"gh config tilde: the spawn failed: "
                f"{result.stderr.strip()!r}"]
    windows = window_lines(env)
    wanted = f"-e GH_CONFIG_DIR={env.home}/.config/gh-example-human"
    if len(windows) != 1 or wanted not in windows[0]:
        failures.append(f"gh config tilde: the window carries the literal "
                        f"tilde: {windows}")
    return failures


def test_spawn_without_gh_config_dir(env: Env) -> list[str]:
    """A repository that names no gh config dir opens its window as before."""
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"no gh config dir: the spawn failed: "
                f"{result.stderr.strip()!r}"]
    windows = window_lines(env)
    if len(windows) != 1 or "GH_CONFIG_DIR" in windows[0]:
        failures.append(f"no gh config dir: the window carries one: "
                        f"{windows}")
    return failures


def test_harness_without_session(env: Env) -> list[str]:
    """A harness that cannot resume is refused when the settings are read.

    A lane started without a session id can never be brought back, so
    the settings are refused before a lane is ever started.
    """
    cfg = env.default_config()
    cfg["harnesses"]["pi"]["launch"] = "pi-stub {window} {profile}"
    env.write_config(cfg)
    failures = []
    result = env.spawn(5, harness="pi")
    if result.returncode == 0:
        failures.append("harness without session: the spawn was allowed")
    elif "pi" not in result.stderr:
        failures.append(f"harness without session: the refusal did not name "
                        f"the harness: {result.stderr.strip()!r}")
    if env.log("tmux.log"):
        failures.append("harness without session: the refused spawn reached "
                        "tmux")
    if env.log("gh.log"):
        failures.append("harness without session: the refused spawn reached "
                        "gh")
    return failures


def test_harness_model(env: Env) -> list[str]:
    """A launch fills {model} from the profile's harness_model, on spawn and resume.

    A profile with none is refused before anything is claimed: the
    launcher would start on the harness's own default model.
    """
    cfg = env.default_config()
    cfg["harnesses"]["pi"]["launch"] = ("pi-stub {window} {model} "
                                        "--session {session}")
    cfg["profiles"]["minimax"]["harness_model"] = "prov/m-3"
    env.write_config(cfg)
    failures = []
    result = env.spawn(5, harness="pi")
    if result.returncode != 0:
        return [f"harness model: the spawn failed: {result.stderr.strip()!r}"]
    lease = env.leases()[0]
    stop_lane(env, 5)
    resumed = env.run("resume", str(lease["id"]))
    if resumed.returncode != 0:
        return [f"harness model: the resume failed: "
                f"{resumed.stderr.strip()!r}"]
    launches = launch_lines(env)
    if len(launches) != 2 or not all(
            line.startswith("launch pi-stub tooling-5 prov/m-3 ")
            for line in launches):
        failures.append(f"harness model: the launches do not carry the "
                        f"model: {launches}")
    env.run("finish", str(lease["id"]))
    del cfg["profiles"]["minimax"]["harness_model"]
    env.write_config(cfg)
    before = len(env.leases())
    refused = env.spawn(6, harness="pi")
    if refused.returncode == 0:
        failures.append("harness model: a profile with no harness_model "
                        "was spawned")
    elif "harness_model" not in refused.stderr:
        failures.append(f"harness model: the refusal does not name "
                        f"harness_model: {refused.stderr.strip()!r}")
    if len(env.leases()) != before:
        failures.append("harness model: the refused spawn claimed a lease")
    return failures


def test_old_database_session(env: Env) -> list[str]:
    """A database from an earlier version is brought up to date.

    The lease of a lane from that database records no session id, so it
    cannot be resumed: the column is added, and the refusal says so.
    """
    failures = []
    first = env.spawn(5)
    if first.returncode != 0:
        return [f"old database session: the spawn failed: "
                f"{first.stderr.strip()!r}"]
    older = sqlite3.connect(env.db, isolation_level=None, timeout=30)
    older.row_factory = sqlite3.Row
    columns = {row["name"] for row in
               older.execute("PRAGMA table_info(leases)")}
    if "harness_session" in columns:
        older.execute("ALTER TABLE leases DROP COLUMN harness_session")
    older.close()
    listing = env.run("list", "--json")
    if listing.returncode != 0:
        failures.append(f"old database session: the read failed: "
                        f"{listing.stderr.strip()!r}")
    columns = {row["name"] for row in
               table_columns(env.db, "leases")}
    if "harness_session" not in columns:
        failures.append(f"old database session: the column was not added "
                        f"back: {columns}")
    stop_lane(env, 5)
    resumed = env.run("resume", "1")
    if resumed.returncode == 0:
        failures.append("old database session: a lane with no session id was "
                        "resumed")
    elif "session" not in resumed.stderr:
        failures.append(f"old database session: the refusal did not name the "
                        f"session: {resumed.stderr.strip()!r}")
    return failures


def test_resume(env: Env) -> list[str]:
    """A stopped lane comes back in a new window, in its own conversation."""
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"resume: the spawn failed: {result.stderr.strip()!r}"]
    lease = env.leases()[0]
    session = lease.get("harness_session") or ""
    stop_lane(env, 5)
    resumed = env.run("resume", str(lease["id"]))
    if resumed.returncode != 0:
        return [f"resume: the resume failed: {resumed.stderr.strip()!r}"]
    launches = launch_lines(env)
    if len(launches) != 2:
        failures.append(f"resume: the harness was not started again: "
                        f"{launches}")
    elif session not in launches[1]:
        failures.append(f"resume: the resume started another conversation: "
                        f"{launches}")
    windows = window_lines(env)
    if len(windows) != 2:
        failures.append(f"resume: no new window was opened: {windows}")
    else:
        if f"-e LANE_LEASE={lease['id']}" not in windows[1]:
            failures.append(f"resume: the window does not carry the lease: "
                            f"{windows[1]}")
        worktree = os.path.realpath(str(lane_worktree(env, 5)))
        if f"-c {worktree}" not in windows[1]:
            failures.append(f"resume: the window is not in the lane's "
                            f"worktree: {windows[1]}")
    row = lease_row(env, lease["id"])
    if row.get("state") != "busy":
        failures.append(f"resume: the lease reads {row.get('state')!r} rather "
                        f"than 'busy'")
    if f"target 0:tooling-5" not in resumed.stdout:
        failures.append(f"resume: the resume did not report the target: "
                        f"{resumed.stdout!r}")
    return failures


def test_resume_refuses(env: Env) -> list[str]:
    """A busy, idle or released lane is refused before anything opens."""
    failures = []
    result = env.spawn(5)
    if result.returncode != 0:
        return [f"resume refuses: the spawn failed: {result.stderr.strip()!r}"]
    before = env.log("tmux.log")
    busy = env.run("resume", "1")
    if busy.returncode == 0:
        failures.append("resume refuses: a busy lane was resumed")
    elif "busy" not in busy.stderr:
        failures.append(f"resume refuses: the refusal did not name the "
                        f"state: {busy.stderr.strip()!r}")
    if env.log("tmux.log") != before:
        failures.append("resume refuses: the refused resume reached tmux")

    env.set_pane("tooling-5", HERMES_IDLE)
    env.leases()
    before = env.log("tmux.log")
    idle = env.run("resume", "1")
    if idle.returncode == 0:
        failures.append("resume refuses: an idle lane was resumed")
    elif "idle" not in idle.stderr:
        failures.append(f"resume refuses: the refusal did not name the "
                        f"state: {idle.stderr.strip()!r}")
    if env.log("tmux.log") != before:
        failures.append("resume refuses: the refused resume reached tmux")

    env.run("release", "1")
    released = env.run("resume", "1")
    if released.returncode == 0:
        failures.append("resume refuses: a released lane was resumed")
    elif "released" not in released.stderr:
        failures.append(f"resume refuses: the refusal did not name the "
                        f"release: {released.stderr.strip()!r}")
    return failures


def test_resume_pool(env: Env) -> list[str]:
    """A resume that cannot take a pool unit is refused, and stops nothing."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    first = env.spawn(1)
    if first.returncode != 0:
        return [f"resume pool: the first spawn failed: "
                f"{first.stderr.strip()!r}"]
    stop_lane(env, 1)
    second = env.spawn(2)
    if second.returncode != 0:
        return [f"resume pool: the second spawn failed: "
                f"{second.stderr.strip()!r}"]
    result = env.run("resume", "1")
    if result.returncode == 0:
        failures.append("resume pool: the resume took a unit the pool did "
                        "not have")
    elif "minimax" not in result.stderr:
        failures.append(f"resume pool: the refusal did not name the pool: "
                        f"{result.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"resume pool: the lease reads {row.get('state')!r} "
                        f"rather than 'stopped'")
    return failures


def test_resume_without_worktree(env: Env) -> list[str]:
    """A lane whose worktree is gone cannot be resumed."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["resume without worktree: the spawn failed"]
    stop_lane(env, 5)
    subprocess.run(["git", "-C", str(env.clone), "worktree", "remove",
                    "--force", str(lane_worktree(env, 5))], check=True,
                   capture_output=True)
    result = env.run("resume", "1")
    if result.returncode == 0:
        failures.append("resume without worktree: the lane was resumed "
                        "without a worktree")
    elif str(lane_worktree(env, 5)) not in result.stderr:
        failures.append(f"resume without worktree: the refusal did not name "
                        f"the worktree: {result.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"resume without worktree: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    return failures


def test_resume_open_window(env: Env) -> list[str]:
    """A lane whose window name is taken is refused, and that window stays."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["resume open window: the spawn failed"]
    stop_lane(env, 5)
    env.open_window("tooling-5")
    result = env.run("resume", "1")
    if result.returncode == 0:
        failures.append("resume open window: the lane was resumed into a "
                        "window name that was taken")
    elif "tooling-5" not in result.stderr:
        failures.append(f"resume open window: the refusal did not name the "
                        f"window: {result.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"resume open window: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    if "tooling-5" not in (env.sockets / "windows").read_text():
        failures.append("resume open window: the window was closed")
    if "kill-window" in env.log("tmux.log"):
        failures.append("resume open window: the resume closed a window it "
                        "did not open")
    return failures


def test_resume_window_fails(env: Env) -> list[str]:
    """A window that cannot be opened puts the lease back to stopped."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["resume window fails: the spawn failed"]
    stop_lane(env, 5)
    (env.data / "fail_new_window").write_text("")
    result = env.run("resume", "1")
    if result.returncode == 0:
        failures.append("resume window fails: the resume reported success")
    elif "ERR window" not in result.stderr:
        failures.append(f"resume window fails: the failure did not name the "
                        f"step: {result.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"resume window fails: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    return failures


def test_resume_interrupted(env: Env) -> list[str]:
    """A resume that is interrupted closes its window and stops the lease."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["resume interrupted: the spawn failed"]
    stop_lane(env, 5)
    (env.data / "kill_on_launch").write_text("")
    result = env.run("resume", "1")
    if result.returncode != 143:
        failures.append(f"resume interrupted: the exit status was "
                        f"{result.returncode}, not 143")
    if "tooling-5" in (env.sockets / "windows").read_text():
        failures.append("resume interrupted: the window was left open")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"resume interrupted: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    return failures


def test_resume_race(env: Env) -> list[str]:
    """Two resumes for the last pool unit: one wins, one is refused."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    for issue in (1, 2):
        if env.spawn(issue).returncode != 0:
            return [f"resume race: the spawn for {issue} failed"]
        stop_lane(env, issue)
    procs = []
    for lease_id in (1, 2):
        procs.append(subprocess.Popen([str(env.lane), "resume", str(lease_id)],
                                      stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True,
                                      env=env.env()))
    results = [proc.communicate() for proc in procs]
    codes = [proc.returncode for proc in procs]
    if sorted(codes) != [0, 1]:
        failures.append(f"resume race: expected one resume to win and the "
                        f"other to be refused, got {codes} "
                        f"{[r[1].strip() for r in results]}")
    for stderr, code in zip([r[1] for r in results], codes):
        if code == 0:
            continue
        if "pool" not in stderr or "minimax" not in stderr:
            failures.append(f"resume race: the refusal did not name the "
                            f"pool: {stderr.strip()!r}")
    return failures


def test_check(env: Env) -> list[str]:
    """The lease check reads the database, and nothing else."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["check: the spawn failed"]
    tmux_before = env.log("tmux.log")
    gh_before = env.log("gh.log")
    live = env.run("check", "1")
    if live.returncode != 0:
        failures.append(f"check: a live lease did not check out: "
                        f"{live.stderr.strip()!r}")
    if env.log("tmux.log") != tmux_before or env.log("gh.log") != gh_before:
        failures.append("check: the check reached tmux or gh")
    # Without a lease, the live leases and their worktrees: what
    # `remote-prune` keeps databases for.
    if env.spawn(6).returncode != 0:
        return failures + ["check: the second spawn failed"]
    worktrees = {lease["id"]: lease["worktree"] for lease in env.leases()}
    env.run("release", "2")
    tmux_before = env.log("tmux.log")
    gh_before = env.log("gh.log")
    listed = env.run("check")
    rows = [line.split("\t") for line in listed.stdout.splitlines()]
    if listed.returncode != 0 or [(r[0], r[2]) for r in rows] != \
            [("1", worktrees[1])]:
        failures.append(f"check: the listing is not the one live lease and "
                        f"its worktree: {listed.stdout!r} "
                        f"{listed.stderr.strip()!r}")
    if env.log("tmux.log") != tmux_before or env.log("gh.log") != gh_before:
        failures.append("check: the listing reached tmux or gh")
    env.run("release", "1")
    released = env.run("check", "1")
    if released.returncode != 1:
        failures.append(f"check: a released lease checked out: "
                        f"{released.stdout!r}")
    elif "released" not in released.stderr:
        failures.append(f"check: the refusal did not name the release: "
                        f"{released.stderr.strip()!r}")
    missing = env.run("check", "99")
    if missing.returncode != 1:
        failures.append(f"check: a missing lease checked out: "
                        f"{missing.stdout!r}")
    elif "missing" not in missing.stderr:
        failures.append(f"check: the refusal did not name the missing lease: "
                        f"{missing.stderr.strip()!r}")
    return failures


def test_reconcile_leaves_a_resumed_lane(env: Env) -> list[str]:
    """A reconcile that read a lane before it started leaves it alone.

    The reconcile reads the leases and then asks tmux about each window,
    and a resume can claim the lease in between. The write the reconcile
    makes is conditional on the window it asked about, so a lane that is
    starting keeps its pool unit.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(1).returncode != 0:
        return ["reconcile leaves a resumed lane: the spawn failed"]
    stop_lane(env, 1)
    # The spawn reads the leases and then holds the read of the windows,
    # so the resume claims the lease while the reconcile is still asking
    # tmux about a window that is already gone.
    (env.data / "hold_list_windows").write_text("")
    spawner = subprocess.Popen(
        [str(env.lane), "spawn", "--repo", REPO, "--issue", "2", "--harness",
         "hermes", "--profile", "minimax", "--session", "coord-a"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and (env.data / "hold_list_windows").exists():
        time.sleep(0.05)
    resumed = env.run("resume", "1")
    (env.data / "release_list_windows").write_text("")
    _, err = spawner.communicate()
    if resumed.returncode != 0:
        return [f"reconcile leaves a resumed lane: the resume failed: "
                f"{resumed.stderr.strip()!r}"]
    if spawner.returncode == 0:
        failures.append("reconcile leaves a resumed lane: the spawn took a "
                        "pool unit the resumed lane holds")
    elif "minimax" not in err:
        failures.append(f"reconcile leaves a resumed lane: the refusal did "
                        f"not name the pool: {err.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "busy":
        failures.append(f"reconcile leaves a resumed lane: the lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    return failures


def test_history_facts(env: Env) -> list[str]:
    """A lane that ends records how it ended, and when.

    The record the dashboard shows is the record the tool writes: a
    finished lane carries its pull request and the state it was in, and
    a released one carries the fact that it was released.
    """
    failures = []
    if not spawn_merged(env, 5, number=12):
        return ["history facts: the spawn failed"]
    finished = env.run("finish", "1")
    if finished.returncode != 0:
        failures.append(f"history facts: the finish failed: "
                        f"{finished.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("outcome") != "merged":
        failures.append(f"history facts: the finished lane does not read as "
                        f"merged: {row}")
    if row.get("pr") != 12:
        failures.append(f"history facts: the finished lane records no pull "
                        f"request: {row}")
    if row.get("pr_state") != "MERGED":
        failures.append(f"history facts: the finished lane records no pull "
                        f"request state: {row}")
    if not row.get("finished_at"):
        failures.append(f"history facts: the finished lane records no "
                        f"finishing time: {row}")

    if env.spawn(6).returncode != 0:
        failures.append("history facts: the second spawn failed")
        return failures
    released = env.run("release", "2")
    if released.returncode != 0:
        failures.append(f"history facts: the release failed: "
                        f"{released.stderr.strip()!r}")
    row = lease_row(env, 2)
    if row.get("outcome") != "released":
        failures.append(f"history facts: the released lane does not read as "
                        f"released: {row}")
    if not row.get("finished_at"):
        failures.append(f"history facts: the released lane records no "
                        f"finishing time: {row}")
    return failures


def test_keeper_unreachable(env: Env) -> list[str]:
    """A keeper that cannot answer refuses the spawn, and the agent host
    is left alone.

    The record has one owner: the keeper.
    """
    failures = []
    env.stop_keeper()
    result = env.spawn(5)
    if result.returncode == 0:
        failures.append("keeper unreachable: the spawn reported success")
    elif env.keeper_url not in result.stderr:
        failures.append("keeper unreachable: the refusal did not name the "
                        f"keeper's URL: {result.stderr.strip()!r}")
    if env.log("ssh.log"):
        failures.append("keeper unreachable: something happened on the "
                        f"agent host: {env.log('ssh.log')!r}")
    return failures


def test_token_file_mode(env: Env) -> list[str]:
    """A token file other users can read is refused, and it names the file.

    The token is the writer's: a lane runs as the user every lane runs
    as, so a token any of them can read is a token any of them can use.
    """
    failures = []
    env.token_file.chmod(0o644)
    result = env.spawn(5)
    if result.returncode == 0:
        failures.append("token mode: the spawn reported success")
    elif str(env.token_file) not in result.stderr:
        failures.append("token mode: the refusal did not name the token "
                        f"file: {result.stderr.strip()!r}")
    if env.log("ssh.log"):
        failures.append("token mode: something happened on the agent host")
    return failures


def test_check_reader_token(env: Env) -> list[str]:
    """The check asks the keeper, and a reader's token is enough for it."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["check reader: the spawn failed"]
    env.token = TOKENS["reader"]
    env.write_config(env.cfg)
    live = env.run("check", "1")
    if live.returncode != 0:
        failures.append("check reader: a live lease did not check out: "
                        f"{live.stderr.strip()!r}")
    env.token = TOKENS["writer"]
    env.write_config(env.cfg)
    env.run("release", "1")
    env.token = TOKENS["reader"]
    env.write_config(env.cfg)
    released = env.run("check", "1")
    if released.returncode != 1:
        failures.append("check reader: a released lease checked out: "
                        f"{released.stdout!r}")
    elif "released" not in released.stderr:
        failures.append("check reader: the refusal did not name the "
                        f"release: {released.stderr.strip()!r}")
    return failures


def keeper_now(env: Env) -> list[dict]:
    """The live leases, as the keeper holds them."""
    request = urllib.request.Request(f"{env.keeper_url}/api/now")
    request.add_header("Authorization", f"Bearer {TOKENS['reader']}")
    with urllib.request.urlopen(request, timeout=30) as answer:
        return json.loads(answer.read().decode("utf-8"))["leases"]


def test_report(env: Env) -> list[str]:
    """The reporter says what the pane shows and which pull request it carries.

    The reporter runs on the agent host, where the panes are, and it is
    the only one that can see a lane's pull request: the keeper cannot
    reach the forge.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["report: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    head = git_out(lane_worktree(env, 5), "rev-parse", "HEAD")
    set_pr(env, lease_branch(5, 1), 12, "MERGED", head)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    result = env.run("report")
    if result.returncode != 0:
        failures.append(f"report: the report failed: {result.stderr.strip()!r}")
    live = keeper_now(env)
    if not live:
        failures.append("report: the keeper holds no live lease")
        return failures
    lease = live[0]
    if lease.get("state") != "idle":
        failures.append("report: the lease reads "
                        f"{lease.get('state')!r} rather than 'idle'")
    if lease.get("pr") != 12:
        failures.append(f"report: the lease records no pull request: {lease}")
    if lease.get("pr_state") != "MERGED":
        failures.append(f"report: the lease records no pull request state: "
                        f"{lease}")
    return failures


def test_report_stopped(env: Env) -> list[str]:
    """A window that is gone reports the lane stopped."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["report stopped: the spawn failed"]
    env.remove_window("tooling-5")
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    result = env.run("report")
    if result.returncode != 0:
        failures.append("report stopped: the report failed: "
                        f"{result.stderr.strip()!r}")
    live = keeper_now(env)
    if not live:
        failures.append("report stopped: the keeper holds no live lease")
        return failures
    if live[0].get("state") != "stopped":
        failures.append("report stopped: the lease reads "
                        f"{live[0].get('state')!r} rather than 'stopped'")
    return failures


def stubs_without(env: Env, name: str) -> str:
    """A PATH with the stubs, but without the named helper.

    The reporter runs where the only checkout is its own: neither the
    tool nor its helper may need a PATH link to be reachable.
    """
    directory = env.tmp / "stubs-without-helper"
    directory.mkdir()
    for stub in env.bin.iterdir():
        if stub.name != name:
            (directory / stub.name).symlink_to(stub)
    return f"{directory}:{os.path.dirname(sys.executable)}:/usr/bin:/bin"


def test_report_without_the_helper_on_path(env: Env) -> list[str]:
    """The reporter reads a pane with no helper on its PATH.

    The reporter runs the helper from the checkout beside its own lib,
    so a PATH that holds neither `lane` nor `lane-agent` still reads the
    pane and reports the lane.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["report path: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    head = git_out(lane_worktree(env, 5), "rev-parse", "HEAD")
    set_pr(env, lease_branch(5, 1), 12, "MERGED", head)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    path = stubs_without(env, "lane-agent")
    for tool in ("lane", "lane-agent"):
        if shutil.which(tool, path=path) is not None:
            failures.append(f"report path: {tool} is on the PATH under test")
    if failures:
        return failures
    result = env.run("report", extra={"PATH": path})
    if result.returncode != 0:
        failures.append("report path: the report failed: "
                        f"{result.stderr.strip()!r}")
        return failures
    live = keeper_now(env)
    if not live or live[0].get("state") != "idle":
        failures.append(f"report path: the pane was not read: {live!r}")
    return failures


def test_remote_helper_from_the_named_checkout(env: Env) -> list[str]:
    """The executor names the checkout the settings give for the helper.

    A bare name finds only what the far side's PATH happens to hold, and
    a non-login shell there holds nothing. A `~` names the far side's
    home, so it reaches the command as an unquoted `$HOME` the far
    shell expands — a quoted tilde is a directory name and nothing
    expands it. Without the key, the helper stays the bare name, so
    the settings that name no checkout keep their behaviour.
    """
    failures = []
    argv = ["lane-agent", "tmux", "list-windows", "-t", "0:"]
    named = lane.Agent("agent-host", "~/agent-tools")._command(argv)
    for wanted in ("$HOME/agent-tools/bin/lane-agent tmux",
                   "PATH=$HOME/agent-tools/bin:"):
        if wanted not in named:
            failures.append(f"remote helper: the command does not name "
                            f"the checkout as {wanted!r}: {named!r}")
    if "~" in named:
        failures.append(f"remote helper: the tilde reached the command "
                        f"unexpanded and quoted: {named!r}")
    bare = lane.Agent("agent-host")._command(argv)
    if "agent-tools" in bare:
        failures.append(f"remote helper: without the key the command "
                        f"names a checkout anyway: {bare!r}")
    if "lane-agent tmux" not in bare:
        failures.append(f"remote helper: without the key the helper is "
                        f"not a bare name: {bare!r}")
    return failures


def test_remote_helper_runs_from_the_named_checkout(env: Env) -> list[str]:
    """A `~` checkout runs the helper from the path it expands to.

    The far side's PATH helper is made to fail, so a spawn that works
    proves the command ran the checkout's helper: the expanded `$HOME`
    is a path there, not a quoted name that never resolves.
    """
    failures = []
    env.bin.joinpath("lane-agent").write_text(
        "#!/usr/bin/env bash\n"
        "echo 'PATH helper was run' >> \"$STUB_DATA/calls.log\"\n"
        "exit 1\n")
    checkout = env.home / "agent-tools" / "bin"
    checkout.mkdir(parents=True)
    checkout.joinpath("lane-agent").symlink_to(
        REPO_ROOT / "bin" / "lane-agent")
    cfg = env.default_config()
    cfg["agent_tools"] = "~/agent-tools"
    env.write_config(cfg)
    if env.spawn(5).returncode != 0:
        failures.append("remote checkout: the spawn failed, so the helper "
                        "did not run from the named checkout")
    if env.log("calls.log").find("PATH helper was run") >= 0:
        failures.append("remote checkout: the far side's PATH helper was "
                        "run")
    return failures


def test_tools_a_shell_would_read_is_refused(env: Env) -> list[str]:
    """A checkout name with a space or a metacharacter is refused at load.

    The name reaches the far side's command and PATH unquoted, so a
    shell would read a space as a break and a `;` as its own. `~`- and
    `/`-named checkouts still load.
    """
    failures = []
    for tools in ("/abs x", "/abs;touch pwned"):
        cfg = env.default_config()
        cfg["agent_tools"] = tools
        env.write_config(cfg)
        result = env.run("list")
        if result.returncode == 0:
            failures.append(f"tools: {tools!r} was accepted")
            continue
        if "[agent] tools" not in result.stderr or tools not in result.stderr:
            failures.append(f"tools: the refusal for {tools!r} names neither "
                            f"the key nor the value: "
                            f"{result.stderr.strip()!r}")
    for tools in ("~/agent-tools", "/opt/agent-tools"):
        cfg = env.default_config()
        cfg["agent_tools"] = tools
        env.write_config(cfg)
        if env.run("list").returncode != 0:
            failures.append(f"tools: {tools!r} was refused")
    return failures


def write_session_log(env: Env, worktree: Path,
                      lines: list[str] | None = None) -> Path:
    """A pi session log for a worktree: turns, tool calls and usage.

    The log lands where the pi harness files it, under the fake home
    the tool runs with: the worktree's own path, dashed and wrapped.
    """
    now = time.time()

    def stamp(seconds_ago: float) -> str:
        return datetime.fromtimestamp(now - seconds_ago,
                                      timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")

    def assistant(parts: list, usage: dict | None, seconds_ago: float) -> str:
        message = {"role": "assistant", "content": parts}
        if usage is not None:
            message["usage"] = usage
        return json.dumps({"type": "message", "timestamp": stamp(seconds_ago),
                           "message": message})

    if lines is None:
        lines = [
        assistant([{"type": "text", "text": "hello"}], None, 400),
        assistant([{"type": "text", "text": "work"},
                   {"type": "toolCall", "name": "bash", "arguments": {}},
                   {"type": "toolCall", "name": "bash", "arguments": {}}],
                  {"input": 300, "output": 100, "cacheRead": 50,
                   "totalTokens": 450}, 200),
        assistant([{"type": "toolCall", "name": "edit", "arguments": {}}],
                  {"input": 1000, "output": 500, "cacheRead": 250,
                   "totalTokens": 2000}, 60),
    ]
    key = "--" + str(worktree).lstrip("/").replace("/", "-") + "--"
    directory = env.home / "pi-lane" / "config" / "sessions" / key
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "session.jsonl"
    log.write_text("".join(line + "\n" for line in lines))
    return log


def test_report_progress(env: Env) -> list[str]:
    """The report carries a lane's git, log and pull-request progress.

    Every source is on the agent host and costs no model tokens: the
    worktree's git, the pi session log, and the checks of the pull
    request the reporter already looks at.
    """
    failures = []
    env.cfg["profiles"]["minimax"]["context_window"] = 8000
    env.write_config(env.cfg)
    if env.spawn(5, harness="pi").returncode != 0:
        return ["report progress: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    worktree = lane_worktree(env, 5)
    for number in (1, 2):
        (worktree / f"file{number}").write_text("work\n")
        subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True,
                      capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "-c",
                        "user.email=t@example.com", "-c", "user.name=T",
                        "commit", "-q", "-m", f"work {number}"], check=True,
                       capture_output=True)
    write_session_log(env, worktree)
    head = git_out(worktree, "rev-parse", "HEAD")
    set_pr(env, lease_branch(5, 1), 12, "OPEN", head)
    # Both shapes a rollup carries: a StatusContext answers by state, a
    # CheckRun by status and conclusion, and a skip is apart.
    (env.data / "pr_view_12.json").write_text(json.dumps({
        "statusCheckRollup": [
            {"context": "checks / gates", "state": "SUCCESS"},
            {"status": "COMPLETED", "conclusion": "SKIPPED"},
            {"status": "COMPLETED", "conclusion": "FAILURE"},
            {"status": "QUEUED", "conclusion": None}]}))
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    result = env.run("report", extra={"XDG_STATE_HOME": str(env.tmp / "state")})
    if result.returncode != 0:
        failures.append(f"report progress: the report failed: "
                        f"{result.stderr.strip()!r}")
        return failures
    live = keeper_now(env)
    if not live:
        failures.append("report progress: the keeper holds no live lease")
        return failures
    stats = live[0].get("stats") or {}
    for key, want in (("commits", 2), ("files", 2), ("inserted", 2),
                      ("turns", 3)):
        if stats.get(key) != want:
            failures.append(f"report progress: {key} reads "
                            f"{stats.get(key)!r} rather than {want!r}")
    if stats.get("tool_calls") != {"bash": 2, "edit": 1}:
        failures.append(f"report progress: the tool calls read "
                        f"{stats.get('tool_calls')!r}")
    if stats.get("last_tool") != "edit":
        failures.append(f"report progress: the last tool reads "
                        f"{stats.get('last_tool')!r}")
    age = stats.get("last_tool_age")
    if not isinstance(age, int) or not 50 <= age <= 70:
        failures.append(f"report progress: the last tool's age reads "
                        f"{age!r}")
    commit_age = stats.get("last_commit_age")
    if not isinstance(commit_age, int) or commit_age > 60:
        failures.append(f"report progress: the last commit's age reads "
                        f"{commit_age!r}")
    tokens = stats.get("tokens")
    if tokens != {"input": 1300, "output": 600, "cache_read": 300}:
        failures.append(f"report progress: the tokens read {tokens!r}")
    if stats.get("context_fill") != 25:
        failures.append(f"report progress: the context fill reads "
                        f"{stats.get('context_fill')!r}")
    checks = stats.get("checks")
    if checks != {"pass": 1, "fail": 1, "pending": 1, "skipped": 1}:
        failures.append(f"report progress: the checks read {checks!r}")
    return failures


def claude_log_lines(now: float) -> list[str]:
    """A Claude Code log: a response split across a thinking record, a
    text record and two tool calls, all one id and one usage, then a
    second response."""
    def stamp(seconds_ago: float) -> str:
        return datetime.fromtimestamp(now - seconds_ago,
                                      timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")

    first = {"input_tokens": 5, "cache_creation_input_tokens": 100,
             "cache_read_input_tokens": 400, "output_tokens": 20}
    second = {"input_tokens": 7, "cache_creation_input_tokens": 3,
              "cache_read_input_tokens": 900, "output_tokens": 40}

    def record(response: str, part: dict, usage: dict, ago: float) -> str:
        return json.dumps({"type": "assistant", "timestamp": stamp(ago),
                           "message": {"id": response, "role": "assistant",
                                       "content": [part], "usage": usage}})

    return [
        json.dumps({"type": "user", "message": {"role": "user",
                                                 "content": "go"}}),
        record("msg_1", {"type": "thinking", "thinking": "hm"}, first, 300),
        record("msg_1", {"type": "text", "text": "ok"}, first, 299),
        record("msg_1", {"type": "tool_use", "name": "Bash", "input": {}},
               first, 298),
        record("msg_1", {"type": "tool_use", "name": "Read", "input": {}},
               first, 297),
        record("msg_2", {"type": "tool_use", "name": "Bash", "input": {}},
               second, 60),
    ]


def test_claude_log_progress(env: Env) -> list[str]:
    """Turns are responses, tool calls are `tool_use` parts, and usage
    maps onto the keeper's keys."""
    failures = []
    log = env.tmp / "session.jsonl"
    log.write_text("".join(line + "\n"
                           for line in claude_log_lines(time.time())))
    saved = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_STATE_HOME"] = str(env.tmp / "state")
    try:
        stats = lane.log_progress(log, 2000, time.time(),
                                  lane._count_claude_log)
    finally:
        if saved is None:
            del os.environ["XDG_STATE_HOME"]
        else:
            os.environ["XDG_STATE_HOME"] = saved
    if stats["turns"] != 2:
        failures.append(f"claude log: turns read {stats['turns']!r}")
    if stats["tool_calls"] != {"Bash": 2, "Read": 1}:
        failures.append(f"claude log: tool calls read {stats['tool_calls']!r}")
    if stats["last_tool"] != "Bash":
        failures.append(f"claude log: last tool reads {stats['last_tool']!r}")
    if stats["tokens"] != {"input": 115, "output": 60, "cache_read": 1300}:
        failures.append(f"claude log: tokens read {stats['tokens']!r}")
    if stats["context_fill"] != 47:
        failures.append(f"claude log: fill reads {stats['context_fill']!r}")
    return failures


def test_claude_log_cursor_splits_a_response(env: Env) -> list[str]:
    """A run that stops between two records of one response leaves the
    next run to count the rest of it without a second turn."""
    failures = []
    lines = claude_log_lines(time.time())
    log = env.tmp / "session.jsonl"
    # The first run ends after the response's second record.
    log.write_text("".join(line + "\n" for line in lines[:3]))
    saved = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_STATE_HOME"] = str(env.tmp / "state")
    try:
        first = lane.log_progress(log, 2000, time.time(),
                                  lane._count_claude_log)
        with open(log, "a") as handle:
            handle.write("".join(line + "\n" for line in lines[3:]))
        second = lane.log_progress(log, 2000, time.time(),
                                   lane._count_claude_log)
    finally:
        if saved is None:
            del os.environ["XDG_STATE_HOME"]
        else:
            os.environ["XDG_STATE_HOME"] = saved
    if first["turns"] != 1:
        failures.append(f"claude cursor: first run read {first['turns']!r}")
    if second["turns"] != 2:
        failures.append(f"claude cursor: second run read "
                        f"{second['turns']!r}")
    if second["tool_calls"] != {"Bash": 2, "Read": 1}:
        failures.append(f"claude cursor: tool calls read "
                        f"{second['tool_calls']!r}")
    return failures


def progress_in(env: Env, log: Path, count=lane._count_log) -> dict:
    """One `log_progress` run against the test's own cursor directory."""
    saved = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_STATE_HOME"] = str(env.tmp / "state")
    try:
        return lane.log_progress(log, 2000, time.time(), count)
    finally:
        if saved is None:
            del os.environ["XDG_STATE_HOME"]
        else:
            os.environ["XDG_STATE_HOME"] = saved


def test_pi_log_total(env: Env) -> list[str]:
    """Tokens sum every response; context fill follows the last."""
    log = env.tmp / "session.jsonl"
    log.write_text("".join(json.dumps({
        "type": "message", "message": {"role": "assistant", "content": [],
                                       "usage": usage}}) + "\n"
        for usage in ({"input": 10, "output": 1, "cacheRead": 5,
                       "totalTokens": 16},
                      {"input": 20, "output": 2, "cacheRead": 6,
                       "totalTokens": 28},
                      {"input": 30, "output": 3, "cacheRead": 7,
                       "totalTokens": 1000})))
    stats = progress_in(env, log)
    failures = []
    if stats["tokens"] != {"input": 60, "output": 6, "cache_read": 18}:
        failures.append(f"pi total: tokens read {stats['tokens']!r}")
    if stats["context_fill"] != 50:
        failures.append(f"pi total: fill reads {stats['context_fill']!r}")
    return failures


def test_claude_log_total_adds_a_response_once(env: Env) -> list[str]:
    """A response split across records adds once, in one run or across
    two, and the two give the same total."""
    failures = []
    lines = claude_log_lines(time.time())
    whole = env.tmp / "whole.jsonl"
    whole.write_text("".join(line + "\n" for line in lines))
    want = progress_in(env, whole, lane._count_claude_log)["tokens"]
    if want != {"input": 115, "output": 60, "cache_read": 1300}:
        failures.append(f"claude total: one run reads {want!r}")
    split = env.tmp / "split.jsonl"
    split.write_text("".join(line + "\n" for line in lines[:3]))
    progress_in(env, split, lane._count_claude_log)
    with open(split, "a") as handle:
        handle.write("".join(line + "\n" for line in lines[3:]))
    got = progress_in(env, split, lane._count_claude_log)["tokens"]
    if got != want:
        failures.append(f"claude total: two runs read {got!r} "
                        f"rather than {want!r}")
    return failures


def test_log_cursor_without_a_total_recounts(env: Env) -> list[str]:
    """A cursor from before the total was kept would give a partial
    total, so the log is counted again from its start."""
    failures = []
    log = env.tmp / "session.jsonl"
    log.write_text("".join(line + "\n"
                           for line in claude_log_lines(time.time())))
    saved = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_STATE_HOME"] = str(env.tmp / "state")
    try:
        lane._write_cursor(lane._cursor_path(log), {
            "offset": log.stat().st_size, "turns": 2, "last_message_id":
            "msg_2", "usage": {"input": 10, "output": 40, "cacheRead": 900,
                               "totalTokens": 953}})
    finally:
        if saved is None:
            del os.environ["XDG_STATE_HOME"]
        else:
            os.environ["XDG_STATE_HOME"] = saved
    stats = progress_in(env, log, lane._count_claude_log)
    if stats["turns"] != 2:
        failures.append(f"old cursor: turns read {stats['turns']!r}")
    if stats["tokens"] != {"input": 115, "output": 60, "cache_read": 1300}:
        failures.append(f"old cursor: tokens read {stats['tokens']!r}")
    return failures


def test_claude_lease_progress(env: Env) -> list[str]:
    """A claude lease as the keeper holds it names its log by the
    harness session, not by the coordinator that claimed it."""
    failures = []
    session = "0123456789abcdef0123456789abcdef"
    worktree = env.tmp / "wt" / "tooling-9"
    worktree.mkdir(parents=True)
    env.cfg["profiles"]["opus"]["context_window"] = 2000
    env.write_config(env.cfg)
    directory = (env.tmp / "projects"
                 / re.sub(r"[^A-Za-z0-9]", "-", str(worktree)))
    directory.mkdir(parents=True)
    (directory / "01234567-89ab-cdef-0123-456789abcdef.jsonl").write_text(
        "".join(line + "\n" for line in claude_log_lines(time.time())))
    lease = {"harness": "claude", "profile": "opus",
             "worktree": str(worktree), "session": "claudeagent-x",
             "harness_session": session}
    saved = (lane.CLAUDE_SESSIONS_DIR, os.environ.get("XDG_STATE_HOME"))
    lane.CLAUDE_SESSIONS_DIR = str(env.tmp / "projects")
    os.environ["XDG_STATE_HOME"] = str(env.tmp / "state")
    try:
        stats = lane.lease_progress(lane.Local(), lease,
                                    lane.load_config(env.config), None,
                                    time.time())
    finally:
        lane.CLAUDE_SESSIONS_DIR = saved[0]
        if saved[1] is None:
            del os.environ["XDG_STATE_HOME"]
        else:
            os.environ["XDG_STATE_HOME"] = saved[1]
    if stats.get("turns") != 2:
        failures.append(f"claude lease: turns read {stats.get('turns')!r}")
    if stats.get("context_fill") != 47:
        failures.append(f"claude lease: fill reads "
                        f"{stats.get('context_fill')!r}")
    return failures


def test_claude_lease_progress_configured_root(env: Env) -> list[str]:
    """The reporter reads a Claude lane's log under [metrics]
    claude_sessions, where a launcher with its own config dir files it,
    and not under the default."""
    failures = []
    session = "0123456789abcdef0123456789abcdef"
    worktree = env.tmp / "wt" / "tooling-9"
    worktree.mkdir(parents=True)
    root = env.tmp / "state" / "claude-lane" / "projects"
    env.cfg["profiles"]["opus"]["context_window"] = 2000
    env.cfg["metrics"] = {"claude_sessions": str(root)}
    env.write_config(env.cfg)
    directory = root / re.sub(r"[^A-Za-z0-9]", "-", str(worktree))
    directory.mkdir(parents=True)
    (directory / "01234567-89ab-cdef-0123-456789abcdef.jsonl").write_text(
        "".join(line + "\n" for line in claude_log_lines(time.time())))
    lease = {"harness": "claude", "profile": "opus",
             "worktree": str(worktree), "session": "claudeagent-x",
             "harness_session": session}
    saved = (lane.CLAUDE_SESSIONS_DIR, os.environ.get("XDG_STATE_HOME"))
    # The default names a directory with no logs in it.
    lane.CLAUDE_SESSIONS_DIR = str(env.tmp / "default-projects")
    os.environ["XDG_STATE_HOME"] = str(env.tmp / "cursors")
    try:
        cfg = lane.load_config(env.config)
        stats = lane.lease_progress(lane.Local(), lease, cfg, None,
                                    time.time())
    finally:
        lane.CLAUDE_SESSIONS_DIR = saved[0]
        if saved[1] is None:
            del os.environ["XDG_STATE_HOME"]
        else:
            os.environ["XDG_STATE_HOME"] = saved[1]
    # The [metrics] table leaves the other settings as they were.
    if cfg.worktree_root != env.worktree_root:
        failures.append(f"configured root: worktree_root reads "
                        f"{cfg.worktree_root}")
    if stats.get("turns") != 2:
        failures.append(f"configured root: turns read "
                        f"{stats.get('turns')!r}")
    if stats.get("tokens") != {"input": 115, "output": 60,
                               "cache_read": 1300}:
        failures.append(f"configured root: tokens read "
                        f"{stats.get('tokens')!r}")
    return failures


def test_claude_log_path(env: Env) -> list[str]:
    """The log is named by the worktree and the dashed session id, as
    the launcher files it, and a log not written yet is None."""
    failures = []
    session = "0123456789abcdef0123456789abcdef"
    worktree = "/home/u/wt/tooling_3.63"
    directory = (env.home / "claude-lane" / "config" / "projects"
                 / "-home-u-wt-tooling-3-63")
    saved = os.environ.get("HOME")
    os.environ["HOME"] = str(env.home)
    try:
        if lane.claude_session_log(worktree, session) is not None:
            failures.append("claude path: a missing log was named")
        directory.mkdir(parents=True)
        log = directory / "01234567-89ab-cdef-0123-456789abcdef.jsonl"
        log.write_text("")
        if lane.claude_session_log(worktree, session) != log:
            failures.append(f"claude path: read "
                            f"{lane.claude_session_log(worktree, session)!r}")
        if lane.claude_session_log(worktree, "") is not None:
            failures.append("claude path: an empty session named a log")
    finally:
        if saved is None:
            del os.environ["HOME"]
        else:
            os.environ["HOME"] = saved
    empty = lane.log_progress(None, 2000, time.time(),
                              lane._count_claude_log)
    if any(value is not None for value in empty.values()):
        failures.append(f"claude path: a missing log reports {empty!r}")
    return failures


def test_report_log_cursor(env: Env) -> list[str]:
    """The log counts are cumulative, kept in a cursor between runs.

    The reporter is a oneshot: every report cycle is a fresh process,
    so what it read before lives in a file under the state directory.
    A run reads only the lines after its cursor, a log that grew adds
    only its new lines, and a log that stops short of the cursor was
    replaced and starts again.
    """
    failures = []
    if env.spawn(5, harness="pi").returncode != 0:
        return ["report log cursor: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    worktree = lane_worktree(env, 5)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    state = {"XDG_STATE_HOME": str(env.tmp / "state")}

    def log_line(tool: str | None, usage: dict | None) -> str:
        parts = [{"type": "text", "text": "work " * 12}]
        if tool is not None:
            parts.append({"type": "toolCall", "name": tool, "arguments": {}})
        message = {"role": "assistant", "content": parts}
        if usage is not None:
            message["usage"] = usage
        return json.dumps({"type": "message", "timestamp": "2026-01-01T00:00:00.000Z",
                           "message": message})

    usage = {"input": 100, "output": 50, "cacheRead": 10, "totalTokens": 160}
    first = [log_line("bash", usage)] \
        + [log_line(None, usage) for _ in range(8500)] \
        + [log_line("edit", usage)]
    log = write_session_log(env, worktree, first)
    if log.stat().st_size <= 1_000_000:
        return ["report log cursor: the first chunk does not pass the old "
                "tail limit the counts once lost their head to"]

    def report() -> dict:
        result = env.run("report", extra=state)
        if result.returncode != 0:
            failures.append(f"report log cursor: the report failed: "
                            f"{result.stderr.strip()!r}")
            return {}
        live = keeper_now(env)
        return (live[0].get("stats") or {}) if live else {}

    def cursor() -> dict:
        files = list((env.tmp / "state" / "agent-tools" / "lane-report")
                     .glob("*.json"))
        if len(files) != 1:
            failures.append(f"report log cursor: the state directory holds "
                            f"{len(files)} cursors, not one")
            return {}
        return json.loads(files[0].read_text())

    stats = report()
    if stats.get("turns") != len(first):
        failures.append(f"report log cursor: the first run reads "
                        f"{stats.get('turns')!r} turns rather than "
                        f"{len(first)}")
    if stats.get("tool_calls") != {"bash": 1, "edit": 1}:
        failures.append(f"report log cursor: the first run reads "
                        f"{stats.get('tool_calls')!r}")
    place = cursor()
    if place.get("offset") != log.stat().st_size:
        failures.append(f"report log cursor: the cursor sits at "
                        f"{place.get('offset')!r} rather than the log's end")

    # The log grows, and a line already counted changes under the
    # cursor's feet: only the new lines are counted, so the change the
    # cursor passed stays unread.
    text = log.read_text()
    log.write_text(text.replace('"bash"', '"edit"', 1)
                   + log_line("bash", usage) + "\n"
                   + log_line("read", usage) + "\n")
    stats = report()
    if stats.get("turns") != len(first) + 2:
        failures.append(f"report log cursor: the second run reads "
                        f"{stats.get('turns')!r} turns rather than "
                        f"{len(first) + 2}")
    if stats.get("tool_calls") != {"bash": 2, "edit": 1, "read": 1}:
        failures.append(f"report log cursor: the second run counts the "
                        f"lines it already had: {stats.get('tool_calls')!r}")
    if stats.get("last_tool") != "read":
        failures.append(f"report log cursor: the last tool reads "
                        f"{stats.get('last_tool')!r}")
    if cursor().get("offset") != log.stat().st_size:
        failures.append("report log cursor: the cursor did not follow the "
                        "log's growth")

    # A log shorter than the cursor was replaced: the counts start again.
    write_session_log(env, worktree, [log_line(None, usage) for _ in range(3)])
    stats = report()
    if stats.get("turns") != 3:
        failures.append(f"report log cursor: a replaced log reads "
                        f"{stats.get('turns')!r} turns rather than 3")
    if stats.get("tool_calls") is not None:
        failures.append(f"report log cursor: a replaced log reads "
                        f"{stats.get('tool_calls')!r} tool calls")

    # An undecodable line is skipped like malformed JSON, cursor past
    # it: the record after it still counts, and a second run reads
    # nothing new.
    write_session_log(env, worktree,
                      [log_line(None, usage), log_line("bash", usage)])
    log.write_bytes(b'{"bad": "\xff"}\n' + log.read_bytes())
    stats = report()
    if stats.get("turns") != 2:
        failures.append(f"report log cursor: an undecodable line costs "
                        f"{stats.get('turns')!r} turns rather than 2")
    if stats.get("last_tool") != "bash":
        failures.append(f"report log cursor: an undecodable line costs the "
                        f"record after it: {stats.get('last_tool')!r}")
    if cursor().get("offset") != log.stat().st_size:
        failures.append("report log cursor: an undecodable line leaves the "
                        "cursor short of the log's end")
    stats = report()
    if stats.get("turns") != 2:
        failures.append(f"report log cursor: the second run over an "
                        f"undecodable line reads {stats.get('turns')!r} "
                        f"turns rather than 2")
    return failures


def test_report_progress_missing(env: Env) -> list[str]:
    """A worktree or log that is missing never fails the report.

    The stats it would have given read empty, and the dashboard shows
    a dash for each.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["report progress missing: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    shutil.rmtree(lane_worktree(env, 5))
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    result = env.run("report")
    if result.returncode != 0:
        failures.append(f"report progress missing: the report failed: "
                        f"{result.stderr.strip()!r}")
        return failures
    live = keeper_now(env)
    if not live:
        failures.append("report progress missing: the keeper holds no live "
                        "lease")
        return failures
    stats = live[0].get("stats") or {}
    for key in ("commits", "files", "inserted", "turns", "tool_calls",
                "last_tool", "tokens", "context_fill", "checks"):
        if stats.get(key) is not None:
            failures.append(f"report progress missing: {key} reads "
                            f"{stats.get(key)!r} rather than nothing")
    return failures


# The two providers' answers, copied from live calls with made-up
# numbers. z.AI names a window by its `(unit, number)` pair -- (3, 5) is
# the 5-hour one, (6, 1) the week -- and MiniMax reports what is left of
# the text models' quota under `general`.
ZAI_SHAPE = {
    "code": 0,
    "message": "Success",
    "data": {
        "level": "Pro",
        "limits": [
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5,
             "usage": 100000, "currentValue": 78000, "remaining": 22000,
             "percentage": 78.0, "nextResetTime": 1_770_000_000_000},
            {"type": "CREDIT_LIMIT", "unit": 6, "number": 1,
             "usage": 500000, "currentValue": 487500, "remaining": 12500,
             "percentage": 97.5, "nextResetTime": 1_770_600_000_000},
        ],
    },
}

MINIMAX_SHAPE = {
    "base_resp": {"status_code": 0, "status_msg": "succeeded"},
    "model_remains": [
        {"model_name": "general",
         "current_interval_total_count": 500,
         "current_interval_used_count": 295,
         "current_interval_remaining_percent": 41,
         "end_time": 1_770_000_000_000,
         "current_weekly_total_count": 5000,
         "current_weekly_used_count": 4400,
         "current_weekly_remaining_percent": 12,
         "weekly_end_time": 1_770_600_000_000},
        {"model_name": "video-01",
         "current_interval_remaining_percent": 99,
         "end_time": 1_770_000_000_000,
         "current_weekly_remaining_percent": 99,
         "weekly_end_time": 1_770_600_000_000},
    ],
}


def key_file(env: Env, name: str, var: str, key: str) -> Path:
    """An env file holding one plan key, as the proxies read it."""
    path = env.tmp / f"{name}.env"
    path.write_text(f"# the plan key\nexport {var}=\"{key}\"\n")
    return path


def quota_settings(env: Env, pools: dict[str, tuple[str, Path, str]]) -> None:
    """The `[quota.<pool>]` tables, and the pools they belong to."""
    cfg = env.cfg
    cfg["quotas"] = {}
    for pool, (provider, env_file, key_var) in pools.items():
        cfg["pools"].setdefault(pool, 2)
        cfg["quotas"][pool] = {"provider": provider,
                               "env_file": str(env_file),
                               "key_var": key_var}
    env.write_config(cfg)


def hosted_pools(env: Env) -> None:
    """Both providers configured, each reading its own key file."""
    quota_settings(env, {
        "glm": ("zai", key_file(env, "zai", "ZAI_PLAN_API_KEY", ZAI_KEY),
                "ZAI_PLAN_API_KEY"),
        "minimax": ("minimax",
                    key_file(env, "minimax", "MINIMAX_API_KEY", MINIMAX_KEY),
                    "MINIMAX_API_KEY"),
    })


# The token the claude cases hold. It is a phrase nothing else on the
# host says, so a leak into a snapshot, a log line or a keeper request
# reads as the failure it is.
CLAUDE_TOKEN = "test-token-claude-oauth-window"

# The answer Anthropic's endpoint gives, trimmed.
CLAUDE_SHAPE = {
    "five_hour": {"utilization": 11.0, "utilization_precise": 10.2,
                  "resets_at": "2026-12-07T09:20:00.265691+00:00"},
    "seven_day": {"utilization": 24.0, "utilization_precise": 24.0,
                  "resets_at": "2026-12-09T07:00:00.265714+00:00"},
    "seven_day_opus": None,
}

# The epoch seconds those two reset times are.
CLAUDE_RESETS = {"5h": 1_796_635_200.265691, "week": 1_796_799_600.265714}


def claude_credentials(env: Env, name: str = "claude",
                       token: str = CLAUDE_TOKEN,
                       expires: float | None = None) -> Path:
    """The file Claude Code keeps its login in."""
    path = env.tmp / f"{name}.credentials.json"
    path.write_text(json.dumps(
        {"claudeAiOauth": {
            "accessToken": token,
            "expiresAt": (time.time() * 1000.0 + 3600_000.0
                          if expires is None else expires),
            "refreshToken": "test-refresh-token",
            "scopes": ["user:inference"]}}))
    return path


def claude_settings(env: Env, name: str = "claude",
                    credentials: Path | None = None) -> None:
    """The claude quota, beside the quotas the settings already hold."""
    cfg = env.cfg
    cfg.setdefault("quotas", {})[name] = {
        "provider": "claude",
        "credentials_file": str(credentials if credentials is not None
                                else claude_credentials(env))}
    env.write_config(cfg)


def claude_report(env: Env, *args: str,
                  extra: dict | None = None
                  ) -> tuple[list[dict], str, str, int, str]:
    """One report run, and everything the run left behind.

    The keeper that records the post relays it to the real one, so the
    rows the keeper holds and the body it was sent are both read.
    """
    real = env.keeper_url
    recorder = RecordingKeeper(forward=real)
    try:
        env.keeper_url = recorder.url
        env.write_config(env.cfg)
        result = env.run("report", *args,
                         extra=extra if extra is not None
                         else env.quota_env())
        return (env.quota_rows(), result.stdout, result.stderr,
                result.returncode, "\n".join(recorder.bodies))
    finally:
        recorder.close()
        env.keeper_url = real
        env.write_config(env.cfg)


def token_leaks(env: Env, stdout: str, stderr: str, posted: str,
                rows: list[dict]) -> list[str]:
    """Where the claude token must not be.

    The token buys the plan, and a token that reaches a log or a record
    is a token somebody else can spend.
    """
    left = "\n".join(path.read_text(errors="replace")
                     for path in (env.tmp / "state").rglob("*")
                     if path.is_file())
    failures = []
    for where, text in (("the run's output", stdout + stderr),
                        ("the keeper request", posted),
                        ("the keeper's rows", json.dumps(rows)),
                        ("the state left behind", left)):
        if CLAUDE_TOKEN in text:
            failures.append(f"the claude token is in {where}")
    return failures


def quota_row(rows: list[dict], pool: str, window: str) -> dict | None:
    """The row one pool's window came back as."""
    return next((row for row in rows
                 if row.get("pool") == pool and row.get("window") == window),
                None)


def error_row(rows: list[dict], pool: str) -> dict | None:
    """The row one pool's failed fetch came back as."""
    return next((row for row in rows
                 if row.get("pool") == pool and row.get("error")), None)


def reported_quotas(env: Env,
                    extra: dict | None = None) -> tuple[list, str, int, list]:
    """One report run: the rows the keeper holds, what the run said,
    its exit status, and the leases it reported."""
    result = env.run("report", extra=extra if extra is not None
                     else env.quota_env())
    return (env.quota_rows(), result.stderr, result.returncode,
            keeper_now(env))


def test_report_quota_windows(env: Env) -> list[str]:
    """Both providers' shapes come to the same rows.

    A hosted pool carries a cap besides its own size, and the two plans
    name their windows nothing alike: z.AI gives a used percent under an
    opaque `(unit, number)` pair, MiniMax a remaining percent under
    `general`. The keeper is given one row either way.
    """
    failures = []
    hosted_pools(env)
    if env.spawn(5).returncode != 0:
        return ["quota windows: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    provider = env.quota_provider
    provider.answer("/limit", ZAI_SHAPE)
    provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, err, code, live = reported_quotas(env)
    if code != 0:
        return [f"quota windows: the report failed: {err.strip()!r}"]
    for pool, window, used in (("glm", "5h", 78.0), ("glm", "week", 97.5),
                               ("minimax", "5h", 59.0),
                               ("minimax", "week", 88.0)):
        row = quota_row(rows, pool, window)
        if row is None:
            failures.append(f"quota windows: no {window} row for {pool}: "
                            f"{rows!r}")
        elif row.get("used_percent") != used:
            failures.append(f"quota windows: {pool} {window} reads "
                            f"{row.get('used_percent')!r} used rather than "
                            f"{used!r}")
        if not row or not row.get("resets_at") or not row.get("fetched_at"):
            failures.append(f"quota windows: {pool} {window} names no time: "
                            f"{row!r}")
    if len(rows) != 4:
        failures.append(f"quota windows: {len(rows)} rows rather than four: "
                        f"{rows!r}")
    # MiniMax's own total is the `general` entry. A per-model entry rides
    # beside it, and would read 1.0 here.
    if any(row.get("used_percent") == 1.0 for row in rows):
        failures.append("quota windows: a per-model MiniMax entry was read "
                        "for the plan")
    asked = dict(provider.headers())
    if asked.get("/limit") != ZAI_KEY:
        failures.append(f"quota windows: z.AI was asked with "
                        f"{asked.get('/limit')!r}")
    if asked.get("/remains") != f"Bearer {MINIMAX_KEY}":
        failures.append(f"quota windows: MiniMax was asked with "
                        f"{asked.get('/remains')!r}")
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota windows: the lane was not reported: {live!r}")
    return failures


def test_report_quota_unknown_window(env: Env) -> list[str]:
    """A z.AI window nobody mapped is named, never guessed.

    The endpoint is undocumented, so a pair off the table is an unknown
    window. `nextResetTime` says when a window rolls over and never how
    long it is: guessing from it puts a weekly number under a 5-hour
    label the first time a plan adds a pair.
    """
    shape = json.loads(json.dumps(ZAI_SHAPE))
    shape["data"]["limits"].append(
        {"type": "CREDIT_LIMIT", "unit": 9, "number": 2, "percentage": 50.0,
         "nextResetTime": 1_770_100_000_000})
    failures = []
    hosted_pools(env)
    provider = env.quota_provider
    provider.answer("/limit", shape)
    provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"unknown window: the report failed: {err.strip()!r}"]
    row = error_row(rows, "glm")
    if not row or row.get("error") != "unknown_window":
        failures.append(f"unknown window: glm reads {row!r} rather than a "
                        "row naming an unknown window")
    for window in ("5h", "week"):
        if quota_row(rows, "glm", window) is None:
            failures.append(f"unknown window: a pair nobody mapped cost the "
                            f"{window} row")
    if quota_row(rows, "minimax", "5h") is None:
        failures.append("unknown window: the other provider went unreported")
    return failures


def test_report_quota_bad_shape(env: Env) -> list[str]:
    """An answer off the documented shape says so.

    A provider that changed its response failed the fetch: a bar at zero
    would tell a waiting lane the plan was spent, and the answer said
    nothing of the kind.
    """
    failures = []
    hosted_pools(env)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    # MiniMax names the time each window rolls over, and an entry with
    # no end time is a bad answer: the idle rule belongs to z.AI alone.
    no_end = {"base_resp": {"status_code": 0, "status_msg": "succeeded"},
              "model_remains": [
                  {"model_name": "general",
                   "current_interval_total_count": 500,
                   "current_interval_used_count": 295,
                   "current_interval_remaining_percent": 41,
                   "current_weekly_total_count": 5000,
                   "current_weekly_used_count": 4400,
                   "current_weekly_remaining_percent": 12,
                   "weekly_end_time": 1_770_600_000_000}]}
    for name, path, body, pool, gone in (
            ("no data", "/limit", {"code": 0}, "glm", ("5h", "week")),
            ("limits that is not a list", "/limit",
             {"data": {"limits": "none"}}, "glm", ("5h", "week")),
            ("a percent that is a string", "/limit",
             {"data": {"limits": [{"unit": 3, "number": 5,
                                    "percentage": "most",
                                    "nextResetTime": 1}]}},
             "glm", ("5h", "week")),
            ("a reset time that is not one", "/limit",
             {"data": {"limits": [{"unit": 6, "number": 1,
                                    "percentage": 12.0,
                                    "nextResetTime": "soon"}]}},
             "glm", ("5h", "week")),
            ("a negative percent", "/limit",
             {"data": {"limits": [{"unit": 3, "number": 5,
                                    "percentage": -4.0,
                                    "nextResetTime": 1_770_000_000_000}]}},
             "glm", ("5h", "week")),
            ("a MiniMax entry with no end time", "/remains", no_end,
             "minimax", ("5h",))):
        env.quota_provider.answer(path, body)
        asked = len(env.quota_provider.headers())
        env.quota_expire()
        rows, _err, code, _live = reported_quotas(env)
        if code != 0:
            failures.append(f"bad shape ({name}): the report failed")
            continue
        if len(env.quota_provider.headers()) == asked:
            failures.append(f"bad shape ({name}): the providers were not "
                            "asked, so the row is the last run's")
        row = error_row(rows, pool)
        if not row or row.get("error") != "bad_response":
            failures.append(f"bad shape ({name}): {pool} reads {row!r} rather "
                            "than a row naming a bad response")
        for window in gone:
            if quota_row(rows, pool, window):
                failures.append(f"bad shape ({name}): {pool} still has a "
                                f"{window} number from an answer that had "
                                f"none: {rows!r}")
    return failures


def test_report_quota_idle_window(env: Env) -> list[str]:
    """A z.AI window that has not started reads as a percent, not a failure.

    z.AI leaves the reset time out of a window it has not begun, and the
    plan has used nothing: the row read as a failed fetch, and the
    dashboard showed `bad_response` over a window standing at zero.
    """
    failures = []
    hosted_pools(env)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    # The live shape: a 5-hour window at zero with no reset time, and a
    # week at its cap with one.
    idle = {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 0,
            "currentValue": 0, "remaining": 100000, "percentage": 0}
    week = {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 500000,
            "currentValue": 500000, "remaining": 0, "percentage": 100,
            "nextResetTime": 1_796_523_500_984}
    env.quota_provider.answer("/limit", {"code": 0, "message": "Success",
                                         "data": {"level": "Pro",
                                                  "limits": [idle, week]}})
    rows, err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"idle window: the report failed: {err.strip()!r}"]
    row = quota_row(rows, "glm", "5h")
    if row is None:
        failures.append(f"idle window: glm has no 5h row: {rows!r}")
    elif row.get("error"):
        failures.append(f"idle window: the 5h row is an error: {row!r}")
    else:
        if row.get("used_percent") != 0.0:
            failures.append(f"idle window: the 5h row reads "
                            f"{row.get('used_percent')!r} used rather than "
                            "0.0")
        if row.get("resets_at") is not None:
            failures.append(f"idle window: the 5h row names a reset time: "
                            f"{row!r}")
    week_row = quota_row(rows, "glm", "week")
    if week_row is None or week_row.get("used_percent") != 100.0 \
            or not week_row.get("resets_at"):
        failures.append(f"idle window: the week row reads {week_row!r} rather "
                        "than a full window with a reset time")
    # The key present with a null value, a percent of a string and a
    # percent below zero are all bad answers.
    for name, entry in (("a null reset time", {**idle, "nextResetTime": None}),
                        ("a percent that is a string",
                         {**idle, "percentage": "most"}),
                        ("a negative percent", {**idle, "percentage": -4.0})):
        env.quota_provider.answer("/limit", {"code": 0, "data": {
            "limits": [entry, week]}})
        env.quota_expire()
        rows, _err, code, _live = reported_quotas(env)
        if code != 0:
            failures.append(f"idle window ({name}): the report failed")
            continue
        row = error_row(rows, "glm")
        if not row or row.get("error") != "bad_response":
            failures.append(f"idle window ({name}): glm reads {row!r} rather "
                            "than a row naming a bad response")
        if quota_row(rows, "glm", "5h"):
            failures.append(f"idle window ({name}): glm still has a number "
                            f"from an answer that had none: {rows!r}")
    return failures


def test_report_quota_http_error(env: Env) -> list[str]:
    """A refused key costs its own row, and names its status.

    The status is all of what the provider's answer is kept for: the
    body may name the account the key buys, so it goes no further than
    the socket it arrived on.
    """
    failures = []
    hosted_pools(env)
    if env.spawn(5).returncode != 0:
        return ["quota http: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.quota_provider.answer(
        "/limit", {"detail": "invalid api key for this plan"}, status=401)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, err, code, live = reported_quotas(env)
    if code != 0:
        return [f"quota http: the report failed: {err.strip()!r}"]
    row = error_row(rows, "glm")
    if not row or row.get("error") != "http_401":
        failures.append(f"quota http: glm reads {row!r} rather than a row "
                        "naming status 401")
    if quota_row(rows, "minimax", "week") is None:
        failures.append("quota http: the provider that answered went "
                        "unreported")
    if "invalid api key" in err or "invalid api key" in str(rows):
        failures.append("quota http: the provider's body was kept")
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota http: the lane was not reported: {live!r}")
    return failures


def test_report_quota_timeout(env: Env) -> list[str]:
    """A provider too slow to answer costs a row, and the report goes on.

    The fetch keeps its own clock, and the leases are the run's own work.
    """
    failures = []
    hosted_pools(env)
    if env.spawn(5).returncode != 0:
        return ["quota timeout: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.quota_provider.delay = 1.0
    env.quota_provider.answer("/limit", ZAI_SHAPE)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, live = reported_quotas(
        env, {**env.quota_env(), "LANE_QUOTA_TIMEOUT": "0.2"})
    if code != 0:
        return [f"quota timeout: the report failed with {code}"]
    if len(rows) != 2:
        failures.append(f"quota timeout: {len(rows)} rows rather than one "
                        f"per pool: {rows!r}")
    for row in rows:
        if row.get("error") != "timeout":
            failures.append(f"quota timeout: {row.get('pool')} reads "
                            f"{row!r} rather than a row naming a timeout")
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota timeout: the lane was not reported: {live!r}")
    return failures


def test_report_quota_missing_key(env: Env) -> list[str]:
    """A key that is missing is a row saying so, asked of nobody.

    Two ways to be missing: the file gone, or the file holding no such
    name. Each costs the request as well as the number, since a provider
    with nothing to offer would only refuse the call.
    """
    failures = []
    quota_settings(env, {
        "glm": ("zai", env.tmp / "no-such-plan.env", "ZAI_PLAN_API_KEY"),
        "minimax": ("minimax",
                    key_file(env, "other", "SOMETHING_ELSE", "not-a-key"),
                    "MINIMAX_API_KEY"),
    })
    if env.spawn(5).returncode != 0:
        return ["quota key: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, live = reported_quotas(env)
    if code != 0:
        return [f"quota key: the report failed with {code}"]
    for pool, key in (("glm", "no_env_file"), ("minimax", "no_key")):
        row = error_row(rows, pool)
        if not row or row.get("error") != key:
            failures.append(f"quota key: {pool} reads {row!r} rather than a "
                            f"row naming {key!r}")
    if env.quota_provider.headers():
        failures.append(f"quota key: a provider was asked without a key: "
                        f"{env.quota_provider.headers()!r}")
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota key: the lane was not reported: {live!r}")
    return failures


def test_report_quota_throttled(env: Env) -> list[str]:
    """The providers are asked on the minutes the answer changes.

    The report runs every minute and a plan's windows are hours wide: a
    provider asked once a minute is a fetch that costs the report its
    time for nothing, and the number it gives is the one it gave before.
    """
    failures = []
    hosted_pools(env)
    provider = env.quota_provider
    provider.answer("/limit", ZAI_SHAPE)
    provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    state = env.tmp / "state" / "agent-tools" / "lane-report" / "quota.json"
    for run in (1, 2):
        _rows, _err, code, _live = reported_quotas(env)
        if code != 0:
            failures.append(f"quota throttle: report {run} failed")
        if len(provider.headers()) != 2:
            failures.append(f"quota throttle: report {run} asked "
                            f"{len(provider.headers())} times within five "
                            "minutes of the first")
    if not state.is_file():
        return failures + ["quota throttle: the run left no time to age"]
    # The five minutes pass, and the providers are asked again.
    state.write_text(json.dumps(
        {"fetched_at": time.time() - lane.QUOTA_FETCH_SECONDS - 1}))
    _rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        failures.append("quota throttle: the report after the window failed")
    if len(provider.headers()) != 4:
        failures.append(f"quota throttle: {len(provider.headers())} calls "
                        "after the window passed, not four")
    return failures


def test_report_quota_unconfigured(env: Env) -> list[str]:
    """A pool with no `[quota]` table asks nothing and shows no row."""
    failures = []
    if env.spawn(5).returncode != 0:
        return ["quota unconfigured: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, live = reported_quotas(env)
    if code != 0:
        failures.append("quota unconfigured: the report failed")
    if rows:
        failures.append(f"quota unconfigured: the keeper holds {rows!r}")
    if env.quota_provider.headers():
        failures.append("quota unconfigured: a provider was asked")
    state = env.tmp / "state" / "agent-tools" / "lane-report" / "quota.json"
    if state.exists():
        failures.append("quota unconfigured: the run wrote a fetch time")
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota unconfigured: the lane was not reported: "
                        f"{live!r}")
    return failures


def test_report_quota_key_stays_home(env: Env) -> list[str]:
    """No plan key leaves the agent host.

    The keeper is given numbers, and the reporter's own output is a line
    or two of its own. The case records every byte the reporter posts and
    looks for the key in it, in the run's output, and in the state the
    run leaves behind.
    """
    failures = []
    hosted_pools(env)
    recorder = RecordingKeeper()
    try:
        env.quota_provider.answer("/limit", ZAI_SHAPE)
        env.quota_provider.answer("/remains", MINIMAX_SHAPE)
        env.keeper_url = recorder.url
        env.token = TOKENS["reporter"]
        env.write_config(env.cfg)
        _rows, err, code, _live = reported_quotas(env)
        if code != 0:
            failures.append(f"quota key home: the report failed: {err!r}")
        posted = "\n".join(recorder.bodies)
        if "snapshots" not in posted:
            failures.append(f"quota key home: nothing was posted: "
                            f"{recorder.bodies!r}")
        left = "\n".join(path.read_text(errors="replace")
                         for path in (env.tmp / "state").rglob("*")
                         if path.is_file())
        for name, key in (("z.AI", ZAI_KEY), ("MiniMax", MINIMAX_KEY)):
            for where, text in (("the keeper request", posted),
                                ("the run's output", err),
                                ("the state left behind", left)):
                if key in text:
                    failures.append(f"quota key home: the {name} key is in "
                                    f"{where}")
        asked = dict(env.quota_provider.headers())
        if asked.get("/limit") != ZAI_KEY \
                or asked.get("/remains") != f"Bearer {MINIMAX_KEY}":
            failures.append("quota key home: the providers were not given "
                            f"their keys: {asked!r}")
    finally:
        recorder.close()
    return failures


def test_report_quota_never_stops_the_report(env: Env) -> list[str]:
    """A fetch that dies outright leaves the report running.

    An endpoint the fetch cannot use is an answer that never came, and it
    costs that pool. The other pool posts, the lanes post, and the window
    the run spent is spent whether the asking worked or not.
    """
    failures = []
    hosted_pools(env)
    if env.spawn(5).returncode != 0:
        return ["quota escape: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.quota_provider.answer("/limit", ZAI_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    broken = {**env.quota_env(), "LANE_QUOTA_MINIMAX_URL": "not-a-url"}
    rows, err, code, live = reported_quotas(env, broken)
    if code != 0:
        failures.append(f"quota escape: the report failed with {code}: "
                        f"{err.strip()!r}")
    if "Traceback" in err:
        failures.append(f"quota escape: the fetch escaped: {err.strip()!r}")
    if quota_row(rows, "glm", "5h") is None:
        failures.append(f"quota escape: the pool that answered did not "
                        f"post: {rows!r}")
    row = error_row(rows, "minimax")
    if not row or row.get("error") != "bad_response":
        failures.append(f"quota escape: minimax reads {row!r} rather than a "
                        "row naming an unreadable answer")
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota escape: the lane was not reported: {live!r}")
    _rows, _err, code, _live = reported_quotas(env, broken)
    if code != 0:
        failures.append("quota escape: the second report failed")
    if len(env.quota_provider.headers()) != 1:
        failures.append(f"quota escape: {len(env.quota_provider.headers())} "
                        "asks within five minutes of the first")
    return failures


def test_report_quota_redirect(env: Env) -> list[str]:
    """A redirect costs a row, and the key goes no further.

    The default opener follows a 30x with the caller's headers copied,
    the plan key among them, to any host and onto plain http. The fetch
    declines the redirect, so the target never hears from this process
    and the row reads the status that pointed at it.
    """
    failures = []
    hosted_pools(env)
    away = StubProvider()
    try:
        env.quota_provider.redirect("/limit", f"{away.url}/drained")
        env.quota_provider.answer("/remains", MINIMAX_SHAPE)
        env.token = TOKENS["reporter"]
        env.write_config(env.cfg)
        rows, _err, code, _live = reported_quotas(env)
        if code != 0:
            return [f"quota redirect: the report failed with {code}"]
        row = error_row(rows, "glm")
        if not row or row.get("error") != "http_302":
            failures.append(f"quota redirect: glm reads {row!r} rather than "
                            "a row naming status 302")
        if away.headers():
            failures.append("quota redirect: the redirect target was asked: "
                            f"{away.headers()!r}")
        if quota_row(rows, "minimax", "week") is None:
            failures.append("quota redirect: the provider that answered went "
                            "unreported")
    finally:
        away.close()
    return failures


def test_report_quota_short_body(env: Env) -> list[str]:
    """A provider that stops mid-answer costs its own pool's rows.

    A short body is no `OSError`, so read as a socket it escapes to the
    broad guard and takes the other pool's numbers with it. Read as an
    answer that said nothing usable, it stays this pool's row.
    """
    failures = []
    hosted_pools(env)
    env.quota_provider.truncate("/limit")
    env.quota_provider.answer("/limit", ZAI_SHAPE)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"quota short: the report failed with {code}"]
    row = error_row(rows, "glm")
    if not row or row.get("error") != "bad_response":
        failures.append(f"quota short: glm reads {row!r} rather than a row "
                        "naming an unreadable answer")
    for window, used in (("5h", 59.0), ("week", 88.0)):
        got = quota_row(rows, "minimax", window)
        if not got or got.get("used_percent") != used:
            failures.append(f"quota short: minimax {window} reads {got!r} "
                            f"rather than {used}")
    return failures


def test_report_quota_keeper_without_the_route(env: Env) -> list[str]:
    """A keeper with no quota route still costs one fetch.

    The throttle counts the asking. Refusing the post is the keeper's
    own, and a report that fetched again a minute later, and again, is
    the plan key out of the process twelve times an hour for as long as
    the fault lasts.
    """
    failures = []
    hosted_pools(env)
    if env.spawn(5).returncode != 0:
        return ["quota route: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    provider = env.quota_provider
    provider.answer("/limit", ZAI_SHAPE)
    provider.answer("/remains", MINIMAX_SHAPE)
    proxy = RecordingKeeper(refuse="/api/quota", forward=env.keeper_url)
    try:
        env.keeper_url = proxy.url
        env.token = TOKENS["reporter"]
        env.write_config(env.cfg)
        for run in (1, 2):
            _rows, err, code, _live = reported_quotas(env)
            if code != 0:
                failures.append(f"quota route: report {run} failed: "
                                f"{err.strip()!r}")
            if len(provider.headers()) != 2:
                failures.append(f"quota route: report {run} asked "
                                f"{len(provider.headers())} times after a "
                                "keeper that refuses the post")
            if run == 1 and "ERR quota" not in err:
                failures.append(f"quota route: the refusal went unmentioned: "
                                f"{err.strip()!r}")
    finally:
        proxy.close()
        env.keeper_url = proxy.forward
    live = keeper_now(env)
    if not live or live[0].get("state") != "idle":
        failures.append(f"quota route: the lane was not reported: {live!r}")
    return failures


def test_report_quota_over_cap(env: Env) -> list[str]:
    """A plan past its cap reads as full.

    Nothing says either provider stops its number at exactly 100, and a
    plan that has spent more than it has is the one state the bar exists
    to show.
    """
    failures = []
    hosted_pools(env)
    over = json.loads(json.dumps(ZAI_SHAPE))
    over["data"]["limits"][0]["percentage"] = 101.0
    under = json.loads(json.dumps(MINIMAX_SHAPE))
    under["model_remains"][0]["current_weekly_remaining_percent"] = -1
    env.quota_provider.answer("/limit", over)
    env.quota_provider.answer("/remains", under)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"quota over cap: the report failed with {code}"]
    for pool, window in (("glm", "5h"), ("minimax", "week")):
        row = quota_row(rows, pool, window)
        if not row or row.get("used_percent") != 100.0:
            failures.append(f"quota over cap: {pool} {window} reads {row!r} "
                            "rather than a plan at 100 used")
    if len(rows) != 4:
        failures.append(f"quota over cap: {rows!r} rather than four rows")
    return failures


def test_report_quota_unusable_numbers(env: Env) -> list[str]:
    """A number with no finite value says so, and posts no bar.

    `json.loads` reads `Infinity` and `NaN` the way the provider wrote
    them, and `min(100.0, nan)` answers 100.0: read as a number either
    one becomes a full bar or a row the page cannot render.
    """
    failures = []
    hosted_pools(env)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    for name, path, field, value in (
            ("a reset time of Infinity", "/limit", "nextResetTime",
             float("inf")),
            ("a reset time that is NaN", "/limit", "nextResetTime",
             float("nan")),
            ("a percent that is NaN", "/limit", "percentage", float("nan")),
            ("a percent of Infinity", "/limit", "percentage", float("inf")),
            ("a remaining percent that is NaN", "/remains",
             "current_interval_remaining_percent", float("nan"))):
        pool = "glm" if path == "/limit" else "minimax"
        shape = json.loads(json.dumps(ZAI_SHAPE if path == "/limit"
                                      else MINIMAX_SHAPE))
        entry = (shape["data"]["limits"][0] if path == "/limit"
                 else shape["model_remains"][0])
        entry[field] = value
        env.quota_provider.answer(path, shape)
        asked = len(env.quota_provider.headers())
        env.quota_expire()
        rows, _err, code, _live = reported_quotas(env)
        if code != 0:
            failures.append(f"unusable number ({name}): the report failed")
            continue
        if len(env.quota_provider.headers()) == asked:
            failures.append(f"unusable number ({name}): the providers were "
                            "not asked, so the row is the last run's")
        row = error_row(rows, pool)
        if not row or row.get("error") != "bad_response":
            failures.append(f"unusable number ({name}): {pool} reads "
                            f"{row!r} rather than a row naming an "
                            "unreadable answer")
        # Every case breaks the entry of the 5-hour window.
        if quota_row(rows, pool, "5h"):
            failures.append(f"unusable number ({name}): {pool} still draws "
                            "a bar for the window that had no number")
    return failures


def test_report_quota_unpaired_unit(env: Env) -> list[str]:
    """A `unit` that is a list names no window, and costs one pool.

    The pair is looked up only when both halves are whole numbers: an
    unhashable pair raises out of the lookup, and a raise in one pool's
    shape leaves the next pool unasked and the throttle unwritten.
    """
    failures = []
    hosted_pools(env)
    shape = json.loads(json.dumps(ZAI_SHAPE))
    shape["data"]["limits"][1]["unit"] = []
    env.quota_provider.answer("/limit", shape)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"unpaired unit: the report failed with {code}"]
    row = error_row(rows, "glm")
    if not row or row.get("error") != "unknown_window":
        failures.append(f"unpaired unit: glm reads {row!r} rather than a row "
                        "naming an unknown window")
    asked = dict(env.quota_provider.headers())
    if "/remains" not in asked:
        failures.append(f"unpaired unit: MiniMax was not asked: {asked!r}")
    if quota_row(rows, "minimax", "week") is None:
        failures.append(f"unpaired unit: the other pool went unposted: "
                        f"{rows!r}")
    _rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        failures.append("unpaired unit: the second report failed")
    if len(env.quota_provider.headers()) != 2:
        failures.append(f"unpaired unit: {len(env.quota_provider.headers())} "
                        "asks within five minutes of the first")
    return failures


def test_report_quota_drip(env: Env) -> list[str]:
    """An answer that drips is a timeout, on the run's own clock.

    A timeout set on the socket covers one operation, so a byte every
    0.2 s never trips a one-second limit; the deadline is taken once, at
    the start of the request, and the read loop wakes to it.
    """
    failures = []
    hosted_pools(env)
    env.quota_provider.drip("/limit")
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    started = time.time()
    rows, _err, code, _live = reported_quotas(
        env, {**env.quota_env(), "LANE_QUOTA_TIMEOUT": "1"})
    taken = time.time() - started
    if code != 0:
        return [f"quota drip: the report failed with {code}"]
    if taken > 3.0:
        failures.append(f"quota drip: the run took {taken:.1f}s under a "
                        "one-second deadline")
    row = error_row(rows, "glm")
    if not row or row.get("error") != "timeout":
        failures.append(f"quota drip: glm reads {row!r} rather than a row "
                        "naming a timeout")
    return failures


def test_report_quota_too_much(env: Env) -> list[str]:
    """An answer past the cap is an unreadable one, read no further.

    The real answers are a few hundred bytes. The cap is what stops a
    provider sending 64 MiB into a report that runs every minute.
    """
    failures = []
    hosted_pools(env)
    fat = json.loads(json.dumps(ZAI_SHAPE))
    fat["data"]["pad"] = "x" * (2 * 1024 * 1024)
    env.quota_provider.answer("/limit", fat)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"quota cap: the report failed with {code}"]
    row = error_row(rows, "glm")
    if not row or row.get("error") != "bad_response":
        failures.append(f"quota cap: glm reads {row!r} rather than a row "
                        "naming an unreadable answer")
    if quota_row(rows, "minimax", "5h") is None:
        failures.append("quota cap: the other pool went unreported")
    return failures


def test_report_quota_reports_the_lanes_first(env: Env) -> list[str]:
    """The providers are asked after every lane has been reported.

    The case asks the record what it says at the moment a provider is
    asked: the fetch runs after the lease loop, so the state posted is
    already the one this run read.
    """
    failures = []
    hosted_pools(env)
    if env.spawn(5).returncode != 0:
        return ["quota order: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    seen: list = []

    def asked(_path: str) -> None:
        live = keeper_now(env)
        seen.append(live[0].get("state") if live else None)

    env.quota_provider.on_call = asked
    env.quota_provider.answer("/limit", ZAI_SHAPE)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"quota order: the report failed with {code}"]
    if not seen:
        return ["quota order: no provider was asked"]
    if any(state != "idle" for state in seen):
        failures.append(f"quota order: at the asking the lease read "
                        f"{seen!r}, so the providers came first")
    if quota_row(rows, "glm", "5h") is None:
        failures.append("quota order: the quota was not posted")
    return failures


def test_report_quota_brackets(env: Env) -> list[str]:
    """A body that raises on the way in costs one pool, not the run.

    `json.loads` answers a hundred kilobytes of brackets with
    `RecursionError`, which is no `ValueError`, and a read or a parse
    that raises is the same bad answer as one that arrived unreadably.
    """
    failures = []
    hosted_pools(env)
    env.quota_provider.raw("/limit", "[" * 100000)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, _err, code, _live = reported_quotas(env)
    if code != 0:
        return [f"quota brackets: the report failed with {code}"]
    row = error_row(rows, "glm")
    if not row or row.get("error") != "bad_response":
        failures.append(f"quota brackets: glm reads {row!r} rather than a "
                        "row naming an unreadable answer")
    asked = dict(env.quota_provider.headers())
    if "/remains" not in asked:
        failures.append(f"quota brackets: MiniMax was not asked: {asked!r}")
    for window in ("5h", "week"):
        if quota_row(rows, "minimax", window) is None:
            failures.append(f"quota brackets: minimax {window} did not "
                            "post beside the pool that failed")
    return failures


def test_report_quota_claude_windows(env: Env) -> list[str]:
    """Claude's two windows come to the rows the keeper draws.

    The coordinator's plan is read from Anthropic's own endpoint: a used
    percent and a reset time per window, and the key is the login the
    host already holds. The beta header is Anthropic's own, and it goes
    to Anthropic alone.
    """
    failures = []
    hosted_pools(env)
    claude_settings(env)
    env.quota_provider.answer("/oauth/usage", CLAUDE_SHAPE)
    env.quota_provider.answer("/limit", ZAI_SHAPE)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, out, err, code, posted = claude_report(env)
    if code != 0:
        return [f"quota claude: the report failed: {err.strip()!r}"]
    for window, used in (("5h", 11.0), ("week", 24.0)):
        row = quota_row(rows, "claude", window)
        if row is None:
            failures.append(f"quota claude: no {window} row: {rows!r}")
            continue
        if row.get("used_percent") != used:
            failures.append(f"quota claude: {window} reads "
                            f"{row.get('used_percent')!r} used rather than "
                            f"{used!r}")
        resets = row.get("resets_at")
        if not isinstance(resets, (int, float)) \
                or abs(resets - CLAUDE_RESETS[window]) > 0.001:
            failures.append(f"quota claude: {window} resets at {resets!r} "
                            f"rather than {CLAUDE_RESETS[window]!r}")
    asked = dict(env.quota_provider.headers())
    if asked.get("/oauth/usage") != f"Bearer {CLAUDE_TOKEN}":
        failures.append(f"quota claude: Anthropic was asked with "
                        f"{asked.get('/oauth/usage')!r}")
    betas = dict(env.quota_provider.beta_headers())
    if betas.get("/oauth/usage") != "oauth-2025-04-20":
        failures.append(f"quota claude: the beta header reads "
                        f"{betas.get('/oauth/usage')!r}")
    for path in ("/limit", "/remains"):
        if betas.get(path):
            failures.append(f"quota claude: the beta header reached {path}: "
                            f"{betas.get(path)!r}")
    failures.extend(token_leaks(env, out, err, posted, rows))
    return failures


def test_report_quota_claude_no_login(env: Env) -> list[str]:
    """A host with no claude login posts nothing about the plan.

    The token is never refreshed and the file is never written: a
    missing file, a broken one, a file with no token and an expired one
    all say the same thing, which is nothing. So does a file the run
    cannot read, and one it cannot parse.
    """
    failures = []
    path = env.tmp / "claude.credentials.json"
    for name, body in (("no file", None),
                       ("a file that is not JSON", "{not json"),
                       ("no token", json.dumps({"claudeAiOauth": {}})),
                       ("no expiry", json.dumps(
                           {"claudeAiOauth": {"accessToken": CLAUDE_TOKEN}})),
                       ("an expiry that is a string", json.dumps(
                           {"claudeAiOauth": {"accessToken": CLAUDE_TOKEN,
                                              "expiresAt": "soon"}})),
                       ("an expiry that is a bool", json.dumps(
                           {"claudeAiOauth": {"accessToken": CLAUDE_TOKEN,
                                              "expiresAt": True}})),
                       ("an expired token", json.dumps(
                           {"claudeAiOauth": {"accessToken": CLAUDE_TOKEN,
                                              "expiresAt": 1_000_000_000_000}})),
                       ("a file of brackets", "[" * 100000)):
        if body is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(body)
        before = (path.read_bytes() if path.is_file() else None,
                  path.stat().st_mtime_ns if path.is_file() else None)
        claude_settings(env, credentials=path)
        env.token = TOKENS["reporter"]
        env.write_config(env.cfg)
        env.quota_expire()
        rows, out, err, code, posted = claude_report(env)
        if code != 0:
            failures.append(f"quota claude login ({name}): the report failed "
                            f"with {code}: {err.strip()!r}")
        if rows:
            failures.append(f"quota claude login ({name}): the keeper holds "
                            f"{rows!r}")
        if posted:
            failures.append(f"quota claude login ({name}): something was "
                            f"posted: {posted!r}")
        if out.strip() or err.strip():
            failures.append(f"quota claude login ({name}): the run said "
                            f"{out!r} {err!r}")
        if env.quota_provider.headers():
            failures.append(f"quota claude login ({name}): the provider was "
                            "asked without a login")
        after = (path.read_bytes() if path.is_file() else None,
                 path.stat().st_mtime_ns if path.is_file() else None)
        if before != after:
            failures.append(f"quota claude login ({name}): the credentials "
                            "file was changed by the run")
        failures.extend(token_leaks(env, out, err, posted, rows))

    # A file the run cannot read is a login it cannot read.
    locked = env.tmp / "locked"
    locked.mkdir()
    secret = locked / "credentials.json"
    secret.write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": CLAUDE_TOKEN,
                           "expiresAt": time.time() * 1000.0 + 3600_000.0}}))
    locked.chmod(0o000)
    try:
        claude_settings(env, credentials=secret)
        env.token = TOKENS["reporter"]
        env.write_config(env.cfg)
        env.quota_expire()
        rows, out, err, code, posted = claude_report(env)
        if code != 0:
            failures.append(f"quota claude login (a file that cannot be "
                            f"read): the report failed with {code}: "
                            f"{err.strip()!r}")
        if rows or posted:
            failures.append("quota claude login (a file that cannot be "
                            f"read): something was posted: {rows!r}")
        if out.strip() or err.strip():
            failures.append("quota claude login (a file that cannot be "
                            f"read): the run said {out!r} {err!r}")
    finally:
        locked.chmod(0o700)
    return failures


def test_report_quota_claude_shape(env: Env) -> list[str]:
    """The windows Claude names, and the ones it names badly.

    A window the plan has not started gives no row, and a window it
    carries badly is a bad answer: a bar at zero would tell a waiting
    lane the plan was spent. A window beside a bad one keeps its own
    row, and the bad one costs the pool an error row.
    """
    failures = []
    good = CLAUDE_SHAPE["seven_day"]
    for name, shape, window, used, resets, error in (
            ("a window that is null",
             {"five_hour": None, "seven_day": good}, "week", 24.0, "any",
             False),
            ("both windows null",
             {"five_hour": None, "seven_day": None}, None, None, None,
             False),
            ("a percent that is a string",
             {"five_hour": {"utilization": "most",
                            "resets_at": good["resets_at"]}}, None, None,
             None, False),
            ("a percent below zero",
             {"five_hour": {"utilization": -1.0,
                            "resets_at": good["resets_at"]}}, None, None,
             None, False),
            ("a percent that is a bool",
             {"five_hour": {"utilization": True,
                            "resets_at": good["resets_at"]}}, None, None,
             None, False),
            ("a percent past the cap",
             {"five_hour": {"utilization": 100.4,
                            "resets_at": good["resets_at"]}}, "5h", 100.0,
             "any", False),
            ("a window with no reset time",
             {"five_hour": {"utilization": 0.0, "resets_at": None}}, "5h",
             0.0, None, False),
            ("a reset time that is not one",
             {"five_hour": {"utilization": 11.0, "resets_at": "soon"}}, None,
             None, None, False),
            ("a reset time with no offset",
             {"five_hour": {"utilization": 11.0,
                            "resets_at": "2026-12-07T09:20:00"}}, None, None,
             None, False),
            ("a reset time before 1970",
             {"five_hour": {"utilization": 11.0,
                            "resets_at": "1969-01-01T00:00:00+00:00"}}, None,
             None, None, False),
            ("a reset time past the keeper's bound",
             {"five_hour": {"utilization": 11.0,
                            "resets_at": "2101-01-01T00:00:00+00:00"}}, None,
             None, None, False),
            ("a bad window beside a good one",
             {"five_hour": {"utilization": "most",
                            "resets_at": good["resets_at"]},
              "seven_day": good}, "week", 24.0, "any", True)):
        claude_settings(env)
        env.quota_provider.answer("/oauth/usage", shape)
        env.token = TOKENS["reporter"]
        env.write_config(env.cfg)
        env.quota_expire()
        rows, _out, err, code, _posted = claude_report(env)
        if code != 0:
            failures.append(f"quota claude shape ({name}): the report failed: "
                            f"{err.strip()!r}")
            continue
        row = error_row(rows, "claude")
        if window is None:
            if not row or row.get("error") != "bad_response":
                failures.append(f"quota claude shape ({name}): claude reads "
                                f"{row!r} rather than a row naming a bad "
                                "response")
            for gone in ("5h", "week"):
                if quota_row(rows, "claude", gone):
                    failures.append(f"quota claude shape ({name}): claude "
                                    f"still has a {gone} number from an "
                                    f"answer that had none: {rows!r}")
            continue
        if error:
            if not row or row.get("error") != "bad_response":
                failures.append(f"quota claude shape ({name}): claude reads "
                                f"{row!r} rather than a row naming a bad "
                                "response")
        elif row:
            failures.append(f"quota claude shape ({name}): claude reads "
                            f"{row!r} rather than a window")
        got = quota_row(rows, "claude", window)
        if got is None or got.get("used_percent") != used:
            failures.append(f"quota claude shape ({name}): the {window} row "
                            f"reads {got!r}")
            continue
        if resets == "any":
            continue
        at = got.get("resets_at")
        if resets is None:
            if at is not None:
                failures.append(f"quota claude shape ({name}): the {window} "
                                f"row names a reset time: {got!r}")
        elif not isinstance(at, (int, float)) or abs(at - resets) > 0.001:
            failures.append(f"quota claude shape ({name}): the {window} row "
                            f"resets at {at!r} rather than {resets!r}")
    return failures


def test_report_quota_claude_http(env: Env) -> list[str]:
    """A revoked token is an error row, and names its status.

    The status is all of what the answer is kept for: the body may name
    the account the token buys, so it goes no further than the socket it
    arrived on.
    """
    failures = []
    claude_settings(env)
    env.quota_provider.answer("/oauth/usage",
                              {"detail": "invalid bearer token"}, status=401)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    rows, out, err, code, posted = claude_report(env)
    if code != 0:
        return [f"quota claude http: the report failed: {err.strip()!r}"]
    row = error_row(rows, "claude")
    if not row or row.get("error") != "http_401":
        failures.append(f"quota claude http: claude reads {row!r} rather "
                        "than a row naming status 401")
    if "invalid bearer token" in err or "invalid bearer token" in str(rows):
        failures.append("quota claude http: the answer's body was kept")
    failures.extend(token_leaks(env, out, err, posted, rows))
    return failures


def test_report_quota_named(env: Env) -> list[str]:
    """A run that names its quotas posts only those.

    The coordinator host holds the claude login and not the other hosts'
    plan keys, so the run there posts the plan it can read and asks for
    nothing else. It runs where no lane's pane is, so it reads no lane
    either.
    """
    failures = []
    quota_settings(env, {
        "glm": ("zai", key_file(env, "zai", "ZAI_PLAN_API_KEY", ZAI_KEY),
                "ZAI_PLAN_API_KEY"),
        "minimax": ("minimax",
                    key_file(env, "minimax", "MINIMAX_API_KEY", MINIMAX_KEY),
                    "MINIMAX_API_KEY"),
    })
    cfg = env.cfg
    cfg["quotas"]["claude"] = {"provider": "claude",
                                "credentials_file":
                                    str(claude_credentials(env))}
    env.write_config(cfg)
    env.quota_provider.answer("/oauth/usage", CLAUDE_SHAPE)
    env.quota_provider.answer("/limit", ZAI_SHAPE)
    env.quota_provider.answer("/remains", MINIMAX_SHAPE)
    if env.spawn(5).returncode != 0:
        return ["quota named: the spawn failed"]
    env.set_pane("tooling-5", HERMES_IDLE)
    env.token = TOKENS["reporter"]
    env.write_config(env.cfg)
    panes = len(env.log("tmux.log"))
    rows, out, err, code, posted = claude_report(env, "--quota", "claude")
    if code != 0:
        return [f"quota named: the report failed: {err.strip()!r}"]
    if len(rows) != 2:
        failures.append(f"quota named: the keeper holds {rows!r} rather than "
                        "claude's two windows")
    for window in ("5h", "week"):
        if quota_row(rows, "claude", window) is None:
            failures.append(f"quota named: no {window} row for claude")
    for pool in ("glm", "minimax"):
        if quota_row(rows, pool, "5h") is not None:
            failures.append(f"quota named: a row for {pool} was posted")
    asked = dict(env.quota_provider.headers())
    for path in ("/limit", "/remains"):
        if path in asked:
            failures.append(f"quota named: {path} was asked: {asked!r}")
    if len(env.log("tmux.log")) != panes:
        failures.append("quota named: the run read a pane")
    live = keeper_now(env)
    if live and live[0].get("state") == "idle":
        failures.append("quota named: the run reported the lane")
    failures.extend(token_leaks(env, out, err, posted, rows))
    return failures


def test_report_quota_unknown_name(env: Env) -> list[str]:
    """A name no quota answers is a usage refusal.

    The run names the quota it cannot find and stops there.
    """
    failures = []
    claude_settings(env)
    result = env.run("report", "--quota", "no-such-quota",
                     extra=env.quota_env())
    if result.returncode != 2:
        failures.append(f"quota unknown: the run answered "
                        f"{result.returncode}, not 2")
    if "usage" not in result.stderr:
        failures.append(f"quota unknown: the refusal did not name the "
                        f"setting: {result.stderr.strip()!r}")
    if env.quota_provider.headers():
        failures.append("quota unknown: a provider was asked")
    return failures


def test_config_quota_claude(env: Env) -> list[str]:
    """The claude quota takes a credentials file, and nothing else.

    The token is read from the file Claude Code keeps, so a table that
    also names a key says where the key is twice, and the file is the
    one that counts.
    """
    failures = []
    cfg = env.default_config()
    cfg["quotas"] = {"claude": {
        "provider": "claude",
        "credentials_file": str(claude_credentials(env)),
        "env_file": str(key_file(env, "zai", "ZAI_PLAN_API_KEY", ZAI_KEY)),
        "key_var": "ZAI_PLAN_API_KEY"}}
    env.write_config(cfg)
    listing = env.run("list")
    if listing.returncode == 0:
        failures.append("quota claude config: a claude quota naming an "
                        "env_file was accepted")
    elif "quota" not in listing.stderr:
        failures.append(f"quota claude config: the refusal did not name the "
                        f"setting: {listing.stderr.strip()!r}")

    # A quota that names no pool is refused: only claude's may.
    other = env.default_config()
    other["quotas"] = {"glm": {
        "provider": "zai",
        "env_file": str(key_file(env, "zai", "ZAI_PLAN_API_KEY", ZAI_KEY)),
        "key_var": "ZAI_PLAN_API_KEY"}}
    env.write_config(other)
    listed = env.run("list")
    if listed.returncode == 0:
        failures.append("quota claude config: a quota naming no pool was "
                        "accepted")
    elif "quota" not in listed.stderr:
        failures.append(f"quota claude config: the refusal did not name the "
                        f"setting: {listed.stderr.strip()!r}")

    # A claude quota with no credentials file is refused too.
    bare = env.default_config()
    bare["quotas"] = {"claude": {"provider": "claude"}}
    env.write_config(bare)
    nameless = env.run("list")
    if nameless.returncode == 0:
        failures.append("quota claude config: a claude quota naming no "
                        "credentials_file was accepted")
    elif "quota" not in nameless.stderr:
        failures.append(f"quota claude config: the refusal did not name the "
                        f"setting: {nameless.stderr.strip()!r}")
    return failures


def test_config_quota_pool_name(env: Env) -> list[str]:
    """A pool name past the keeper's bound is refused at load.

    The keeper refuses a post naming it, and a refused post costs every
    other pool the numbers it came with, so the bound is checked where
    the operator wrote it.
    """
    failures = []
    long_name = "p" * 65
    cfg = env.default_config()
    cfg["pools"][long_name] = 2
    cfg["quotas"] = {long_name: {
        "provider": "zai",
        "env_file": str(key_file(env, "long", "ZAI_PLAN_API_KEY", ZAI_KEY)),
        "key_var": "ZAI_PLAN_API_KEY"}}
    env.write_config(cfg)
    listing = env.run("list")
    if listing.returncode == 0:
        failures.append("quota name: a pool of 65 characters was accepted")
    elif "quota" not in listing.stderr:
        failures.append(f"quota name: the refusal did not name the setting: "
                        f"{listing.stderr.strip()!r}")
    elif "64" not in listing.stderr:
        failures.append(f"quota name: the refusal did not name the bound: "
                        f"{listing.stderr.strip()!r}")
    blank = env.default_config()
    blank["pools"][""] = 2
    blank["quotas"] = {"": {
        "provider": "zai",
        "env_file": str(key_file(env, "blank", "ZAI_PLAN_API_KEY", ZAI_KEY)),
        "key_var": "ZAI_PLAN_API_KEY"}}
    env.write_config(blank)
    empty = env.run("list")
    if empty.returncode == 0:
        failures.append("quota name: a `[quota.\"\"]` table was accepted")
    elif "quota" not in empty.stderr or "0 characters" not in empty.stderr:
        failures.append(f"quota name: the empty name was refused without "
                        f"naming it: {empty.stderr.strip()!r}")

    short = env.default_config()
    short["pools"]["p" * 64] = 2
    short["quotas"] = {"p" * 64: {
        "provider": "zai",
        "env_file": str(key_file(env, "short", "ZAI_PLAN_API_KEY", ZAI_KEY)),
        "key_var": "ZAI_PLAN_API_KEY"}}
    env.write_config(short)
    exact = env.run("list")
    if exact.returncode != 0:
        failures.append(f"quota name: a pool of 64 characters was refused: "
                        f"{exact.stderr.strip()!r}")
    return failures


def test_ssh_argv(env: Env) -> list[str]:
    """A path with a space reaches the agent host as one argument.

    The command is joined into one string, so the path is quoted. An
    unquoted path arrives as two arguments.
    """
    failures = []
    worktree = env.worktree_root / "a work tree"
    spawn = env.spawn(5, extra=("--worktree", str(worktree)))
    if spawn.returncode != 0:
        return [f"ssh argv: the spawn failed: {spawn.stderr.strip()!r}"]
    head = git_out(worktree, "rev-parse", "HEAD")
    set_pr(env, lease_branch(5, 1), 12, "MERGED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    finished = env.run("finish", "1")
    if finished.returncode != 0:
        failures.append(f"ssh argv: the finish failed: "
                        f"{finished.stderr.strip()!r}")
    log = env.log("ssh.log").splitlines()
    if not any(line == f"ssh-split {worktree}" for line in log):
        failures.append("ssh argv: the path with a space did not reach the "
                        f"command whole: {log!r}")
    if any(line.endswith(" a work") for line in log):
        failures.append("ssh argv: the path with a space was split in two")
    if not any(f"'{worktree}'" in line for line in log):
        failures.append("ssh argv: the path with a space was not quoted")
    return failures


def test_local_agent(env: Env) -> list[str]:
    """With `[agent] ssh` unset, the spawn and the finish run here."""
    failures = []
    cfg = env.default_config()
    cfg["agent_ssh"] = None
    env.write_config(cfg)
    spawn = env.spawn(5)
    if spawn.returncode != 0:
        return [f"local agent: the spawn failed: {spawn.stderr.strip()!r}"]
    worktree = env.worktree_root / "tooling-5"
    if not (worktree / ".git").exists():
        failures.append(f"local agent: no worktree at {worktree}")
    if "new-window" not in env.log("tmux.log"):
        failures.append("local agent: no window was opened: "
                        f"{env.log('tmux.log')!r}")
    head = git_out(worktree, "rev-parse", "HEAD")
    set_pr(env, lease_branch(5, 1), 12, "MERGED", head)
    env.set_pane("tooling-5", HERMES_IDLE)
    finished = env.run("finish", "1")
    if finished.returncode != 0:
        failures.append(f"local agent: the finish failed: "
                        f"{finished.stderr.strip()!r}")
    if worktree.exists():
        failures.append("local agent: the finish left the worktree")
    if env.log("ssh.log"):
        failures.append(f"local agent: ssh was asked: {env.log('ssh.log')!r}")
    return failures


def test_unreachable_agent(env: Env) -> list[str]:
    """A named agent host that cannot be reached is refused, not run here.

    Running locally is for settings that name no host; one that names a
    host and cannot reach it must not fall back to this one.
    """
    failures = []
    cfg = env.default_config()
    cfg["agent_ssh"] = "unreachable.invalid"
    env.write_config(cfg)
    spawn = env.spawn(5)
    if spawn.returncode == 0:
        failures.append("unreachable agent: the spawn reported success")
    if "unreachable.invalid" not in env.log("ssh.log"):
        failures.append("unreachable agent: ssh was never asked")
    if env.log("tmux.log"):
        failures.append("unreachable agent: tmux ran here: "
                        f"{env.log('tmux.log')!r}")
    if (env.worktree_root / "tooling-5").exists():
        failures.append("unreachable agent: a worktree was cut here")
    return failures


def test_remote_command_carries_the_socket_dir(env: Env) -> list[str]:
    """The executor's command names the socket directory, unexpanded.

    The far side expands it, so the dollars stay literal here: the
    directory is the one the far side's own home holds.
    """
    failures = []
    prefix = 'TMUX_TMPDIR="${TMUX_TMPDIR:-$HOME/.tmux-sockets}"'
    for argv in (["lane-agent", "tmux", "list-windows"],
                 ["git", "-C", "/tmp/a work tree", "status"]):
        command = lane.Agent("agent-host")._command(argv)
        if prefix not in command:
            failures.append(f"remote command: the command does not carry "
                            f"the socket directory: {command!r}")
        if str(env.home) in command:
            failures.append("remote command: the socket directory was "
                            "expanded on this side")
    return failures


def test_remote_tmux_finds_the_server(env: Env) -> list[str]:
    """A remote command finds the tmux server on the agent host.

    The server keeps its sockets under the home the far side has, and
    the executor carries the directory to it: a tmux that finds no
    socket starts a second server, and a second server sees no windows,
    so every lane would read as stopped.
    """
    failures = []
    # The lease, claimed through the keeper: the record's own service.
    answer = keeper_call(env, "/api/claim", claim_body(env))
    lease_id = int(answer["lease"])
    keeper_call(env, f"/api/lease/{lease_id}/opened", {})
    # The server on the agent host, with the lane's window in it.
    env.open_window("tooling-5", HERMES_IDLE)
    listing = env.run("list")
    if listing.returncode != 0:
        failures.append(f"remote tmux: the list failed: "
                        f"{listing.stderr.strip()!r}")
    state = lease_row(env, lease_id).get("state")
    if state == "stopped":
        failures.append("remote tmux: the lease reads stopped: the far side "
                        "found no tmux server")
    elif state != "idle":
        failures.append(f"remote tmux: the lease reads {state!r}, not 'idle'")
    return failures


def test_report_install(env: Env) -> list[str]:
    """The reporter ships with a timer, and the timer runs every minute.

    The record is read when somebody looks at it otherwise, and a
    dashboard that shows a lane as it was an hour ago is a dashboard
    nobody trusts.
    """
    failures = []
    service = REPO_ROOT / "install" / "lane-report" / "lane-report.service"
    timer = REPO_ROOT / "install" / "lane-report" / "lane-report.timer"
    for path in (service, timer):
        if not path.is_file():
            failures.append(f"report install: {path} is not there")
            return failures
    unit = service.read_text()
    if "lane report" not in unit:
        failures.append("report install: the service does not run the "
                        f"reporter: {unit!r}")
    if "Type=oneshot" not in unit:
        failures.append("report install: the service is not a one-shot")
    ticks = timer.read_text()
    if "OnUnitActiveSec=60s" not in ticks:
        failures.append("report install: the timer does not run every "
                        f"minute: {ticks!r}")
    if "WantedBy=timers.target" not in ticks:
        failures.append("report install: the timer is not installed for "
                        "the timers target")
    return failures


def test_quota_install(env: Env) -> list[str]:
    """The claude quota ships with a unit of its own.

    The unit names its quota: the whole report posts every quota the
    settings hold, and the settings on that host hold the other hosts'
    plans. The timer ticks every minute and the fetch's own throttle
    spaces the fetches.
    """
    failures = []
    service = (REPO_ROOT / "install" / "lane-report" /
               "lane-quota-claude.service")
    timer = (REPO_ROOT / "install" / "lane-report" /
             "lane-quota-claude.timer")
    for path in (service, timer):
        if not path.is_file():
            failures.append(f"quota install: {path} is not there")
            return failures
    unit = service.read_text()
    if "lane report --quota claude" not in unit:
        failures.append("quota install: the service does not run the named "
                        f"quota: {unit!r}")
    if "Type=oneshot" not in unit:
        failures.append("quota install: the service is not a one-shot")
    ticks = timer.read_text()
    if "OnUnitActiveSec=60s" not in ticks:
        failures.append("quota install: the timer does not run every "
                        f"minute: {ticks!r}")
    if "WantedBy=timers.target" not in ticks:
        failures.append("quota install: the timer is not installed for the "
                        "timers target")
    return failures


def test_quota_docs(env: Env) -> list[str]:
    """The example and the usage text name the claude quota.

    A setting the example skips is a setting nobody writes, and an option
    the usage text skips is an option nobody finds.
    """
    failures = []
    example = (REPO_ROOT / "lanes.toml.example").read_text()
    try:
        raw = tomllib.loads(example)
    except tomllib.TOMLDecodeError as exc:
        return [f"quota docs: the example does not parse: {exc}"]
    claude = raw.get("quota", {}).get("claude", {})
    if claude.get("provider") != "claude":
        failures.append(f"quota docs: the example names no claude quota: "
                        f"{claude!r}")
    if "credentials_file" not in claude:
        failures.append(f"quota docs: the example's claude quota names no "
                        f"credentials_file: {claude!r}")
    usage = (REPO_ROOT / "bin" / "lane").read_text()
    if "lane report --quota NAME" not in usage:
        failures.append("quota docs: the usage text does not name "
                        "'lane report --quota NAME'")
    return failures


def test_dispatch_install(env: Env) -> list[str]:
    """The dispatcher ships with a timer, and the timer runs every minute.

    A release made by another caller, and a dispatch that failed
    partway, are both picked up by the next tick.
    """
    failures = []
    service = (REPO_ROOT / "install" / "lane-dispatch" /
               "lane-dispatch.service")
    timer = (REPO_ROOT / "install" / "lane-dispatch" /
             "lane-dispatch.timer")
    for path in (service, timer):
        if not path.is_file():
            failures.append(f"dispatch install: {path} is not there")
            return failures
    unit = service.read_text()
    if "lane dispatch" not in unit:
        failures.append(f"dispatch install: the service does not run the "
                        f"dispatcher: {unit!r}")
    if "Type=oneshot" not in unit:
        failures.append("dispatch install: the service is not a one-shot")
    ticks = timer.read_text()
    if "OnUnitActiveSec=60s" not in ticks:
        failures.append(f"dispatch install: the timer does not run every "
                        f"minute: {ticks!r}")
    if "WantedBy=timers.target" not in ticks:
        failures.append("dispatch install: the timer is not installed for "
                        "the timers target")
    return failures


def test_sweep_install(env: Env) -> list[str]:
    """The database sweep ships with a timer, and the timer runs every half
    hour.

    A test run that keeps its database fills the container's shared
    memory, and only a restart frees it.
    """
    failures = []
    service = REPO_ROOT / "install" / "db-sweep" / "db-sweep.service"
    timer = REPO_ROOT / "install" / "db-sweep" / "db-sweep.timer"
    for path in (service, timer):
        if not path.is_file():
            failures.append(f"sweep install: {path} is not there")
            return failures
    unit = service.read_text()
    # The ExecStart line itself, not a substring: a commented-out line
    # carries the same words and starts nothing.
    starts = [line for line in unit.splitlines()
              if line.startswith("ExecStart=")]
    want = "ExecStart=%h/bin/remote-prune --prune --all-lanes --databases"
    if starts != [want]:
        failures.append(f"sweep install: the service does not run the "
                        f"database sweep: {starts!r}")
    if "Type=oneshot" not in unit:
        failures.append("sweep install: the service is not a one-shot")
    ticks = timer.read_text()
    if "OnUnitActiveSec=30min" not in ticks:
        failures.append("sweep install: the timer does not run every half "
                        f"hour: {ticks!r}")
    if "WantedBy=timers.target" not in ticks:
        failures.append("sweep install: the timer is not installed for "
                        "the timers target")
    return failures


def brief_file(env: Env) -> Path:
    """A brief on the agent host, for the lane to read."""
    path = env.tmp / "brief.md"
    path.write_text("carry it out\n")
    return path


def age_lease(env: Env, lease_id: int, seconds: float = 3600.0) -> None:
    """Make a lease's state older, the way an interrupted start looks."""
    conn = sqlite3.connect(env.db, isolation_level=None, timeout=30)
    conn.execute("UPDATE leases SET state_since = ? WHERE id = ?",
                 (time.time() - seconds, lease_id))
    conn.close()


def test_taken_worktree_survives(env: Env) -> list[str]:
    """A start whose worktree is taken fails the request, and the tree
    somebody else made survives."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["taken worktree: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"taken worktree: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    # a tree somebody else made, at the path the request names
    worktree = lane_worktree(env, 6)
    made = subprocess.run(["git", "-C", str(env.clone), "worktree", "add",
                           "-q", "-b", "somebody-else", str(worktree),
                           "origin/main"], capture_output=True, text=True)
    if made.returncode != 0:
        return [f"taken worktree: the tree was not made: {made.stderr!r}"]
    (worktree / "uncommitted.txt").write_text("work\n")
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"taken worktree: the release failed: "
                        f"{released.stderr.strip()!r}")
    rows = env.requests()
    failed = [row for row in rows if row["state"] == "failed"]
    if len(failed) != 1:
        failures.append(f"taken worktree: the request was not marked "
                        f"failed: {rows!r}")
    elif failed[0]["issue"] != 6:
        failures.append(f"taken worktree: another request was marked failed: "
                        f"{failed!r}")
    if not (worktree / "uncommitted.txt").exists():
        failures.append("taken worktree: the tree somebody else made was "
                        "removed")
    plain = env.spawn(7, session="coord-c")
    if plain.returncode != 0:
        failures.append(f"taken worktree: the unit was not freed: "
                        f"{plain.stderr.strip()!r}")
    return failures


def test_interrupted_start_with_a_window(env: Env) -> list[str]:
    """An interrupted start whose window is there is left alone, and it is
    reported.

    A window found by session and name may not be the lease's: one with
    that name could have been opened after the take.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["interrupted start: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"interrupted start: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"interrupted start: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"interrupted start: the take failed: {answer!r}"]
    # a window with that name, opened after the take
    env.open_window("tooling-6")
    age_lease(env, lease)
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"interrupted start: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    if "kill-window" in env.log("tmux.log"):
        failures.append(f"interrupted start: a window was killed: "
                        f"{env.log('tmux.log')!r}")
    if "tooling-6" not in (env.sockets / "windows").read_text():
        failures.append("interrupted start: the window was closed")
    row = lease_row(env, lease)
    if row.get("state") != "busy":
        failures.append(f"interrupted start: the lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    listing = env.run("list", "--json")
    shown = [json.loads(line) for line in listing.stdout.splitlines()
             if line.strip() and json.loads(line).get("id") == lease]
    if not shown or shown[0].get("state") != "incomplete":
        failures.append(f"interrupted start: the list does not show the "
                        f"lease as incomplete: {shown!r}")
    if "ERR incomplete" not in dispatched.stderr:
        failures.append(f"interrupted start: the dispatch reported nothing: "
                        f"{dispatched.stderr.strip()!r}")
    for expected in (str(lease), "tooling-6", "lane release", "rename-window"):
        if expected not in dispatched.stderr:
            failures.append(f"interrupted start: the report names no "
                            f"{expected!r}: {dispatched.stderr.strip()!r}")
    rows = env.requests()
    if [row for row in rows if row["state"] == "failed"]:
        failures.append(f"interrupted start: the request was marked failed: "
                        f"{rows!r}")
    return failures


def test_interrupted_start_unknown_window(env: Env) -> list[str]:
    """An interrupted start whose window cannot be read is left alone, so
    the next dispatch tries again."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["interrupted start: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"interrupted start: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"interrupted start: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"interrupted start: the take failed: {answer!r}"]
    age_lease(env, lease)
    # the tmux that would answer fails for a reason of its own
    (env.data / "fail_list_windows").write_text("")
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"interrupted start: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, lease)
    if row.get("state") != "busy":
        failures.append(f"interrupted start: the lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    rows = env.requests()
    if [row for row in rows if row["state"] == "failed"]:
        failures.append(f"interrupted start: the request was marked failed: "
                        f"{rows!r}")
    if "ERR incomplete" not in dispatched.stderr:
        failures.append(f"interrupted start: the dispatch reported nothing: "
                        f"{dispatched.stderr.strip()!r}")
    return failures


def test_interrupted_start_without_a_session(env: Env) -> list[str]:
    """A tmux with no such session says the window is gone, so the lease
    stops."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["interrupted start: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"interrupted start: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"interrupted start: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"interrupted start: the take failed: {answer!r}"]
    age_lease(env, lease)
    (env.data / "no_session").write_text("")
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"interrupted start: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, lease)
    if row.get("state") != "stopped":
        failures.append(f"interrupted start: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    rows = env.requests()
    failed = [row for row in rows if row["state"] == "failed"]
    if len(failed) != 1 or failed[0]["issue"] != 6:
        failures.append(f"interrupted start: the request was not marked "
                        f"failed: {rows!r}")
    return failures


def test_completed_start_is_left_alone(env: Env) -> list[str]:
    """A start that delivered its brief is recorded opened, and the
    recovery leaves it alone."""
    failures = []
    brief = brief_file(env)
    if env.spawn(5, extra=("--brief", str(brief))).returncode != 0:
        return ["completed start: the spawn failed"]
    age_lease(env, 1)
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"completed start: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, 1)
    if not row.get("window_opened_at"):
        failures.append("completed start: the start was not recorded as open")
    if row.get("state") == "stopped":
        failures.append("completed start: the recovery stopped a lane that "
                        "runs")
    if "tooling-5" not in (env.sockets / "windows").read_text():
        failures.append("completed start: the window was closed")
    return failures


def test_state_read_leaves_an_unfinished_start_alone(env: Env) -> list[str]:
    """A state read leaves a lease whose window was never recorded alone.

    Its pane says nothing yet, and a state read there would move its
    state and hide the start from the recovery.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["state read: the spawn failed"]
    conn = sqlite3.connect(env.db, isolation_level=None, timeout=30)
    conn.execute("UPDATE leases SET window_opened_at = 0, state = 'idle' "
                 "WHERE id = 1")
    conn.close()
    before = lease_row(env, 1)
    env.leases()
    after = lease_row(env, 1)
    if after.get("state") != before.get("state"):
        failures.append(f"state read: the state changed: "
                        f"{before.get('state')!r} -> {after.get('state')!r}")
    if after.get("state_since") != before.get("state_since"):
        failures.append("state read: the state time moved")
    return failures


def test_brief_must_be_absolute(env: Env) -> list[str]:
    """A brief whose path is relative is refused before anything is
    claimed.

    The lane reads the brief where it runs, and the ssh command and the
    harness read it in different directories.
    """
    failures = []
    for extra in ((), ("--queue",)):
        result = env.spawn(5, extra=(*extra, "--brief", "brief.md"))
        if result.returncode == 0:
            failures.append(f"brief absolute: a relative brief was accepted: "
                            f"{extra!r}")
        elif "absolute" not in result.stderr:
            failures.append(f"brief absolute: the refusal does not say the "
                            f"path must be absolute: {result.stderr.strip()!r}")
    if env.leases():
        failures.append(f"brief absolute: a lease was claimed: {env.leases()!r}")
    if env.waiting():
        failures.append(f"brief absolute: a request was recorded: "
                        f"{env.waiting()!r}")
    return failures


def test_brief_must_be_a_file(env: Env) -> list[str]:
    """A brief that is a directory is refused before anything is claimed."""
    failures = []
    directory = env.tmp / "brief-dir"
    directory.mkdir()
    for extra in ((), ("--queue",)):
        result = env.spawn(5, extra=(*extra, "--brief", str(directory)))
        if result.returncode == 0:
            failures.append(f"brief file: a directory was accepted: {extra!r}")
        elif "brief" not in result.stderr:
            failures.append(f"brief file: the refusal does not name the "
                            f"brief: {result.stderr.strip()!r}")
    if env.leases():
        failures.append(f"brief file: a lease was claimed: {env.leases()!r}")
    return failures


def test_brief_replaced_by_a_directory(env: Env) -> list[str]:
    """A brief that is a directory when the lane starts fails the start,
    and the unit goes to the next request."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["brief replaced: the spawn failed"]
    brief = brief_file(env)
    queued = env.spawn(6, session="coord-b",
                       extra=("--queue", "--brief", str(brief)))
    if queued.returncode != 0:
        return [f"brief replaced: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    brief.unlink()
    brief.mkdir()
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"brief replaced: the release failed: "
                        f"{released.stderr.strip()!r}")
    rows = env.requests()
    failed = [row for row in rows if row["state"] == "failed"]
    if len(failed) != 1:
        failures.append(f"brief replaced: the request was not marked "
                        f"failed: {rows!r}")
    elif "brief" not in failed[0]["detail"]:
        failures.append(f"brief replaced: the failure names no brief: "
                        f"{failed!r}")
    plain = env.spawn(7, session="coord-c")
    if plain.returncode != 0:
        failures.append(f"brief replaced: the unit was not freed: "
                        f"{plain.stderr.strip()!r}")
    return failures


def test_interrupted_start_without_a_window(env: Env) -> list[str]:
    """A start that was cut short, with no window, ends stopped, and what
    the start cut is still there."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["interrupted start: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"interrupted start: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"interrupted start: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"interrupted start: the take failed: {answer!r}"]
    # the start cut a worktree, and the file in it is the lane's work
    worktree = lane_worktree(env, 6)
    made = subprocess.run(["git", "-C", str(env.clone), "worktree", "add",
                           "-q", "-b", f"lane/6-{lease}", str(worktree),
                           "origin/main"], capture_output=True, text=True)
    if made.returncode != 0:
        return [f"interrupted start: the tree was not made: {made.stderr!r}"]
    (worktree / "uncommitted.txt").write_text("work\n")
    age_lease(env, lease)
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"interrupted start: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, lease)
    if row.get("state") != "stopped":
        failures.append(f"interrupted start: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    rows = env.requests()
    failed = [row for row in rows if row["state"] == "failed"]
    if len(failed) != 1 or failed[0]["issue"] != 6:
        failures.append(f"interrupted start: the request was not marked "
                        f"failed: {rows!r}")
    if not (worktree / "uncommitted.txt").exists():
        failures.append("interrupted start: the work was removed")
    return failures


def test_interrupted_resume(env: Env) -> list[str]:
    """A resume that was cut short keeps its worktree and its branch.

    The lease of a resumed lane holds its unit before its window opens,
    so a resume that dies in between is an interrupted start too.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["interrupted resume: the spawn failed"]
    worktree = lane_worktree(env, 5)
    (worktree / "uncommitted.txt").write_text("work\n")
    branch = lease_branch(5, 1)
    stop_lane(env, 5)
    # the resume takes the unit back, and its window never opens
    status, answer = keeper_status(env, "/api/lease/1/resume", {})
    if status != 200:
        return [f"interrupted resume: the resume failed: {answer!r}"]
    age_lease(env, 1)
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"interrupted resume: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"interrupted resume: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    if not (worktree / "uncommitted.txt").exists():
        failures.append("interrupted resume: the worktree was removed")
    if not git_out(env.clone, "rev-parse", "--verify", branch):
        failures.append("interrupted resume: the branch was removed")
    return failures


def test_brief_removed_before_the_start(env: Env) -> list[str]:
    """A brief that is gone when the lane starts fails the start, and the
    unit goes to the next request."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["brief removed: the spawn failed"]
    brief = brief_file(env)
    queued = env.spawn(6, session="coord-b",
                       extra=("--queue", "--brief", str(brief)))
    if queued.returncode != 0:
        return [f"brief removed: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    brief.unlink()
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"brief removed: the release failed: "
                        f"{released.stderr.strip()!r}")
    rows = env.requests()
    failed = [row for row in rows if row["state"] == "failed"]
    if len(failed) != 1:
        failures.append(f"brief removed: the request was not marked failed: "
                        f"{rows!r}")
    elif "brief" not in failed[0]["detail"]:
        failures.append(f"brief removed: the failure names no brief: "
                        f"{failed!r}")
    plain = env.spawn(7, session="coord-c")
    if plain.returncode != 0:
        failures.append(f"brief removed: the unit was not freed: "
                        f"{plain.stderr.strip()!r}")
    return failures


def test_queue_refuses_a_cost_the_pool_cannot_hold(env: Env) -> list[str]:
    """A request that costs more than the pool holds is refused."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    cfg["profiles"]["big"] = {"pool": "minimax", "cost": 2, "model": "Big"}
    env.write_config(cfg)
    failures = []
    result = env.spawn(5, profile="big", extra=("--queue",))
    if result.returncode == 0:
        failures.append("queue cost: a request that can never fit was "
                        "accepted")
    elif "cost" not in result.stderr:
        failures.append(f"queue cost: the refusal does not name the cost: "
                        f"{result.stderr.strip()!r}")
    if env.waiting():
        failures.append(f"queue cost: the request was recorded: "
                        f"{env.waiting()!r}")
    return failures


def test_queue_records(env: Env) -> list[str]:
    """A pool that is full takes the requests up to its depth, and refuses
    the one past it with the holders named."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["queue records: the spawn that fills the pool failed"]
    brief = brief_file(env)
    queued = env.spawn(6, session="coord-b",
                       extra=("--queue", "--brief", str(brief)))
    if queued.returncode != 0:
        failures.append(f"queue records: the queued spawn failed: "
                        f"{queued.stderr.strip()!r}")
    elif "position 1" not in queued.stdout:
        failures.append(f"queue records: the queued spawn printed no "
                        f"position: {queued.stdout!r}")
    rows = env.waiting()
    if len(rows) != 1:
        failures.append(f"queue records: the request was not recorded: {rows!r}")
    elif rows[0]["issue"] != 6 or rows[0]["session"] != "coord-b":
        failures.append(f"queue records: the request holds another issue or "
                        f"session: {rows!r}")
    over = env.spawn(7, session="coord-c",
                     extra=("--queue", "--brief", str(brief)))
    if over.returncode == 0:
        failures.append("queue records: a request past the depth was accepted")
    elif "request 1" not in over.stderr:
        failures.append(f"queue records: the refusal did not name the "
                        f"holder: {over.stderr.strip()!r}")
    if len(env.waiting()) != 1:
        failures.append(f"queue records: the refused request was recorded: "
                        f"{env.waiting()!r}")
    return failures


def test_queue_claims_when_there_is_room(env: Env) -> list[str]:
    """A queued spawn takes a unit when the pool has one, and the lane
    reads the brief."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    brief = brief_file(env)
    result = env.spawn(5, extra=("--queue", "--brief", str(brief)))
    if result.returncode != 0:
        return [f"queue with room: the spawn failed: "
                f"{result.stderr.strip()!r}"]
    if "lease 1" not in result.stdout:
        failures.append(f"queue with room: the spawn reported no lease: "
                        f"{result.stdout!r}")
    if env.waiting():
        failures.append(f"queue with room: the request waited for a unit "
                        f"that was free: {env.waiting()!r}")
    steps = env.steps()
    if not any(step.startswith("launch Read ") and str(brief) in step
               for step in steps):
        failures.append(f"queue with room: the brief was not delivered: {steps}")
    return failures


def test_brief_without_queue(env: Env) -> list[str]:
    """A hand spawn delivers its brief the way a queued one does."""
    failures = []
    brief = brief_file(env)
    result = env.spawn(5, extra=("--brief", str(brief)))
    if result.returncode != 0:
        return [f"brief without queue: the spawn failed: "
                f"{result.stderr.strip()!r}"]
    steps = env.steps()
    if not any(step.startswith("launch Read ") and str(brief) in step
               for step in steps):
        failures.append(f"brief without queue: the brief was not delivered: "
                        f"{steps}")
    return failures


def test_brief_must_exist(env: Env) -> list[str]:
    """A brief that is missing is refused while its author is there."""
    failures = []
    missing = env.tmp / "no-such-brief.md"
    result = env.spawn(5, extra=("--brief", str(missing)))
    if result.returncode == 0:
        failures.append("brief must exist: the spawn reported success")
    elif "brief" not in result.stderr:
        failures.append(f"brief must exist: the refusal did not name the "
                        f"brief: {result.stderr.strip()!r}")
    return failures


def test_release_starts_the_oldest(env: Env) -> list[str]:
    """A release starts the oldest request for the pool, and the lane
    reads its brief."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 2
    env.write_config(cfg)
    failures = []
    for issue in (5, 6):
        if env.spawn(issue).returncode != 0:
            return [f"release starts: the spawn for issue {issue} failed"]
    brief = brief_file(env)
    for issue, session in ((7, "coord-b"), (8, "coord-c")):
        queued = env.spawn(issue, session=session,
                           extra=("--queue", "--brief", str(brief)))
        if queued.returncode != 0:
            failures.append(f"release starts: the enqueue for issue {issue} "
                            f"failed: {queued.stderr.strip()!r}")
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"release starts: the release failed: "
                        f"{released.stderr.strip()!r}")
    steps = env.steps()
    if not any(step.startswith("new-window tooling-7") for step in steps):
        failures.append(f"release starts: the oldest request did not start: "
                        f"{steps}")
    if any(step.startswith("new-window tooling-8") for step in steps):
        failures.append(f"release starts: the second request started too: "
                        f"{steps}")
    if not any(step.startswith("launch Read ") and str(brief) in step
               for step in steps):
        failures.append(f"release starts: the brief was not delivered: {steps}")
    rows = env.waiting()
    if len(rows) != 1 or rows[0]["issue"] != 8:
        failures.append(f"release starts: the queue does not hold the second "
                        f"request: {rows!r}")
    return failures


def test_plain_spawn_refused_with_a_queue(env: Env) -> list[str]:
    """A plain spawn is refused while a pool has requests waiting, and
    takes a unit as it does when the queue is empty."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    plain = env.spawn(5)
    if plain.returncode != 0:
        failures.append(f"plain spawn: the spawn failed: "
                        f"{plain.stderr.strip()!r}")
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        failures.append(f"plain spawn: the enqueue failed: "
                        f"{queued.stderr.strip()!r}")
    refused = env.spawn(7, session="coord-c")
    if refused.returncode == 0:
        failures.append("plain spawn: a plain spawn took the unit a request "
                        "was waiting for")
    elif "--queue" not in refused.stderr:
        failures.append(f"plain spawn: the refusal did not point at --queue: "
                        f"{refused.stderr.strip()!r}")
    elif "1 request" not in refused.stderr:
        failures.append(f"plain spawn: the refusal did not name the queue "
                        f"length: {refused.stderr.strip()!r}")
    return failures


def test_release_races_a_plain_spawn(env: Env) -> list[str]:
    """A release and a plain spawn that race: the request at the head of
    the queue takes the unit every time.

    The two run against one database over two connections, so the
    transaction that frees the unit and the transaction that takes it
    are serialized by the database itself.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    for round_number in range(6):
        held = claim_body(env, issue=100 + round_number)
        held["window"] = f"held-{round_number}"
        held["worktree"] = str(env.worktree_root / f"held-{round_number}")
        status, answer = keeper_status(env, "/api/claim", held)
        if status != 200:
            failures.append(f"race: the claim that fills the pool answered "
                            f"{status}: {answer!r}")
            return failures
        lease = int(answer["lease"])
        wanted = claim_body(env, issue=200 + round_number)
        wanted["window"] = f"wanted-{round_number}"
        wanted["worktree"] = str(env.worktree_root / f"wanted-{round_number}")
        wanted["queue_percent"] = 100
        status, answer = keeper_status(env, "/api/queue", wanted)
        if status != 200:
            failures.append(f"race: the enqueue answered {status}: {answer!r}")
            return failures
        answers: dict = {}
        lock = threading.Lock()

        def release() -> None:
            code, payload = keeper_status(
                env, f"/api/lease/{lease}/release", {})
            with lock:
                answers["release"] = (code, payload)

        def spawn() -> None:
            code, payload = keeper_status(
                env, "/api/claim",
                claim_body(env, issue=300 + round_number))
            with lock:
                answers["claim"] = (code, payload)

        threads = [threading.Thread(target=release),
                   threading.Thread(target=spawn)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        code, payload = answers["claim"]
        if code != 409:
            failures.append(f"race: the plain claim answered {code}, not a "
                            f"refusal: {payload!r}")
        elif payload.get("key") not in ("queue", "pool"):
            failures.append(f"race: the refusal names neither the queue nor "
                            f"the pool: {payload!r}")
        code, payload = answers["release"]
        if code != 200:
            failures.append(f"race: the release answered {code}: {payload!r}")
        rows = [row for row in env.leases()
                if row.get("kind") == "lease" and row["state"] == "starting"]
        if len(rows) != 1 or rows[0]["issue"] != 200 + round_number:
            failures.append(f"race: the request did not take the unit: {rows!r}")
            return failures
        # the next round starts with an empty pool
        keeper_status(env, f"/api/lease/{rows[0]['id']}/release", {})
    return failures


def test_stopped_keeps_its_unit(env: Env) -> list[str]:
    """A lane that stopped keeps its unit while the grace lasts, so the
    queue waits for it."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["stopped keeps its unit: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        failures.append(f"stopped keeps its unit: the enqueue failed: "
                        f"{queued.stderr.strip()!r}")
    stop_lane(env, 5)
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"stopped keeps its unit: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    if not env.waiting():
        failures.append("stopped keeps its unit: the request took the unit "
                        "of a lane that stopped")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"stopped keeps its unit: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    resumed = env.run("resume", "1")
    if resumed.returncode != 0:
        failures.append(f"stopped keeps its unit: the resume failed: "
                        f"{resumed.stderr.strip()!r}")
    env.run("dispatch")
    if not env.waiting():
        failures.append("stopped keeps its unit: the request took the unit "
                        "of a lane that was resumed")
    row = lease_row(env, 1)
    if row.get("state") != "busy":
        failures.append(f"stopped keeps its unit: the resumed lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    return failures


def test_stopped_grace_passes(env: Env) -> list[str]:
    """A lane that stopped long enough ago lets the request take its
    unit."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["stopped grace passes: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        failures.append(f"stopped grace passes: the enqueue failed: "
                        f"{queued.stderr.strip()!r}")
    stop_lane(env, 5)
    # the lane stopped long enough ago that its unit is free again
    conn = sqlite3.connect(env.db, isolation_level=None, timeout=30)
    conn.execute("UPDATE leases SET state_since = ? WHERE id = ?",
                 (time.time() - 3600, 1))
    conn.close()
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"stopped grace passes: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    steps = env.steps()
    if not any(step.startswith("new-window tooling-6") for step in steps):
        failures.append(f"stopped grace passes: the request did not take the "
                        f"unit: {steps}")
    return failures


def test_failed_start(env: Env) -> list[str]:
    """A start that fails marks the request failed, and the next request
    starts."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 2
    env.write_config(cfg)
    failures = []
    for issue in (5, 6):
        if env.spawn(issue).returncode != 0:
            return [f"failed start: the spawn for issue {issue} failed"]
    brief = brief_file(env)
    for issue, session in ((7, "coord-b"), (8, "coord-c")):
        queued = env.spawn(issue, session=session,
                           extra=("--queue", "--brief", str(brief)))
        if queued.returncode != 0:
            failures.append(f"failed start: the enqueue for issue {issue} "
                            f"failed: {queued.stderr.strip()!r}")
    # the first window that opens fails
    (env.data / "fail_new_window_once").write_text("")
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"failed start: the release failed: "
                        f"{released.stderr.strip()!r}")
    rows = env.requests()
    failed = [row for row in rows if row["state"] == "failed"]
    if len(failed) != 1:
        failures.append(f"failed start: the request was not marked failed: "
                        f"{rows!r}")
    elif failed[0]["issue"] != 7:
        failures.append(f"failed start: another request was marked failed: "
                        f"{failed!r}")
    elif "window" not in failed[0]["detail"]:
        failures.append(f"failed start: the failure carries no message: "
                        f"{failed!r}")
    steps = env.steps()
    if not any(step.startswith("new-window tooling-8") for step in steps):
        failures.append(f"failed start: the next request did not start: {steps}")
    if env.waiting():
        failures.append(f"failed start: the next request is still waiting: "
                        f"{env.waiting()!r}")
    return failures


def test_two_dispatchers(env: Env) -> list[str]:
    """Two dispatches against one starting lease: it starts once."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["two dispatchers: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        failures.append(f"two dispatchers: the enqueue failed: "
                        f"{queued.stderr.strip()!r}")
    # the release is made through the keeper, so no dispatcher starts it
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    if status != 200:
        failures.append(f"two dispatchers: the release answered {status}: "
                        f"{answer!r}")
    procs = [subprocess.Popen([str(env.lane), "dispatch"],
                              stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True,
                              env=env.env()) for _ in range(2)]
    for proc in procs:
        proc.communicate()
    steps = env.steps()
    windows = [step for step in steps
               if step.startswith("new-window tooling-6")]
    if len(windows) != 1:
        failures.append(f"two dispatchers: the lane was started "
                        f"{len(windows)} times: {steps}")
    launches = [step for step in steps if step.startswith("launch hermes-stub")]
    if len(launches) != 2:
        failures.append(f"two dispatchers: the harness was started "
                        f"{len(launches)} times: {steps}")
    return failures


def test_dequeue(env: Env) -> list[str]:
    """A request is removed from the queue."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["dequeue: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        failures.append(f"dequeue: the enqueue failed: "
                        f"{queued.stderr.strip()!r}")
    rows = env.waiting()
    if len(rows) != 1:
        return [f"dequeue: the request was not recorded: {rows!r}"]
    request = rows[0]["id"]
    removed = env.run("dequeue", str(request))
    if removed.returncode != 0:
        failures.append(f"dequeue: the removal failed: "
                        f"{removed.stderr.strip()!r}")
    if env.waiting():
        failures.append(f"dequeue: the request is still waiting: "
                        f"{env.waiting()!r}")
    # the issue the request held is free again
    if env.run("release", "1").returncode != 0:
        failures.append("dequeue: the release failed")
    plain = env.spawn(6, session="coord-b")
    if plain.returncode != 0:
        failures.append(f"dequeue: the issue was still held: "
                        f"{plain.stderr.strip()!r}")
    return failures


def test_completion_between_the_lookup_and_the_stop(env: Env) -> list[str]:
    """A start that finishes while the recovery looks is left alone.

    The recovery looked and saw no window, and the start recorded its
    window in between. The keeper stops the lease only while it is still
    unfinished, so the lease keeps running.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["completion race: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"completion race: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"completion race: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"completion race: the take failed: {answer!r}"]
    age_lease(env, lease)
    # the recovery looks, and the look waits
    (env.data / "hold_list_windows").write_text("")
    dispatched = subprocess.Popen([str(env.lane), "dispatch"],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and (env.data / "hold_list_windows").exists():
        time.sleep(0.05)
    # the start finishes while the recovery waits
    status, answer = keeper_status(env, f"/api/lease/{lease}/opened", {})
    if status != 200:
        dispatched.kill()
        return [f"completion race: the completion was refused: {answer!r}"]
    (env.data / "release_list_windows").write_text("")
    out, err = dispatched.communicate(timeout=60)
    row = lease_row(env, lease)
    if row.get("state") != "busy":
        failures.append(f"completion race: the lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    if not row.get("window_opened_at"):
        failures.append("completion race: the completion was not recorded")
    rows = env.requests()
    if [row for row in rows if row["state"] == "failed"]:
        failures.append(f"completion race: the request was marked failed: "
                        f"{rows!r}")
    if "ERR incomplete" in err:
        failures.append(f"completion race: the recovery reported the lease: "
                        f"{err.strip()!r}")
    return failures


def test_stop_before_the_completion(env: Env) -> list[str]:
    """A lease the recovery stopped refuses its late completion.

    The start closes the window it opened itself, and the lease stays
    stopped.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    # the spawn waits at its window, so the recovery finds no window
    (env.data / "hold_new_window").write_text("")
    spawned = subprocess.Popen(
        [str(env.lane), "spawn", "--repo", REPO, "--issue", "5", "--harness",
         "hermes", "--profile", "minimax", "--session", "coord-a"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and not leases_in(env):
        time.sleep(0.05)
    if not leases_in(env):
        spawned.kill()
        return ["stop first: the spawn did not claim a lease"]
    age_lease(env, 1)
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"stop first: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"stop first: the lease reads {row.get('state')!r} "
                        f"rather than 'stopped'")
    # the start goes on, and its completion is refused
    (env.data / "release_new_window").write_text("")
    out, err = spawned.communicate(timeout=60)
    if spawned.returncode == 0:
        failures.append("stop first: the spawn reported success")
    elif "ERR lease" not in err:
        failures.append(f"stop first: the spawn did not report the lease: "
                        f"{err.strip()!r}")
    if "tooling-5" in (env.sockets / "windows").read_text():
        failures.append("stop first: the window the start opened was left open")
    row = lease_row(env, 1)
    if row.get("state") != "stopped":
        failures.append(f"stop first: the lease reads {row.get('state')!r} "
                        f"rather than 'stopped'")
    return failures


def held_spawn(env: Env, hold: str, *extra: str) -> subprocess.Popen | None:
    """A pi spawn of issue 5, waiting at the stub's `hold` file."""
    (env.data / hold).write_text("")
    spawned = subprocess.Popen(
        [str(env.lane), "spawn", "--repo", REPO, "--issue", "5", "--harness",
         "pi", "--profile", "minimax", "--session", "coord-a", *extra],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and (env.data / hold).exists():
        time.sleep(0.05)
    if (env.data / hold).exists():
        spawned.kill()
        spawned.communicate()
        return None
    return spawned


def test_report_during_the_start(env: Env) -> list[str]:
    """A report that lands mid-start leaves the lease busy.

    Before the window opens the pane reads as gone, and after it the
    pane reads idle: either state, posted, made the start's `opened`
    refuse.
    """
    failures = []
    for hold, release in (("hold_new_window", "release_new_window"),
                          ("hold_launch", "release_launch")):
        world = env.sibling(hold)
        token = world.tmp / "reporter-token"
        token.write_text(f"{TOKENS['reporter']}\n")
        token.chmod(0o600)
        reporter = world.tmp / "reporter.toml"
        reporter.write_text(config_text(world.cfg, world.keeper_url,
                                        str(token)))
        spawned = held_spawn(world, hold)
        if spawned is None:
            failures.append(f"report mid-start ({hold}): the spawn never "
                            "reached the hold")
            continue
        world.set_pane("tooling-5", PI_IDLE)
        reported = world.run("report", extra={"LANE_CONFIG": str(reporter)})
        if reported.returncode != 0:
            failures.append(f"report mid-start ({hold}): the report failed: "
                            f"{reported.stderr.strip()!r}")
        row = lease_row(world, 1)
        if row.get("state") != "busy":
            failures.append(f"report mid-start ({hold}): the lease reads "
                            f"{row.get('state')!r} rather than 'busy'")
        (world.data / release).write_text("")
        _, err = spawned.communicate(timeout=60)
        if spawned.returncode != 0:
            failures.append(f"report mid-start ({hold}): the spawn failed: "
                            f"{err.strip()!r}")
        row = lease_row(world, 1)
        if row.get("state") != "busy" or not row.get("window_opened_at"):
            failures.append(f"report mid-start ({hold}): the start did not "
                            f"finish: {row!r}")
        world.stop_keeper()
    return failures


def test_report_leaves_a_resumed_lane(env: Env) -> list[str]:
    """A report that read a stopped lane leaves it alone once resumed.

    The report reads the leases and then asks tmux about the window; a
    resume in between opens a new one, and the report's `stopped` was
    about the old.
    """
    failures = []
    if env.spawn(1).returncode != 0:
        return ["report across a resume: the spawn failed"]
    stop_lane(env, 1)
    token = env.tmp / "reporter-token"
    token.write_text(f"{TOKENS['reporter']}\n")
    token.chmod(0o600)
    reporter = env.tmp / "reporter.toml"
    reporter.write_text(config_text(env.cfg, env.keeper_url, str(token)))
    (env.data / "hold_list_windows").write_text("")
    report = subprocess.Popen(
        [str(env.lane), "report"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
        env=env.env({"LANE_CONFIG": str(reporter)}))
    deadline = time.time() + 30
    while time.time() < deadline and (env.data / "hold_list_windows").exists():
        time.sleep(0.05)
    resumed = env.run("resume", "1")
    (env.data / "release_list_windows").write_text("")
    _, err = report.communicate(timeout=60)
    if resumed.returncode != 0:
        return [f"report across a resume: the resume failed: "
                f"{resumed.stderr.strip()!r}"]
    if report.returncode != 0:
        failures.append(f"report across a resume: the report failed: "
                        f"{err.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "busy":
        failures.append(f"report across a resume: the lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    return failures


def test_start_failing_after_its_window(env: Env) -> list[str]:
    """A start that fails after its window opened takes back all it made.

    The lease goes, so the issue can be spawned again, and the window,
    worktree and branch the start cut go with it.
    """
    failures = []
    brief = brief_file(env)
    spawned = held_spawn(env, "hold_launch", "--brief", str(brief))
    if spawned is None:
        return ["failed start: the spawn never reached the hold"]
    brief.unlink()
    (env.data / "release_launch").write_text("")
    _, err = spawned.communicate(timeout=60)
    if spawned.returncode == 0:
        failures.append("failed start: the spawn reported success")
    elif "brief" not in err:
        failures.append(f"failed start: the failure names no brief: "
                        f"{err.strip()!r}")
    if keeper_now(env):
        failures.append(f"failed start: a lease survived: {keeper_now(env)!r}")
    if "tooling-5" in (env.sockets / "windows").read_text():
        failures.append("failed start: the window was left open")
    if (env.worktree_root / "tooling-5").exists():
        failures.append("failed start: the worktree was left behind")
    if branch_exists(env, lease_branch(5, 1)):
        failures.append("failed start: the branch was left behind")
    again = env.spawn(5)
    if again.returncode != 0:
        failures.append(f"failed start: the issue stayed leased: "
                        f"{again.stderr.strip()!r}")
    return failures


def test_release_frees_an_incomplete_lease(env: Env) -> list[str]:
    """A release closes the window of an incomplete lease and frees the
    unit."""
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["release incomplete: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"release incomplete: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"release incomplete: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"release incomplete: the take failed: {answer!r}"]
    env.open_window("tooling-6")
    age_lease(env, lease)
    released = env.run("release", str(lease))
    if released.returncode != 0:
        failures.append(f"release incomplete: the release failed: "
                        f"{released.stderr.strip()!r}")
    row = lease_row(env, lease)
    if row.get("state") != "released":
        failures.append(f"release incomplete: the lease reads "
                        f"{row.get('state')!r} rather than 'released'")
    if "tooling-6" in (env.sockets / "windows").read_text():
        failures.append("release incomplete: the window was left open")
    # the unit is free
    plain = env.spawn(7, session="coord-c")
    if plain.returncode != 0:
        failures.append(f"release incomplete: the unit was not freed: "
                        f"{plain.stderr.strip()!r}")
    return failures


def test_release_while_the_spawn_runs(env: Env) -> list[str]:
    """A release that lands between the claim and the window holds.

    The spawn completes into a lease that is no longer busy: it reports
    the lease, closes the window it opened, and the pool counts one
    lane, not two. A lease whose spawn died before the window stays
    releasable, so its unit comes back.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []

    def hold() -> subprocess.Popen:
        (env.data / "hold_new_window").write_text("")
        proc = subprocess.Popen(
            [str(env.lane), "spawn", "--repo", REPO, "--issue", "1",
             "--harness", "hermes", "--profile", "minimax", "--session",
             "coord-a"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=env.env())
        deadline = time.time() + 30
        while time.time() < deadline \
                and (env.data / "hold_new_window").exists():
            time.sleep(0.05)
        return proc

    # the release lands while the spawn is between the claim and its
    # window
    spawned = hold()
    released = env.run("release", "1")
    if released.returncode != 0:
        failures.append(f"release in flight: the release failed: "
                        f"{released.stderr.strip()!r}")
    (env.data / "release_new_window").write_text("")
    _, err = spawned.communicate(timeout=60)
    if spawned.returncode == 0:
        failures.append("release in flight: the spawn reported success")
    elif "ERR lease" not in err:
        failures.append(f"release in flight: the spawn did not report the "
                        f"lease: {err.strip()!r}")
    if "tooling-1" in (env.sockets / "windows").read_text():
        failures.append("release in flight: the window was left open")
    second = env.spawn(2)
    if second.returncode != 0:
        failures.append(f"release in flight: the freed unit was not taken: "
                        f"{second.stderr.strip()!r}")
    row = lease_row(env, 1)
    if row.get("state") != "released":
        failures.append(f"release in flight: lease 1 reads "
                        f"{row.get('state')!r} rather than 'released'")
    row = lease_row(env, 2)
    if row.get("state") != "busy":
        failures.append(f"release in flight: lease 2 reads "
                        f"{row.get('state')!r} rather than 'busy'")

    # a lease whose spawn died before the window stays releasable
    fresh = env.sibling("dead-spawn")
    cfg = fresh.default_config()
    cfg["pools"]["minimax"] = 1
    fresh.write_config(cfg)
    (fresh.data / "hold_new_window").write_text("")
    spawned = subprocess.Popen(
        [str(fresh.lane), "spawn", "--repo", REPO, "--issue", "1",
         "--harness", "hermes", "--profile", "minimax", "--session",
         "coord-a"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=fresh.env())
    deadline = time.time() + 30
    while time.time() < deadline \
            and (fresh.data / "hold_new_window").exists():
        time.sleep(0.05)
    spawned.kill()
    spawned.communicate()
    (fresh.data / "release_new_window").write_text("")
    released = fresh.run("release", "1")
    if released.returncode != 0:
        failures.append(f"dead spawn: the release failed: "
                        f"{released.stderr.strip()!r}")
    plain = fresh.spawn(2)
    if plain.returncode != 0:
        failures.append(f"dead spawn: the unit was not freed: "
                        f"{plain.stderr.strip()!r}")
    return failures


def test_renamed_window_lets_the_recovery_stop_the_lease(env: Env) -> list[str]:
    """A window that is somebody else's can be renamed out of the way.

    The next dispatch finds the lane's window absent, and the lease
    stops without a window being killed.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 1
    env.write_config(cfg)
    failures = []
    if env.spawn(5).returncode != 0:
        return ["renamed window: the spawn failed"]
    queued = env.spawn(6, session="coord-b", extra=("--queue",))
    if queued.returncode != 0:
        return [f"renamed window: the enqueue failed: "
                f"{queued.stderr.strip()!r}"]
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    promoted = answer.get("promoted") or []
    if len(promoted) != 1:
        return [f"renamed window: the release did not promote: {answer!r}"]
    lease = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{lease}/start", {})
    if status != 200:
        return [f"renamed window: the take failed: {answer!r}"]
    env.open_window("tooling-6")
    age_lease(env, lease)
    renamed = subprocess.run([str(env.bin / "tmux"), "rename-window", "-t",
                              "0:tooling-6", "tooling-6-other"],
                             capture_output=True, text=True, env=env.env())
    if renamed.returncode != 0:
        return [f"renamed window: the rename failed: {renamed.stderr!r}"]
    dispatched = env.run("dispatch")
    if dispatched.returncode != 0:
        failures.append(f"renamed window: the dispatch failed: "
                        f"{dispatched.stderr.strip()!r}")
    row = lease_row(env, lease)
    if row.get("state") != "stopped":
        failures.append(f"renamed window: the lease reads "
                        f"{row.get('state')!r} rather than 'stopped'")
    if "kill-window" in env.log("tmux.log"):
        failures.append(f"renamed window: a window was killed: "
                        f"{env.log('tmux.log')!r}")
    if "tooling-6-other" not in (env.sockets / "windows").read_text():
        failures.append("renamed window: the renamed window was removed")
    return failures


def test_batch_carries_on_after_the_recovery(env: Env) -> list[str]:
    """A batch of promoted leases starts even when the first one loses to
    the recovery.

    The recovery fails the request of the lease it stopped, and the
    dispatcher fails it again: that has to leave the other lease alone.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 2
    env.write_config(cfg)
    failures = []
    for issue in (5, 6):
        if env.spawn(issue).returncode != 0:
            return [f"batch: the spawn for issue {issue} failed"]
    for issue in (7, 8):
        queued = env.spawn(issue, session="coord-b", extra=("--queue",))
        if queued.returncode != 0:
            failures.append(f"batch: the enqueue for issue {issue} failed: "
                            f"{queued.stderr.strip()!r}")
    promoted = []
    for lease in ("1", "2"):
        status, answer = keeper_status(env, f"/api/lease/{lease}/release", {})
        promoted.extend(answer.get("promoted") or [])
    if len(promoted) != 2:
        return [f"batch: the releases did not promote two leases: "
                f"{promoted!r}"]
    # the dispatch takes the first lease and waits at its window
    (env.data / "hold_new_window").write_text("")
    dispatched = subprocess.Popen([str(env.lane), "dispatch"],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and (env.data / "hold_new_window").exists():
        time.sleep(0.05)
    first = int(promoted[0]["id"])
    status, answer = keeper_status(env, f"/api/lease/{first}/interrupted", {})
    if status != 200:
        dispatched.kill()
        return [f"batch: the recovery did not stop the lease: {answer!r}"]
    (env.data / "release_new_window").write_text("")
    out, err = dispatched.communicate(timeout=120)
    second = int(promoted[1]["id"])
    row = lease_row(env, second)
    if row.get("state") != "busy":
        failures.append(f"batch: the second lease reads "
                        f"{row.get('state')!r} rather than 'busy'")
    if "tooling-8" not in (env.sockets / "windows").read_text():
        failures.append(f"batch: the second lane did not start: "
                        f"{err.strip()!r}")
    return failures


def captures_read(env: Env) -> int:
    """How many panes the stub tmux has been asked for."""
    return env.log("tmux.log").count("capture-pane")


def test_a_lease_released_during_the_settle(env: Env) -> list[str]:
    """A lease another session ends during the settle is passed over.

    `read_states` captures every live pane, waits a settle so a pi
    spinner between frames can be told from an idle lane, and only then
    posts the states. The other session releases its lease inside that
    wait, and the reader's own `lane list` still succeeds and still
    records the lane that kept running.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 4
    env.write_config(cfg)
    if env.spawn(5, harness="pi", session="coord-b").returncode != 0:
        return ["settle release: the pi spawn failed"]
    if env.spawn(6, harness="hermes", session="coord-a").returncode != 0:
        return ["settle release: the hermes spawn failed"]
    env.set_pane("tooling-5", PI_IDLE)
    env.set_pane("tooling-6", HERMES_IDLE)
    live = len(keeper_now(env))
    before = captures_read(env)
    listing = subprocess.Popen(
        [str(env.lane), "list", "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env({"LANE_PI_SETTLE": "5"}))
    deadline = time.time() + 30
    while (time.time() < deadline
           and captures_read(env) < before + live):
        time.sleep(0.05)
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    if status != 200:
        listing.kill()
        return [f"settle release: the release failed: {answer!r}"]
    out, err = listing.communicate(timeout=120)
    failures = []
    if listing.returncode != 0:
        failures.append(f"settle release: the list failed: {err.strip()!r}")
    if lease_row(env, 1).get("state") != "released":
        failures.append("settle release: the ended lease reads "
                        f"{lease_row(env, 1).get('state')!r} rather than "
                        "'released'")
    if lease_row(env, 2).get("state") != "idle":
        failures.append("settle release: the live lease reads "
                        f"{lease_row(env, 2).get('state')!r} rather than "
                        "'idle'")
    return failures


def test_a_lease_released_during_the_look(env: Env) -> list[str]:
    """A spawn goes through when the recovery passes over an ended lease.

    `reconcile` reads the live leases, asks tmux about each window, and
    posts the stop. The read of the windows is held, and the lease is
    released inside it.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 4
    env.write_config(cfg)
    if env.spawn(5, session="coord-b").returncode != 0:
        return ["look release: the spawn failed"]
    env.remove_window("tooling-5")
    (env.data / "hold_list_windows").write_text("")
    spawned = subprocess.Popen(
        [str(env.lane), "spawn", "--repo", REPO, "--issue", "6", "--harness",
         "hermes", "--profile", "minimax", "--session", "coord-a"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env.env())
    deadline = time.time() + 30
    while time.time() < deadline and (env.data / "hold_list_windows").exists():
        time.sleep(0.05)
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    if status != 200:
        (env.data / "release_list_windows").write_text("")
        spawned.kill()
        return [f"look release: the release failed: {answer!r}"]
    (env.data / "release_list_windows").write_text("")
    out, err = spawned.communicate(timeout=120)
    failures = []
    if spawned.returncode != 0:
        failures.append(f"look release: the spawn failed: {err.strip()!r}")
    if lease_row(env, 1).get("state") != "released":
        failures.append("look release: the ended lease reads "
                        f"{lease_row(env, 1).get('state')!r} rather than "
                        "'released'")
    return failures


def test_a_lease_released_during_the_report(env: Env) -> list[str]:
    """The reporter passes over a lease that ended while it read.

    `cmd_report` reads the live leases, looks at each window, and posts
    what it saw. The window read is held, and the lease is released
    inside it; the report of the lane that kept running still lands.
    """
    cfg = env.default_config()
    cfg["pools"]["minimax"] = 4
    env.write_config(cfg)
    if env.spawn(5, session="coord-b").returncode != 0:
        return ["report release: the spawn failed"]
    if env.spawn(6, session="coord-a").returncode != 0:
        return ["report release: the second spawn failed"]
    env.set_pane("tooling-6", HERMES_IDLE)
    (env.data / "hold_list_windows").write_text("")
    reported = subprocess.Popen(
        [str(env.lane), "report"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=env.env())
    deadline = time.time() + 30
    while (time.time() < deadline
           and (env.data / "hold_list_windows").exists()):
        time.sleep(0.05)
    status, answer = keeper_status(env, "/api/lease/1/release", {})
    if status != 200:
        (env.data / "release_list_windows").write_text("")
        reported.kill()
        return [f"report release: the release failed: {answer!r}"]
    (env.data / "release_list_windows").write_text("")
    out, err = reported.communicate(timeout=120)
    failures = []
    if reported.returncode != 0:
        failures.append(f"report release: the report failed: {err.strip()!r}")
    elif "ERR lease" in err:
        failures.append(f"report release: the report named a lease: "
                        f"{err.strip()!r}")
    if lease_row(env, 2).get("state") != "idle":
        failures.append("report release: the live lease reads "
                        f"{lease_row(env, 2).get('state')!r} rather than "
                        "'idle'")
    return failures


def test_a_report_post_the_role_forbids(env: Env) -> list[str]:
    """A report the keeper refuses for a reason of its own still fails.

    A reader's token reads the record and posts nothing, so the state
    post of every lane is refused and counted.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["report role: the spawn failed"]
    env.token = TOKENS["reader"]
    env.write_config(env.cfg)
    reported = env.run("report")
    if reported.returncode == 0:
        failures.append("report role: the report succeeded on a token that "
                        "may post no state")
    elif "role" not in reported.stderr:
        failures.append(f"report role: the failure did not name the role: "
                        f"{reported.stderr.strip()!r}")
    return failures


def test_a_state_post_the_role_forbids(env: Env) -> list[str]:
    """A state post refused for a reason of its own fails the command.

    A reader's token reads the record and posts nothing, so the read of
    the leases succeeds and the post of a state is refused.
    """
    failures = []
    if env.spawn(5).returncode != 0:
        return ["role post: the spawn failed"]
    env.token = TOKENS["reader"]
    env.write_config(env.cfg)
    listing = env.run("list")
    if listing.returncode == 0:
        failures.append("role post: the list succeeded on a token that may "
                        "post no state")
    elif "ERR role" not in listing.stderr:
        failures.append(f"role post: the refusal did not name the role: "
                        f"{listing.stderr.strip()!r}")
    return failures


CASES = [
    ("race", test_race),
    ("lease-released-in-the-settle", test_a_lease_released_during_the_settle),
    ("lease-released-in-the-look", test_a_lease_released_during_the_look),
    ("lease-released-in-the-report", test_a_lease_released_during_the_report),
    ("report-post-the-role-forbids", test_a_report_post_the_role_forbids),
    ("state-post-the-role-forbids", test_a_state_post_the_role_forbids),
    ("read-under-a-write-lock", test_read_under_a_write_lock),
    ("pool-sum", test_pool_sum),
    ("pool-across-harnesses", test_pool_across_harnesses),
    ("same-issue", test_same_issue),
    ("same-worktree", test_same_worktree),
    ("released-frees", test_released_frees),
    ("release-in-flight", test_release_while_the_spawn_runs),
    ("stopped-pool", test_stopped_holds_no_pool_unit),
    ("spawn-reconciles", test_spawn_reconciles),
    ("same-window", test_same_window),
    ("claim-in-flight", test_claim_in_flight),
    ("old-database", test_old_database),
    ("interrupted", test_interrupted),
    ("taken-places", test_refuses_taken_places),
    ("leased-branch", test_undo_leaves_a_leased_branch),
    ("branch-names-the-lease", test_branch_names_the_lease),
    ("explicit-branch-is-kept", test_explicit_branch_is_kept),
    ("step-failure", test_step_failure),
    ("label-failure", test_label_failure),
    ("config", test_config),
    ("order", test_order),
    ("stopped", test_stopped),
    ("states", test_states),
    ("claude-captures", test_claude_reads_one_capture),
    ("release-twice", test_release_twice),
    ("set-state-released", test_set_state_released),
    ("finish-merged", test_finish_merged),
    ("finish-tracking-ref", test_finish_tracking_ref),
    ("finish-processes", test_finish_processes),
    ("finish-open-pr", test_finish_open_pr),
    ("finish-busy", test_finish_busy),
    ("finish-dirty", test_finish_dirty),
    ("finish-head-mismatch", test_finish_head_mismatch),
    ("finish-no-pr", test_finish_no_pr),
    ("finish-review-lane", test_finish_review_lane),
    ("finish-review-lane-dirty", test_finish_review_lane_dirty),
    ("finish-review-lane-commits", test_finish_review_lane_commits),
    ("finish-detached-head-commit", test_finish_detached_head_commit),
    ("finish-renamed-branch-away", test_finish_renamed_branch_away),
    ("finish-busy-review-lane", test_finish_busy_review_lane),
    ("finish-busy-dirty-review-lane", test_finish_busy_dirty_review_lane),
    ("finish-closed-pr", test_finish_closed_pr),
    ("finish-unresolvable-base", test_finish_unresolvable_base),
    ("finish-merged-holding-work", test_finish_merged_holding_work),
    ("finish-merged-review-lane", test_finish_merged_leaves_a_review_lane),
    ("finish-renamed-branch", test_finish_renamed_branch),
    ("finish-abandon-renamed-branch", test_finish_abandon_renamed_branch),
    ("finish-abandon", test_finish_abandon),
    ("finish-abandon-ahead", test_finish_abandon_ahead),
    ("finish-abandon-merged", test_finish_abandon_merged),
    ("finish-prune-fails", test_finish_prune_fails),
    ("finish-prune-in-the-clone", test_finish_prune_in_the_clone),
    ("finish-merged-prunes-each-clone", test_finish_merged_prunes_each_clone),
    ("finish-merged-lanes", test_finish_merged_lanes),
    ("finish-merged-session", test_finish_merged_only_the_callers_session),
    ("finish-merged-refusals", test_finish_merged_refusals),
    ("history-facts", test_history_facts),
    ("list-pr", test_list_pr),
    ("list-released", test_list_hides_the_released_lanes),
    ("list-no-live", test_list_with_no_live_lane),
    ("list-stopped", test_list_shows_a_stopped_lane),
    ("pr-created-before-the-lease", test_pr_created_before_the_lease),
    ("finish-continuation-pr", test_finish_continuation_pr),
    ("finish-reused-branch-ignores-older-pr",
     test_finish_reused_branch_ignores_older_pr),
    ("report-continuation-pr", test_report_continuation_pr),
    ("finish-continuation-from-renamed-branch",
     test_finish_continuation_from_renamed_branch),
    ("finish-continuation-refs-spelling",
     test_finish_continuation_refs_spelling),
    ("spawn-session", test_spawn_session),
    ("spawn-gh-config-dir", test_spawn_gh_config_dir),
    ("spawn-without-gh-config-dir", test_spawn_without_gh_config_dir),
    ("spawn-gh-config-dir-tilde", test_spawn_expands_a_tilde_in_gh_config_dir),
    ("harness-without-session", test_harness_without_session),
    ("harness-model", test_harness_model),
    ("old-database-session", test_old_database_session),
    ("resume", test_resume),
    ("resume-refuses", test_resume_refuses),
    ("resume-pool", test_resume_pool),
    ("resume-without-worktree", test_resume_without_worktree),
    ("resume-open-window", test_resume_open_window),
    ("resume-window-fails", test_resume_window_fails),
    ("resume-interrupted", test_resume_interrupted),
    ("resume-race", test_resume_race),
    ("check", test_check),
    ("reconcile-leaves-a-resumed-lane", test_reconcile_leaves_a_resumed_lane),
    ("keeper-unreachable", test_keeper_unreachable),
    ("token-file-mode", test_token_file_mode),
    ("check-reader-token", test_check_reader_token),
    ("report", test_report),
    ("report-stopped", test_report_stopped),
    ("report-no-helper-on-path", test_report_without_the_helper_on_path),
    ("remote-helper-checkout", test_remote_helper_from_the_named_checkout),
    ("remote-helper-runs", test_remote_helper_runs_from_the_named_checkout),
    ("tools-shell-chars", test_tools_a_shell_would_read_is_refused),
    ("report-progress", test_report_progress),
    ("report-log-cursor", test_report_log_cursor),
    ("claude-log-progress", test_claude_log_progress),
    ("claude-log-cursor", test_claude_log_cursor_splits_a_response),
    ("pi-log-total", test_pi_log_total),
    ("claude-log-total", test_claude_log_total_adds_a_response_once),
    ("log-cursor-no-total", test_log_cursor_without_a_total_recounts),
    ("claude-lease-progress", test_claude_lease_progress),
    ("claude-lease-progress-configured-root",
     test_claude_lease_progress_configured_root),
    ("claude-log-path", test_claude_log_path),
    ("report-progress-missing", test_report_progress_missing),
    ("report-quota-windows", test_report_quota_windows),
    ("report-quota-unknown", test_report_quota_unknown_window),
    ("report-quota-shape", test_report_quota_bad_shape),
    ("report-quota-idle", test_report_quota_idle_window),
    ("report-quota-http", test_report_quota_http_error),
    ("report-quota-timeout", test_report_quota_timeout),
    ("report-quota-key", test_report_quota_missing_key),
    ("report-quota-throttled", test_report_quota_throttled),
    ("report-quota-unconfigured", test_report_quota_unconfigured),
    ("report-quota-home", test_report_quota_key_stays_home),
    ("report-quota-escape", test_report_quota_never_stops_the_report),
    ("report-quota-redirect", test_report_quota_redirect),
    ("report-quota-short", test_report_quota_short_body),
    ("report-quota-route", test_report_quota_keeper_without_the_route),
    ("report-quota-cap", test_report_quota_over_cap),
    ("report-quota-nan", test_report_quota_unusable_numbers),
    ("report-quota-unpaired", test_report_quota_unpaired_unit),
    ("report-quota-drip", test_report_quota_drip),
    ("report-quota-much", test_report_quota_too_much),
    ("report-quota-order", test_report_quota_reports_the_lanes_first),
    ("report-quota-brackets", test_report_quota_brackets),
    ("report-quota-claude", test_report_quota_claude_windows),
    ("report-quota-claude-login", test_report_quota_claude_no_login),
    ("report-quota-claude-shape", test_report_quota_claude_shape),
    ("report-quota-claude-http", test_report_quota_claude_http),
    ("report-quota-named", test_report_quota_named),
    ("report-quota-unknown-name", test_report_quota_unknown_name),
    ("config-quota-claude", test_config_quota_claude),
    ("quota-install", test_quota_install),
    ("quota-docs", test_quota_docs),
    ("config-quota-name", test_config_quota_pool_name),
    ("ssh-argv", test_ssh_argv),
    ("local-agent", test_local_agent),
    ("unreachable-agent", test_unreachable_agent),
    ("remote-command", test_remote_command_carries_the_socket_dir),
    ("remote-tmux", test_remote_tmux_finds_the_server),
    ("report-install", test_report_install),
    ("dispatch-install", test_dispatch_install),
    ("sweep-install", test_sweep_install),
    ("queue-records", test_queue_records),
    ("queue-with-room", test_queue_claims_when_there_is_room),
    ("brief-without-queue", test_brief_without_queue),
    ("brief-must-exist", test_brief_must_exist),
    ("release-starts-the-oldest", test_release_starts_the_oldest),
    ("plain-spawn-refused", test_plain_spawn_refused_with_a_queue),
    ("release-races-a-plain-spawn", test_release_races_a_plain_spawn),
    ("stopped-keeps-its-unit", test_stopped_keeps_its_unit),
    ("stopped-grace-passes", test_stopped_grace_passes),
    ("failed-start", test_failed_start),
    ("two-dispatchers", test_two_dispatchers),
    ("dequeue", test_dequeue),
    ("taken-worktree-survives", test_taken_worktree_survives),
    ("interrupted-start-window", test_interrupted_start_with_a_window),
    ("interrupted-start-unknown-window", test_interrupted_start_unknown_window),
    ("interrupted-start-no-session", test_interrupted_start_without_a_session),
    ("completed-start", test_completed_start_is_left_alone),
    ("completion-race", test_completion_between_the_lookup_and_the_stop),
    ("stop-before-completion", test_stop_before_the_completion),
    ("report-during-the-start", test_report_during_the_start),
    ("report-leaves-a-resumed-lane", test_report_leaves_a_resumed_lane),
    ("start-failing-after-its-window", test_start_failing_after_its_window),
    ("release-frees-an-incomplete-lease", test_release_frees_an_incomplete_lease),
    ("renamed-window", test_renamed_window_lets_the_recovery_stop_the_lease),
    ("batch-after-the-recovery", test_batch_carries_on_after_the_recovery),
    ("state-read", test_state_read_leaves_an_unfinished_start_alone),
    ("interrupted-start-no-window", test_interrupted_start_without_a_window),
    ("interrupted-resume", test_interrupted_resume),
    ("brief-removed", test_brief_removed_before_the_start),
    ("brief-must-be-absolute", test_brief_must_be_absolute),
    ("brief-must-be-a-file", test_brief_must_be_a_file),
    ("brief-replaced-by-a-directory", test_brief_replaced_by_a_directory),
    ("queue-cost", test_queue_refuses_a_cost_the_pool_cannot_hold),
]


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        for name, case in CASES:
            directory = tmp / name
            directory.mkdir()
            env = Env(directory)
            try:
                failures.extend(case(env))
            except AssertionError as exc:
                failures.append(f"{name}: unexpected assertion error: {exc}")
            finally:
                env.stop_keeper()
    if failures:
        print("FAIL:")
        for failure in failures:
            print(" -", failure)
        return 1
    print(f"PASS {len(CASES)} lane cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())

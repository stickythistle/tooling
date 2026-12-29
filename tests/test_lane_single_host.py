#!/usr/bin/env python3
"""The single-host lane service, end to end, from what setup writes.

`install/lanes/setup.sh` runs in a throwaway HOME; the keeper it links
into ~/bin starts from the settings it wrote; `lane spawn` opens a lane
on a scratch repository in a throwaway tmux server; `lane report` reads
the pane busy, then idle; `lane finish` takes it down.

Only what a single host cannot run is stubbed: systemd (the setup
test's stubs), the forge (`gh`), and the builder prune. `ssh` is a
tripwire. The environment is built, not inherited, so no socket, host
or lease of the caller's reaches the lane.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# The checkout is read, never written: no bytecode cache beside it.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_lanes_setup import World  # noqa: E402

STUB_GH = r'''#!/bin/sh
printf '%s\n' "$*" >> "$STUB_DATA/gh.log"
case "$1 $2" in
"pr list") echo '[]' ;;
esac
exit 0
'''

STUB_SSH = r'''#!/bin/sh
printf '%s\n' "$*" >> "$STUB_DATA/ssh.log"
exit 255
'''

STUB_PRUNE = r'''#!/bin/sh
printf '%s\n' "$*" >> "$STUB_DATA/remote-prune.log"
exit 0
'''

RULE = "─" * 40
BUSY = "  Opus 5.5 · esc to interrupt"
IDLE = "  Opus 5.5 · ? for shortcuts"

# A Claude Code pane as the reporter reads it: the footer below the last
# rule names the model, and says "esc to interrupt" while it works.
STUB_HARNESS = '''#!/bin/sh
draw() {{ printf '\\033[2J\\033[H> stub harness\\n{rule}\\n%s\\n' "$1"; }}
draw '{busy}'
while [ ! -e '{go}' ]; do sleep 0.1; done
draw '{idle}'
exec sleep 600
'''

DEADLINE = 15.0


def wait_for(what: str, probe) -> str | None:
    """Poll `probe` until it is truthy; a failure message if it never is."""
    end = time.time() + DEADLINE
    while time.time() < end:
        if probe():
            return None
        time.sleep(0.1)
    return f"timed out waiting for {what}"


class Lanes:
    """The world after setup: the commands, the keeper and the tmux server."""

    def __init__(self, tmp: Path):
        self.world = World(tmp)
        self.home = self.world.home
        self.data = self.world.data
        stubs = tmp / "stub-bin"
        for name, body in (("gh", STUB_GH), ("ssh", STUB_SSH),
                           ("remote-prune", STUB_PRUNE)):
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        self.sockets = tmp / "tmux"
        self.sockets.mkdir()
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin",
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "SHELL": "/bin/sh",
            "TMUX_TMPDIR": str(self.sockets),
            "STUB_DATA": str(self.data),
            "LANE_SESSION": "single-host",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for tool in ("git", "tmux"):
            found = shutil.which(tool)
            if found and os.path.dirname(found) not in self.env["PATH"]:
                self.env["PATH"] += ":" + os.path.dirname(found)
        self.world.env = self.env
        self.conf = self.home / ".config" / "agent-tools"
        self.keeper: subprocess.Popen | None = None
        self.url = ""

    def run(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(list(argv), capture_output=True, text=True,
                              env=self.env, timeout=60)

    def lane(self, *args: str) -> subprocess.CompletedProcess:
        return self.run(str(self.home / "bin" / "lane"), *args)

    def tmux(self, *args: str) -> subprocess.CompletedProcess:
        return self.run("tmux", *args)

    def start_keeper(self) -> str | None:
        """Start the keeper as its unit does, and learn the port it took."""
        env = dict(self.env, LANE_KEEPER_CONFIG=str(self.conf /
                                                     "lane-keeper.toml"))
        self.keeper = subprocess.Popen(
            [str(self.home / "bin" / "lane-keeper")], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        line = self.keeper.stdout.readline()
        match = re.search(r"on (http://127\.0\.0\.1:\d+)", line)
        if not match:
            return f"keeper: no address in {line!r}"
        self.url = match.group(1)
        return None

    def lease(self, lease_id: int) -> dict:
        """The lease, read with the reader token."""
        token = (self.conf / "lane-reader-token").read_text().strip()
        request = urllib.request.Request(
            f"{self.url}/api/lease/{lease_id}",
            headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            return json.load(answer)

    def pane(self, target: str) -> str:
        return self.tmux("capture-pane", "-p", "-t", target).stdout

    def close(self) -> None:
        if self.keeper is not None:
            self.keeper.terminate()
            try:
                self.keeper.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.keeper.kill()
                self.keeper.wait()
            self.keeper.stdout.close()
        self.tmux("kill-server")


def edit(path: Path, old: str, new: str) -> None:
    """Change a setting the way a person editing the file would."""
    text = path.read_text()
    assert text.count(old) == 1, f"{path.name}: {old!r}"
    path.write_text(text.replace(old, new))


def scratch_repository(lanes: Lanes, tmp: Path) -> None:
    """A bare origin, and the clone lanes.toml's scratch repository names."""
    origin = tmp / "origin.git"
    clone = lanes.home / "src" / "scratch"
    who = ["-c", "user.name=T", "-c", "user.email=t@example.com"]
    for argv in (["git", "init", "-q", "--bare", "-b", "main", str(origin)],
                 ["git", "clone", "-q", str(origin), str(clone)],
                 ["git", "-C", str(clone), "symbolic-ref", "HEAD", "refs/heads/main"],
                 ["git", "-C", str(clone), *who, "commit", "-q",
                  "--allow-empty", "-m", "seed"],
                 ["git", "-C", str(clone), "push", "-q", "origin", "main"]):
        result = lanes.run(*argv)
        assert result.returncode == 0, f"{argv}: {result.stderr}"


def test_spawn_report_finish(tmp: Path) -> list[str]:
    """Setup, keeper, spawn, busy, idle, finish: one lane's whole life."""
    lanes = Lanes(tmp)
    try:
        return single_host(lanes, tmp)
    finally:
        lanes.close()


def single_host(lanes: Lanes, tmp: Path) -> list[str]:
    setup = lanes.world.setup()
    if setup.returncode != 0:
        return [f"setup: exited {setup.returncode}: {setup.stdout}"
                f"{setup.stderr}"]

    # A free port from the system, as the example's comment offers.
    edit(lanes.conf / "lane-keeper.toml", "port = 8787", "port = 0")
    failure = lanes.start_keeper()
    if failure:
        return [failure]
    go = tmp / "go-idle"
    harness = tmp / "stub-harness.sh"
    harness.write_text(STUB_HARNESS.format(rule=RULE, busy=BUSY, idle=IDLE,
                                           go=go))
    harness.chmod(0o755)
    lanes_toml = lanes.conf / "lanes.toml"
    edit(lanes_toml, 'url = "http://127.0.0.1:8787"', f'url = "{lanes.url}"')
    edit(lanes_toml, "ready_seconds = 8", "ready_seconds = 1")
    text = lanes_toml.read_text()
    text, count = re.subn(r'(\[harnesses\.claude\]\nlaunch = )"[^"]*"',
                          rf'\1"{harness} {{window}} {{model}} {{session}}"',
                          text)
    assert count == 1, "lanes.toml: no [harnesses.claude] launch"
    lanes_toml.write_text(text)

    scratch_repository(lanes, tmp)
    started = lanes.tmux("new-session", "-d", "-s", "0")
    if started.returncode != 0:
        return [f"tmux: {started.stderr}"]

    spawn = lanes.lane("spawn", "--repo", "you/scratch", "--issue", "1",
                       "--harness", "claude", "--profile", "opus")
    if spawn.returncode != 0:
        return [f"spawn: exited {spawn.returncode}: {spawn.stdout}"
                f"{spawn.stderr}"]
    lease_id = int(re.search(r"^lease (\d+)$", spawn.stdout, re.M).group(1))
    target = re.search(r"^target (\S+)$", spawn.stdout, re.M).group(1)
    worktree = Path(lanes.lease(lease_id)["worktree"])
    failures = []
    if not worktree.is_dir() or lanes.home not in worktree.parents:
        failures.append(f"spawn: worktree {worktree} is not under HOME")

    for state, footer in (("busy", BUSY), ("idle", IDLE)):
        if state == "idle":
            go.touch()
        waited = wait_for(f"the {state} pane",
                          lambda f=footer: f in lanes.pane(target))
        if waited:
            return failures + [f"{state}: {waited}: {lanes.pane(target)!r}"]
        report = lanes.lane("report")
        if report.returncode != 0:
            failures.append(f"{state}: report exited {report.returncode}: "
                            f"{report.stderr}")
        got = lanes.lease(lease_id)["state"]
        if got != state:
            failures.append(f"{state}: the keeper reads the lane as {got}")
    if failures:
        return failures

    finish = lanes.lane("finish", str(lease_id))
    if finish.returncode != 0:
        return [f"finish: exited {finish.returncode}: {finish.stdout}"
                f"{finish.stderr}"]
    lease = lanes.lease(lease_id)
    if lease["state"] != "released":
        failures.append(f"finish: the lease is {lease['state']}")
    if worktree.exists():
        failures.append(f"finish: {worktree} is still there")
    listed = lanes.run("git", "-C", str(lanes.home / "src" / "scratch"),
                       "worktree", "list", "--porcelain").stdout
    if str(worktree) in listed:
        failures.append("finish: the clone still lists the worktree")
    windows = lanes.tmux("list-windows", "-t", "0:", "-F",
                         "#{window_name}").stdout.split()
    if target.split(":", 1)[1] in windows:
        failures.append(f"finish: window {target} is still open")
    if lanes.world.calls("ssh"):
        failures.append(f"ssh was called: {lanes.world.calls('ssh')}")
    return failures


CASES = [
    ("spawn-report-finish", test_spawn_report_finish),
]


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as t:
        for name, case in CASES:
            directory = Path(t) / name
            directory.mkdir()
            failures += [f"{name}: {f}" for f in case(directory)]
    if failures:
        print("FAIL:")
        for failure in failures:
            print(" -", failure)
        return 1
    print(f"PASS {len(CASES)} single-host lane cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Pin `install/lanes/setup.sh`: one command sets up a single host, twice safely.

Each case runs the script in a throwaway HOME with a stub `systemctl` and
`loginctl` that log what they are asked, so the assertions are over what the
script did. A token must never reach the output: the settings hold digests.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP = REPO_ROOT / "install" / "lanes" / "setup.sh"
sys.path.insert(0, str(REPO_ROOT / "lib"))

import lane  # noqa: E402
import lane_keeper  # noqa: E402

ROLES = {"writer": "lane-token", "reporter": "lane-reporter-token",
         "reader": "lane-reader-token"}

# systemctl's verbs that change something; the rest only ask.
MUTATING = ("enable", "start", "restart", "daemon-reload")

STUB_SYSTEMCTL = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DATA/systemctl.log"
[ "$1" = --user ] && shift
case "$1" in
show-environment) exit 0 ;;
is-enabled|is-active)
    for a in "$@"; do name=$a; done
    grep -qx "$name" "$STUB_DATA/enabled" 2>/dev/null ;;
enable)
    for a in "$@"; do name=$a; done
    printf '%s\n' "$name" >> "$STUB_DATA/enabled" ;;
*) exit 0 ;;
esac
'''

STUB_LOGINCTL = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DATA/loginctl.log"
[ "$1" = show-user ] && echo no
exit 0
'''


class World:
    """A HOME, the stubs, and the environment the script runs in."""

    def __init__(self, tmp: Path):
        self.home = tmp / "home"
        self.home.mkdir(parents=True)
        self.data = tmp / "data"
        self.data.mkdir()
        stubs = tmp / "stub-bin"
        stubs.mkdir()
        for name, body in (("systemctl", STUB_SYSTEMCTL),
                           ("loginctl", STUB_LOGINCTL)):
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        # The interpreter itself, not a version manager's shim that
        # writes its own state under HOME.
        (stubs / "python3").symlink_to(sys.executable)
        for name in ("tmux", "gh"):
            if not shutil.which(name):
                (stubs / name).write_text("#!/bin/sh\nexit 0\n")
                (stubs / name).chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.home),
                        STUB_DATA=str(self.data),
                        PATH=f"{stubs}:{os.environ['PATH']}")

    def setup(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SETUP), *args], capture_output=True,
                              text=True, env=self.env, timeout=60)

    def tree(self) -> dict:
        """Every path under HOME, with its mode and its content or link."""
        seen = {}
        for path in sorted(self.home.rglob("*")):
            st = path.lstat()
            if path.is_symlink():
                body = "-> " + os.readlink(path)
            elif path.is_file():
                body = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                body = "dir"
            seen[str(path.relative_to(self.home))] = (st.st_mode, body)
        return seen

    def calls(self, name: str) -> list[str]:
        path = self.data / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []

    def mutations(self) -> list[str]:
        return [c for c in self.calls("systemctl")
                if c.removeprefix("--user ").split()[0] in MUTATING]

    def tokens(self) -> dict:
        conf = self.home / ".config" / "agent-tools"
        return {role: (conf / name).read_text().strip()
                for role, name in ROLES.items() if (conf / name).exists()}


def leaks(world: World, result: subprocess.CompletedProcess) -> list[str]:
    out = result.stdout + result.stderr
    return [f"the {role} token reached the output"
            for role, token in world.tokens().items() if token in out]


def sweep_with_report(enabled: list[str], label: str) -> list[str]:
    """The database sweep runs where the reporter runs, and nowhere else.

    The sweep reads the live leases from the keeper and reaches the
    builders, and the agent host holds the builders' config, their ssh and
    the checkout whose gates name the container.
    """
    if ("db-sweep.timer" in enabled) != ("lane-report.timer" in enabled):
        return [f"{label}: the database sweep is not where the reporter "
                f"is: {enabled}"]
    return []


def test_check_then_twice(tmp: Path) -> list[str]:
    """`--check` changes nothing; the first run sets up; the second changes nothing."""
    failures = []
    world = World(tmp)
    check = world.setup("--check")
    if check.returncode != 0:
        return [f"check: exited {check.returncode}: {check.stdout}{check.stderr}"]
    if world.tree():
        failures.append(f"check: HOME changed: {sorted(world.tree())}")
    if world.mutations():
        failures.append(f"check: systemctl changed something: {world.mutations()}")

    first = world.setup()
    if first.returncode != 0:
        return failures + [f"first run: exited {first.returncode}: "
                           f"{first.stdout}{first.stderr}"]
    failures += [f"first run: {x}" for x in leaks(world, first)]
    conf = world.home / ".config" / "agent-tools"
    tokens = world.tokens()
    if set(tokens) != set(ROLES):
        failures.append(f"first run: tokens written: {sorted(tokens)}")
    for role, name in ROLES.items():
        mode = (conf / name).stat().st_mode & 0o777
        if mode != 0o600:
            failures.append(f"first run: {name} is mode {mode:03o}")
    keeper_text = (conf / "lane-keeper.toml").read_text()
    for role, token in tokens.items():
        if token in keeper_text:
            failures.append(f"first run: the {role} token is in the settings")
    os.environ["HOME"], saved = str(world.home), os.environ.get("HOME")
    try:
        settings = lane_keeper.load_settings(conf / "lane-keeper.toml")
        for role, token in tokens.items():
            got = lane_keeper.role_for(settings, f"Bearer {token}")
            if got != role:
                failures.append(f"first run: the {role} token reads as {got}")
        if settings.host != "127.0.0.1":
            failures.append(f"first run: the keeper listens on {settings.host}")
        if not str(settings.database).startswith(
                str(world.home / ".local" / "state" / "agent-tools")):
            failures.append(f"first run: the database is {settings.database}")
        cfg = lane.load_config(conf / "lanes.toml")
        if cfg.agent_host is not None:
            failures.append(f"first run: [agent] ssh is {cfg.agent_host!r}")
        if cfg.keeper_token != tokens["writer"]:
            failures.append("first run: lanes.toml does not name the writer token")
        if not str(cfg.worktree_root).startswith(str(world.home)):
            failures.append(f"first run: worktree_root is {cfg.worktree_root}")
        for name, harness in cfg.harnesses.items():
            script = Path(harness.launch.split()[0])
            if script.parent.parent != REPO_ROOT or not script.is_file():
                failures.append(f"first run: harness {name} launches "
                                f"{script}, not a launcher in this checkout")
    finally:
        if saved is not None:
            os.environ["HOME"] = saved
    enabled = [c.split()[-1] for c in world.calls("systemctl")
               if " enable " in f" {c} "]
    if enabled != ["lane-keeper.service", "lane-dispatch.timer",
                   "lane-report.timer", "db-sweep.timer"]:
        failures.append(f"first run: units enabled in this order: {enabled}")
    failures += sweep_with_report(enabled, "first run")
    for unit in ("lane-keeper.service", "lane-dispatch.service",
                 "lane-report.service", "db-sweep.service",
                 "db-sweep.timer"):
        if not (world.home / ".config" / "systemd" / "user" / unit).is_file():
            failures.append(f"first run: {unit} not installed")
    if not (world.home / "bin" / "lane").resolve() == REPO_ROOT / "bin" / "lane":
        failures.append("first run: ~/bin/lane is not this checkout's")
    if "http://127.0.0.1:8787/" not in first.stdout:
        failures.append(f"first run: no dashboard URL: {first.stdout}")
    if "loginctl enable-linger" not in first.stdout:
        failures.append("first run: linger is off and the command was not said")
    if any(c.startswith("enable-linger") for c in world.calls("loginctl")):
        failures.append("first run: linger was turned on, not said")
    if f"the database sweep needs REMOTE_PRUNE_REPO in {conf}/env:" not in first.stdout:
        failures.append(f"first run: no REMOTE_PRUNE_REPO line: {first.stdout!r}")

    # A file the person edited is theirs.
    lanes_toml = conf / "lanes.toml"
    lanes_toml.write_text(lanes_toml.read_text() + "\n# mine\n")
    before, mutations = world.tree(), len(world.mutations())
    for label, args in (("second run", ()), ("check after", ("--check",))):
        again = world.setup(*args)
        if again.returncode != 0:
            failures.append(f"{label}: exited {again.returncode}: "
                            f"{again.stdout}{again.stderr}")
        failures += [f"{label}: {x}" for x in leaks(world, again)]
        if world.tree() != before:
            changed = {k for k in set(before) | set(world.tree())
                       if before.get(k) != world.tree().get(k)}
            failures.append(f"{label}: changed {sorted(changed)}")
        if len(world.mutations()) != mutations:
            failures.append(f"{label}: systemctl changed something: "
                            f"{world.mutations()[mutations:]}")
    return failures


def test_split_hosts(tmp: Path) -> list[str]:
    """`--agent-host` names the host in lanes.toml and says what goes there."""
    failures = []
    world = World(tmp)
    result = world.setup("--agent-host", "agent.example")
    if result.returncode != 0:
        return [f"agent-host: exited {result.returncode}: {result.stdout}"]
    failures += [f"agent-host: {x}" for x in leaks(world, result)]
    raw = tomllib.loads((world.home / ".config" / "agent-tools" /
                         "lanes.toml").read_text())
    if raw.get("agent", {}).get("ssh") != "agent.example":
        failures.append(f"agent-host: [agent] is {raw.get('agent')!r}")
    enabled = [c.split()[-1] for c in world.calls("systemctl")
               if " enable " in f" {c} "]
    if "lane-report.timer" in enabled:
        failures.append("agent-host: the reporter was started on the keeper host")
    failures += sweep_with_report(enabled, "agent-host")
    for wanted in ("lane-reporter-token", "--keeper-url", "lane-report.timer"):
        if wanted not in result.stdout:
            failures.append(f"agent-host: the output does not say {wanted!r}")
    if "REMOTE_PRUNE_REPO" in result.stdout:
        failures.append("agent-host: the sweep line for this host was said")
    if "units there: lane-report.timer, db-sweep.timer" not in result.stdout:
        failures.append(f"agent-host: the units there line is missing: "
                        f"{result.stdout!r}")

    agent = World(tmp / "agent")
    result = agent.setup("--keeper-url", "https://keeper.example:8787")
    if result.returncode != 0:
        return failures + [f"keeper-url: exited {result.returncode}: "
                           f"{result.stdout}"]
    conf = agent.home / ".config" / "agent-tools"
    if agent.tokens() or (conf / "lane-keeper.toml").exists():
        failures.append("keeper-url: the agent host made the keeper's files")
    raw = tomllib.loads((conf / "lanes.toml").read_text())
    if raw["keeper"]["url"] != "https://keeper.example:8787":
        failures.append(f"keeper-url: [keeper] url is {raw['keeper']['url']!r}")
    enabled = [c.split()[-1] for c in agent.calls("systemctl")
               if " enable " in f" {c} "]
    if enabled != ["lane-report.timer", "db-sweep.timer"]:
        failures.append(f"keeper-url: units enabled: {enabled}")
    failures += sweep_with_report(enabled, "keeper-url")
    agent_conf = agent.home / ".config" / "agent-tools"
    if (f"the database sweep needs REMOTE_PRUNE_REPO in "
            f"{agent_conf}/env:") not in result.stdout:
        failures.append(f"keeper-url: no REMOTE_PRUNE_REPO line: "
                        f"{result.stdout!r}")
    return failures


def test_missing_prerequisite(tmp: Path) -> list[str]:
    """A missing systemd user session stops the run before anything is written."""
    world = World(tmp)
    stub = Path(world.env["PATH"].split(":")[0]) / "systemctl"
    stub.write_text("#!/bin/sh\nexit 1\n")
    result = world.setup()
    failures = []
    if result.returncode == 0:
        failures.append("prerequisite: the run went on without systemd")
    if world.tree():
        failures.append(f"prerequisite: HOME changed: {sorted(world.tree())}")
    return failures


CASES = [
    ("check-then-twice", test_check_then_twice),
    ("split-hosts", test_split_hosts),
    ("missing-prerequisite", test_missing_prerequisite),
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
    print(f"PASS {len(CASES)} lanes setup cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())

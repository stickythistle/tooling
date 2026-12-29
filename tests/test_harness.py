#!/usr/bin/env python3
"""Pin the launchers in `harness/` and the example settings that name them.

Each launcher runs from a copy of the checkout whose `bin/lane` is a stub
that answers `lane check` from a list of live leases, and the harness it
starts is a stub on PATH that logs its arguments. The examples are read
through the loaders `lane` and the keeper use.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lib"))

import lane  # noqa: E402
import lane_keeper  # noqa: E402

SESSION = "0123456789abcdef0123456789abcdef"
DASHED = "01234567-89ab-cdef-0123-456789abcdef"
LIVE = "7"

STUB_LANE = r'''#!/usr/bin/env bash
[ "$1" = check ] && grep -qx "$2" "$STUB_DATA/live"
'''

# One argument per line, then the variables the launcher sets.
STUB_HARNESS = r'''#!/usr/bin/env bash
{ printf '%s\n' "$@"; printf 'CLAUDE_CONFIG_DIR=%s\n' "${CLAUDE_CONFIG_DIR:-}"; } \
  > "$STUB_DATA/$(basename "$0").$(ls "$STUB_DATA" | wc -l)"
'''

# The placeholder the examples give the agent host's checkout.
EXAMPLE_CHECKOUT = "~/agent-tools"
# How each launcher's usage line names what a launch line fills.
USAGE_NAMES = {"{window}": "WINDOW", "{model}": "MODEL",
               "{session}": "SESSION_ID", "{profile}": "PROFILE"}


class World:
    """A checkout copy, a HOME, a worktree and the stubs."""

    def __init__(self, tmp: Path):
        self.checkout = tmp / "checkout"
        (self.checkout / "bin").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "harness", self.checkout / "harness")
        for name in ("lib", "skills"):
            (self.checkout / name).symlink_to(REPO_ROOT / name)
        (self.checkout / "bin" / "lane").write_text(STUB_LANE)
        (self.checkout / "bin" / "lane").chmod(0o755)
        self.home = tmp / "home"
        self.home.mkdir()
        self.data = tmp / "data"
        self.data.mkdir()
        (self.data / "live").write_text(f"{LIVE}\n")
        stubs = tmp / "stub-bin"
        stubs.mkdir()
        for name in ("pi", "claude"):
            (stubs / name).write_text(STUB_HARNESS)
            (stubs / name).chmod(0o755)
        self.tree = tmp / "wt" / "scratch-1"
        self.tree.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items()
               if k not in ("LANE_LEASE", "AGENT_STATE_DIR",
                            "CLAUDE_CONFIG_DIR", "TOOLS_ENV")}
        self.env = dict(env, HOME=str(self.home), STUB_DATA=str(self.data),
                        PATH=f"{stubs}:{os.environ['PATH']}")
        self.state = self.home / ".local" / "state" / "agent-tools"

    def launch(self, launcher: str, *args: str,
               lease: str | None = LIVE) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if lease is not None:
            env["LANE_LEASE"] = lease
        return subprocess.run(
            ["bash", str(self.checkout / "harness" / launcher), *args],
            capture_output=True, text=True, env=env, cwd=self.tree,
            timeout=60)

    def started(self, harness: str) -> list[list[str]]:
        """Each start of the stub harness: its arguments, then its env."""
        runs = sorted(self.data.glob(f"{harness}.*"),
                      key=lambda p: int(p.suffix[1:]))
        return [p.read_text().splitlines() for p in runs]


def after(args: list[str], flag: str) -> str | None:
    return args[args.index(flag) + 1] if flag in args else None


def refusals(tmp: Path, launcher: str, harness: str) -> list[str]:
    """Each refusal exits before the harness starts: no lease, a dead lease, no usable model."""
    failures = []
    world = World(tmp)
    cases = [
        ("no lease", ("w", "some/model", SESSION), None, "lease"),
        ("lease not live", ("w", "some/model", SESSION), "8", "not live"),
        ("missing model", ("w", "", SESSION), LIVE, "model"),
        ("unfilled model", ("w", "{model}", SESSION), LIVE, "model"),
    ]
    for label, args, lease, said in cases:
        result = world.launch(launcher, *args, lease=lease)
        if result.returncode == 0:
            failures.append(f"{label}: the launcher went on")
        elif said not in result.stderr:
            failures.append(f"{label}: the refusal does not say {said!r}: "
                            f"{result.stderr.strip()!r}")
    if world.started(harness):
        failures.append(f"a refused start ran {harness}: "
                        f"{world.started(harness)}")
    return failures


def test_pi_refusals(tmp: Path) -> list[str]:
    return refusals(tmp, "pi-lane.sh", "pi")


def test_claude_refusals(tmp: Path) -> list[str]:
    return refusals(tmp, "claude-lane.sh", "claude")


def test_pi_start_and_resume(tmp: Path) -> list[str]:
    """Pi starts on the profile's model, under the recorded session id, both times."""
    failures = []
    world = World(tmp)
    for label in ("start", "resume"):
        result = world.launch("pi-lane.sh", "scratch-1", "prov/m-1", SESSION)
        if result.returncode != 0:
            return [f"{label}: exited {result.returncode}: {result.stderr}"]
    runs = world.started("pi")
    if len(runs) != 2:
        return [f"pi ran {len(runs)} times"]
    for label, args in zip(("start", "resume"), runs):
        if after(args, "--model") != "prov/m-1":
            failures.append(f"{label}: --model is {after(args, '--model')!r}")
        if after(args, "--session-id") != SESSION:
            failures.append(f"{label}: --session-id is "
                            f"{after(args, '--session-id')!r}")
        if after(args, "--name") != "scratch-1":
            failures.append(f"{label}: --name is {after(args, '--name')!r}")
        rules = after(args, "--append-system-prompt")
        if rules is None or not Path(rules).is_file():
            failures.append(f"{label}: the rules file is {rules!r}")
        skills = [args[i + 1] for i, a in enumerate(args) if a == "--skill"]
        if not skills or not all((Path(s) / "SKILL.md").is_file()
                                 for s in skills):
            failures.append(f"{label}: the skills are {skills}")
        # A Rust lane's only compiler is the builder, reached through this.
        if "rust-iterate" not in {Path(s).name for s in skills}:
            failures.append(f"{label}: rust-iterate is not loaded: {skills}")
        policy = after(args, "--extension")
        if policy is None or Path(policy).name != "policy.ts" \
                or not Path(policy).is_file():
            failures.append(f"{label}: the policy extension is {policy!r}")
    return failures


def test_claude_start_and_resume(tmp: Path) -> list[str]:
    """Claude Code starts in its own config, trusted, and resumes its transcript."""
    failures = []
    world = World(tmp)
    config = world.state / "claude-lane"
    config.mkdir(parents=True)
    (config / ".claude.json").write_text(json.dumps(
        {"keep": 1, "projects": {"/elsewhere": {"x": 1}}}))
    result = world.launch("claude-lane.sh", "scratch-1", "claude-x", SESSION)
    if result.returncode != 0:
        return [f"start: exited {result.returncode}: {result.stderr}"]
    (config / "projects" / "some-dir").mkdir(parents=True)
    (config / "projects" / "some-dir" / f"{DASHED}.jsonl").write_text("{}\n")
    result = world.launch("claude-lane.sh", "scratch-1", "claude-x", SESSION)
    if result.returncode != 0:
        return [f"resume: exited {result.returncode}: {result.stderr}"]
    runs = world.started("claude")
    if len(runs) != 2:
        return [f"claude ran {len(runs)} times"]
    first, second = runs
    if after(first, "--session-id") != DASHED or "--resume" in first:
        failures.append(f"start: not a new session {DASHED}: {first}")
    if after(second, "--resume") != DASHED or "--session-id" in second:
        failures.append(f"resume: did not resume {DASHED}: {second}")
    for label, args in (("start", first), ("resume", second)):
        if after(args, "--model") != "claude-x":
            failures.append(f"{label}: --model is {after(args, '--model')!r}")
        if f"CLAUDE_CONFIG_DIR={config}" not in args:
            failures.append(f"{label}: not in the lanes' own config: {args}")
        # The stub logs a line per line, and the rules are many lines.
        if after(args, "--append-system-prompt") != "# Lane rules":
            failures.append(f"{label}: the rules are not appended")
    state = json.loads((config / ".claude.json").read_text())
    if state.get("projects", {}).get(str(world.tree), {}).get(
            "hasTrustDialogAccepted") is not True:
        failures.append(f"the worktree is not trusted: {state}")
    if state.get("keep") != 1 or "/elsewhere" not in state.get("projects", {}):
        failures.append(f"the trust lost what the state held: {state}")
    for skill in ("swe-updater", "brief", "rust-iterate"):
        if not (config / "skills" / skill / "SKILL.md").is_file():
            failures.append(f"skill {skill} is not in the lanes' config")
    if (world.home / ".claude").exists():
        failures.append("the launcher wrote the person's own ~/.claude")
    return failures


def test_claude_fresh_config(tmp: Path) -> list[str]:
    """A fresh config directory is made, and the tree trusted in it."""
    world = World(tmp)
    result = world.launch("claude-lane.sh", "scratch-1", "claude-x", SESSION)
    if result.returncode != 0:
        return [f"exited {result.returncode}: {result.stderr}"]
    state = json.loads((world.state / "claude-lane" / ".claude.json").read_text())
    if not state["projects"][str(world.tree)]["hasTrustDialogAccepted"]:
        return [f"the worktree is not trusted: {state}"]
    return []


def example_failures(lanes_example: Path, keeper_example: Path,
                     tmp: Path) -> list[str]:
    """What is wrong with a pair of example files, read as `lane` reads them."""
    failures = []
    home = tmp / "home"
    conf = home / ".config" / "agent-tools"
    conf.mkdir(parents=True)
    (conf / "lane-token").write_text("token\n")
    (conf / "lane-token").chmod(0o600)
    saved = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    try:
        cfg = lane.load_config(lanes_example)
        settings = lane_keeper.load_settings(keeper_example)
    except lane.Refusal as exc:
        return [f"an example does not load: {exc}"]
    finally:
        if saved is not None:
            os.environ["HOME"] = saved
    if not cfg.harnesses:
        failures.append("the example names no harness")
    for name, harness in cfg.harnesses.items():
        if "{session}" not in harness.launch:
            failures.append(f"harness {name} does not fill {{session}}")
        words = shlex.split(harness.launch)
        script = words[0]
        if not script.startswith(f"{EXAMPLE_CHECKOUT}/"):
            failures.append(f"harness {name} launches {script}, which is not "
                            f"in the checkout")
            continue
        path = REPO_ROOT / script.removeprefix(f"{EXAMPLE_CHECKOUT}/")
        if not path.is_file() or not os.access(path, os.X_OK):
            failures.append(f"harness {name} launches {script}, which the "
                            "checkout does not have")
            continue
        usage = re.search(rf"^#\s+{re.escape(path.name)} (.*)$",
                          path.read_text(), re.MULTILINE)
        wanted = usage.group(1).split() if usage else None
        given = [USAGE_NAMES.get(w, w) for w in words[1:]]
        if given != wanted:
            failures.append(f"harness {name} passes {words[1:]}, and "
                            f"{path.name} takes {wanted}")
        if "{model}" in harness.launch:
            for profile in cfg.profiles.values():
                if not profile.harness_model:
                    failures.append(f"profile {profile.name} sets no "
                                    "harness_model")
    if settings.pools != cfg.pools:
        failures.append(f"the examples' pools differ: {settings.pools} "
                        f"and {cfg.pools}")
    for name, profile in cfg.profiles.items():
        kept = settings.profiles.get(name)
        if kept is None or (kept.pool, kept.cost) != (profile.pool,
                                                      profile.cost):
            failures.append(f"profile {name} differs between the examples")
    return failures


def test_examples(tmp: Path) -> list[str]:
    """Both examples load, and every launch line names a launcher here, as it takes them."""
    return example_failures(REPO_ROOT / "lanes.toml.example",
                            REPO_ROOT / "lane-keeper.toml.example", tmp)


def test_examples_drift(tmp: Path) -> list[str]:
    """A launch line naming a missing script, or not filling {session}, fails."""
    failures = []
    text = (REPO_ROOT / "lanes.toml.example").read_text()
    drifts = {
        "missing script": text.replace("harness/pi-lane.sh",
                                       "harness/pi-gone.sh"),
        "no session": text.replace(" {model} {session}\"", " {model}\"", 1),
        "old arguments": text.replace("claude-lane.sh {window} {model}",
                                      "claude-lane.sh {window} {profile}"),
    }
    for label, drifted in drifts.items():
        if drifted == text:
            failures.append(f"{label}: the example no longer has the line "
                            "this case changes")
            continue
        case = tmp / label.replace(" ", "-")
        case.mkdir()
        (case / "lanes.toml").write_text(drifted)
        if not example_failures(case / "lanes.toml",
                                REPO_ROOT / "lane-keeper.toml.example", case):
            failures.append(f"{label}: the drifted example passed")
    return failures


CASES = [
    ("pi-refusals", test_pi_refusals),
    ("claude-refusals", test_claude_refusals),
    ("pi-start-and-resume", test_pi_start_and_resume),
    ("claude-start-and-resume", test_claude_start_and_resume),
    ("claude-fresh-config", test_claude_fresh_config),
    ("examples", test_examples),
    ("examples-drift", test_examples_drift),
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
    print(f"PASS {len(CASES)} harness cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Pin that a caller's TASK_TIMEOUT outlasts the manifest (issue #281).

`lib/manifest.py` prints every field, with `TASK_TIMEOUT=''` when timeout is
absent. `bin/remote-task` evals that output, overwriting the caller's value.

The fix saves the caller's value before common.sh (which sources tools.env)
and the tools.env value after it, then applies precedence: caller > manifest >
tools.env > 3600. `timeout = 0` must still reach `timeout(1)` as 0.

These tests run the real `bin/remote-task` with a fake `ssh` on PATH
(`make_project`, `make_fakebin`, `run_remote_task`). The fake ssh records the
final `timeout -k 30 N` value so the test can read N.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REMOTE_TASK = REPO_ROOT / "bin" / "remote-task"
REPO_BIN = REPO_ROOT / "bin"

# Fake transport but real rsync: `host:path` is rewritten into the
# fake remote root so the real rsync operates locally.
REAL_RSYNC_STUB = """#!/bin/sh
set -e
args=""
for a in "$@"; do
  case "$a" in
    --rsync-path=*) continue ;;
    *:*) a="$FAKE_REMOTE_ROOT/${a#*:}" ;;
  esac
  args="$args $a"
done
exec /usr/bin/rsync $args
"""

# Fake ssh that answers the space check, prepares the tree, and records
# the timeout value from the build dispatch command line.
FAKE_SSH = """#!/bin/bash
root="${FAKE_REMOTE_ROOT:?must be set}"
cmdline="$2"
if [[ "$cmdline" == *"BUILDER_SPACE_TREE="*" bash" ]]; then
  script=$(cat)
  case "$script" in
    *bench_fs*)
      printf 'OK %s\\n' "${FAKE_FREE_GB:-100}"
      exit 0
      ;;
  esac
fi
# The tree-lock coprocess: run it for real, so 'held' reaches the caller.
case "$cmdline" in
*"exec 9>"*)
  HOME="$root" bash -c "$cmdline" <&0
  exit $?
  ;;
esac
# The tree-lock guard prefixes a guarded command; answer what follows it.
cmdline=${cmdline#*'exit 76; }; '}
verb="${cmdline%% *}"
case "$verb" in
mkdir)
  d=""
  for a in $cmdline; do
    case "$a" in
      mkdir) ;;
      -*) ;;
      *) d="$a"; break ;;
    esac
  done
  [ -n "$d" ] || { echo "fake ssh: mkdir needs a path" >&2; exit 1; }
  mkdir -p "$root/$d"
  ;;
cat)
  f=""
  for a in $cmdline; do
    case "$a" in
      cat) ;;
      2*) ;;
      ">"*) ;;
      *) f="$a"; break ;;
    esac
  done
  cat "$root/$f" 2>/dev/null || true
  ;;
touch)
  eval "set -- $cmdline"
  shift
  for a in "$@"; do
    mkdir -p "$root/$(dirname "$a")"
    touch "$root/$a"
  done
  ;;
printf)
  body=""
  target=""
  state=verb
  for a in $cmdline; do
    case "$state:$a" in
      verb:printf) state=format ;;
      format:'%s\\n') state=body ;;
      format:*) state=body; body="$a" ;;
      body:'>') state=target ;;
      body:*) body="${a#\\'}"; body="${body%\\'}" ;;
      target:*) target="$a" ;;
    esac
  done
  [ -n "$target" ] || { echo "fake ssh: printf needs a target" >&2; exit 1; }
  mkdir -p "$root/$(dirname "$target")"
  printf '%s\\n' "$body" > "$root/$target"
  ;;
flock)
  cat > /dev/null
  ;;
docker)
  ;;
true)
  ;;
*)
  # The dispatch arrives as `CALLER=<pid> bash -euo pipefail -s` and carries
  # the task under `timeout -k 30 N` in the script on stdin. Extract N and
  # record it; anything else on stdin is consumed.
  if [[ "$cmdline" == CALLER=* ]]; then
    script=$(cat)
    val=$(printf '%s\n' "$script" | grep -m1 -o 'timeout -k 30 [0-9][0-9]*' | awk '{print $NF}')
    [ -n "$val" ] && echo "$val" > "$root/.timeout-recorded"
  else
    cat > /dev/null
  fi
  ;;
esac
"""


def make_project(tmpdir: Path, timeout_field: str = "",
                 tools_env: str = "") -> Path:
    """A git-init'd project with a bench task, so repo_root works.

    `timeout_field` is an extra line in [[task]], e.g. `timeout = 60`.
    `tools_env` is content written to tools.env.
    """
    project = tmpdir / "proj"
    project.mkdir(parents=True)
    task_block = (
        "[[task]]\n"
        'name = "bench"\n'
        'role = "builder"\n'
        'command = "cargo build --workspace"\n'
    )
    if timeout_field:
        task_block += f"{timeout_field}\n"
    (project / "gates.toml").write_text(task_block)
    if tools_env:
        (project / "tools.env").write_text(tools_env)
    else:
        (project / "tools.env").write_text("")
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["add", "-A"],
        ["commit", "-q", "-m", "init"],
    ):
        subprocess.run(["git", *args], cwd=project, check=True,
                       capture_output=True)
    return project.resolve()


def make_fakebin(tmpdir: Path) -> Path:
    """A directory of stand-ins for the transport: a real rsync, a fake ssh."""
    fake = tmpdir / "fakebin"
    fake.mkdir()
    for name, body in (("ssh", FAKE_SSH), ("rsync", REAL_RSYNC_STUB)):
        path = fake / name
        path.write_text(body)
        path.chmod(0o755)
    return fake


def run_remote_task(project: Path, fakebin: Path,
                     remote_root: Path, env: dict) -> subprocess.CompletedProcess:
    """Run the real remote-task against the fake project, hermetically."""
    env = dict(env)
    env.update({
        "PATH": os.pathsep.join([str(fakebin), str(REPO_BIN), "/usr/bin", "/bin"]),
        "HOST_BUILDER": "fakehost",
        "TOOLS_ENV": str(project / "tools.env"),
        "REMOTE_TASK_LOCK": str(project / "build.lock"),
        "HOME": str(project),
        "FAKE_REMOTE_ROOT": str(remote_root),
    })
    return subprocess.run([str(REMOTE_TASK), str(project)],
                          capture_output=True, text=True, env=env)


def extract_timeout(remote_root: Path) -> str:
    """Read the recorded timeout value from the fake ssh's log."""
    record = remote_root / ".timeout-recorded"
    if not record.exists():
        return ""
    content = record.read_text().strip()
    if content.isdigit():
        return content
    parts = content.split()
    for i, p in enumerate(parts):
        if p == "-k" and i + 2 < len(parts):
            return parts[i + 2]
    return ""


def assert_pass(msg: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{msg}: {detail}")


# (caller_env, tools_env, manifest, expected_rc, expected_timeout)
# caller_env: value of TASK_TIMEOUT in caller's env, or None to unset
# tools_env: content written to tools.env, or None for empty
# manifest: timeout line in [[task]], or None for absent
# expected_rc: 0 for success, 2 for validation failure
# expected_timeout: what fake ssh sees, or None if ssh was never called
ROWS = [
    # Caller env wins over manifest and tools.env
    ("7200", None, None, 0, "7200"),
    ("7200", None, "timeout = 60", 0, "7200"),
    # Manifest wins over tools.env and default
    (None, None, "timeout = 60", 0, "60"),
    (None, None, None, 0, "3600"),
    (None, None, "timeout = 0", 0, "0"),
    # Caller wins over tools.env and manifest
    ("7200", "TASK_TIMEOUT=60", "timeout = 30", 0, "7200"),
    # Manifest wins over tools.env
    (None, "TASK_TIMEOUT=60", "timeout = 30", 0, "30"),
    (None, "TASK_TIMEOUT=60", None, 0, "60"),
    # Validation: invalid caller value → exit 2, ssh never called
    ("1 2", None, None, 2, None),
    # Multiline caller value: rejected whole, ssh never called
    ("60\nrm -rf x", None, None, 2, None),
]


def test_table() -> None:
    for caller_env, tools_env, manifest, expected_rc, expected_timeout in ROWS:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            project = make_project(tmp, manifest or "", tools_env or "")
            remote_root = tmp / "remote"
            remote_root.mkdir()
            fakebin = make_fakebin(tmp)

            env = {}
            if caller_env is not None:
                env["TASK_TIMEOUT"] = caller_env

            result = run_remote_task(project, fakebin, remote_root, env)
            assert_pass(f"caller={caller_env!r} tools={tools_env!r} "
                        f"manifest={manifest!r} → rc={expected_rc}",
                        result.returncode == expected_rc,
                        f"stdout={result.stdout!r} stderr={result.stderr!r}")

            if expected_timeout is not None:
                recorded = extract_timeout(remote_root)
                assert_pass(f"timeout={expected_timeout}",
                            recorded == expected_timeout,
                            f"recorded={recorded!r}")
            else:
                assert_pass("fake ssh not called",
                            not (remote_root / ".timeout-recorded").exists(),
                            ".timeout-recorded should not exist")


def main() -> int:
    failures = []
    try:
        test_table()
    except AssertionError as e:
        failures.append(f"test_table: {e}")
    except Exception as e:
        failures.append(f"test_table: {type(e).__name__}: {e}")

    if failures:
        print("\nFAIL:")
        for f in failures:
            print(f" - {f}")
        return 1
    print(f"\nPASS: all {len(ROWS)} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())

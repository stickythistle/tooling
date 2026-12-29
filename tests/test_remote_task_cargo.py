#!/usr/bin/env python3
"""Pin `remote-task -- cargo ARGS...` (issue #390).

A lane compiles on the builder through remote-task rather than its own ssh,
so the pass-through must stay a cargo command: anything else is refused
before the builder is reached, and every argument reaches cargo as one
literal word, never as shell syntax.

The real bin/remote-task runs against a fake ssh that executes the quoted
task block remotely-to-be from a local directory, so the line the builder's
bash would parse is the line that runs, and a fake cargo records its argv.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REMOTE_TASK = REPO_ROOT / "bin" / "remote-task"
REPO_BIN = REPO_ROOT / "bin"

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

# Records its argv NUL-separated, and resolves a lock file the way a real
# build would on the builder.
FAKE_CARGO = """#!/bin/sh
printf '%s\\0' "$@" > "$FAKE_REMOTE_ROOT/.cargo-argv"
echo resolved-remotely > Cargo.lock
"""

FAKE_MIRROR_CHECK = """#!/bin/sh
touch "$FAKE_REMOTE_ROOT/.mirror-called"
"""

FAKE_SSH = """#!/bin/bash
root="${FAKE_REMOTE_ROOT:?must be set}"
cmdline="$2"
printf '%s\\n' "$cmdline" >> "$root/.ssh-log"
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
  # builder-space's /dev/shm probe gets a healthy container; anything
  # else is the database reset.
  if [[ "$cmdline" == *"df -P /dev/shm" ]]; then
    echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'
    echo 'shm 65536 8192 57344 13% /dev/shm'
  else
    touch "$root/.docker-called"
  fi
  ;;
true)
  ;;
*)
  # The dispatch: run the quoted task block for real, from the remote root,
  # so the command line the builder's bash would parse is what runs.
  if [[ "$cmdline" == CALLER=* ]]; then
    script=$(cat)
    task=$(printf '%s\n' "$script" | sed -n "/<<'TASK' &\\$/,/^TASK\\$/p" | sed '1d;$d')
    (cd "$root" && bash -euo pipefail -c "$task")
  else
    cat > /dev/null
  fi
  ;;
esac
"""

MANIFEST = """[[task]]
name = "bench"
role = "builder"
command = "cargo build --workspace"
fetch = ["Cargo.lock"]
[task.database]
container = "ci-pg"
user = "ci"
port = 55432
name-prefix = "proj"
"""

INJECTIONS = ["a;touch PWNED1", "$(touch PWNED2)", "`touch PWNED3`",
              "it's | touch PWNED4", "two\nlines && touch PWNED5", "*", "~"]


def setup(tmp: Path):
    project = tmp / "proj"
    project.mkdir()
    (project / "gates.toml").write_text(MANIFEST)
    (project / "Cargo.lock").write_text("local\n")
    (project / "tools.env").write_text("")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.email=t@example.com", "-c", "user.name=T",
                  "commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=project, check=True,
                       capture_output=True)
    fake = tmp / "fakebin"
    fake.mkdir()
    for name, body in (("ssh", FAKE_SSH), ("rsync", REAL_RSYNC_STUB),
                       ("cargo", FAKE_CARGO),
                       ("task-mirror-check", FAKE_MIRROR_CHECK)):
        (fake / name).write_text(body)
        (fake / name).chmod(0o755)
    remote = tmp / "remote"
    remote.mkdir()
    return project.resolve(), fake, remote


def run(project: Path, fake: Path, remote: Path, *argv: str):
    env = {
        "PATH": os.pathsep.join([str(fake), str(REPO_BIN), "/usr/bin", "/bin"]),
        "HOST_BUILDER": "fakehost",
        "TOOLS_ENV": str(project / "tools.env"),
        "REMOTE_TASK_LOCK": str(project / "build.lock"),
        "HOME": str(project),
        "FAKE_REMOTE_ROOT": str(remote),
    }
    return subprocess.run([str(REMOTE_TASK), str(project), *argv],
                          capture_output=True, text=True, env=env)


def check(msg: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{msg}: {detail}")


def test_non_cargo_command_is_refused_before_the_builder():
    for cmd in (["sh", "-c", "touch PWNED"], ["/usr/bin/cargo", "check"],
                ["env", "cargo", "check"], ["cargo;sh"]):
        with tempfile.TemporaryDirectory() as t:
            project, fake, remote = setup(Path(t))
            r = run(project, fake, remote, "--", *cmd)
            check(f"{cmd!r} exits 2", r.returncode == 2,
                  f"rc={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}")
            check(f"{cmd!r} says why", "only a cargo command" in r.stderr,
                  r.stderr)
            check(f"{cmd!r} never reaches the builder",
                  not (remote / ".ssh-log").exists(),
                  (remote / ".ssh-log").read_text()
                  if (remote / ".ssh-log").exists() else "")


def test_cargo_arguments_reach_cargo_as_literals():
    with tempfile.TemporaryDirectory() as t:
        project, fake, remote = setup(Path(t))
        argv = ["test", "-p", "core", "--lib", "--", *INJECTIONS]
        r = run(project, fake, remote, "--", "cargo", *argv)
        check("run passes", r.returncode == 0,
              f"stdout={r.stdout!r} stderr={r.stderr!r}")
        got = (remote / ".cargo-argv").read_text().split("\0")[:-1]
        check("cargo sees each argument whole", got == argv,
              f"got={got!r} want={argv!r}")
        pwned = sorted(p.name for p in Path(t).rglob("PWNED*"))
        check("no argument ran as shell", not pwned, str(pwned))


def test_cargo_run_keeps_fetch_and_skips_database_and_drift():
    with tempfile.TemporaryDirectory() as t:
        project, fake, remote = setup(Path(t))
        r = run(project, fake, remote, "--", "cargo", "check", "--workspace")
        check("cargo run passes", r.returncode == 0,
              f"stdout={r.stdout!r} stderr={r.stderr!r}")
        check("the builder's Cargo.lock comes back",
              (project / "Cargo.lock").read_text() == "resolved-remotely\n",
              (project / "Cargo.lock").read_text())
        check("no database reset", not (remote / ".docker-called").exists())
        check("no drift report", not (remote / ".mirror-called").exists())
        check("tree lock taken", "exec 9>" in (remote / ".ssh-log").read_text())

    # The same manifest without the pass-through still resets and reports,
    # so the two skips above are the pass-through's doing.
    with tempfile.TemporaryDirectory() as t:
        project, fake, remote = setup(Path(t))
        r = run(project, fake, remote)
        check("recipe run passes", r.returncode == 0,
              f"stdout={r.stdout!r} stderr={r.stderr!r}")
        got = (remote / ".cargo-argv").read_text().split("\0")[:-1]
        check("recipe runs the manifest command", got == ["build", "--workspace"],
              str(got))
        check("recipe resets the database", (remote / ".docker-called").exists())
        check("recipe reports drift", (remote / ".mirror-called").exists())


def main() -> int:
    if not Path("/usr/bin/rsync").exists():
        print("SKIP: no /usr/bin/rsync")
        return 0
    tests = [
        test_non_cargo_command_is_refused_before_the_builder,
        test_cargo_arguments_reach_cargo_as_literals,
        test_cargo_run_keeps_fetch_and_skips_database_and_drift,
    ]
    failures = []
    for t in tests:
        try:
            t()
        except AssertionError as e:
            failures.append(f"{t.__name__}: {e}")
        except Exception as e:
            failures.append(f"{t.__name__}: {type(e).__name__}: {e}")
    if failures:
        print("\nFAIL:")
        for f in failures:
            print(f" - {f}")
        return 1
    print(f"\nPASS: all {len(tests)} tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())

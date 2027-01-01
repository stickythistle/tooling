#!/usr/bin/env python3
"""Pin remote-prune's reporting and its two fences against accidental deletion.

A bench dir is matched to its worktree by `tree_name`, because the worktree is
the only place `git cherry` can ask whether the branch landed. One with no
worktree behind it is left alone, as is the trunk and any name outside the
alphabet `tree_name` emits.

The fake ssh answers the idle threshold rather than calling `stat`, so the
decision is pinned without depending on the local clock.

The dry-run report is what an operator reads before `--prune`, so every label it
prints is pinned against the bench it was given.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REMOTE_PRUNE = REPO_ROOT / "bin" / "remote-prune"

# A cherry tail past a pipe buffer.
BIG_TAIL_BYTES = 256 * 1024
BIG_TAIL_LINE = "-" * 128 + "\n"
BIG_TAIL = BIG_TAIL_LINE * (BIG_TAIL_BYTES // len(BIG_TAIL_LINE))


# ---------------------------------------------------------------------------
# Project setup
# ---------------------------------------------------------------------------


def git(cwd: Path, *args: str, check: bool = True,
        capture: bool = True) -> subprocess.CompletedProcess:
    """A git invocation that defaults to failing the test on error."""
    return subprocess.run(
        ["git", "-C", str(cwd)] + list(args),
        capture_output=capture, text=check or capture, check=check)


def setup_project(tmpdir: Path) -> tuple[Path, Path]:
    """Build a fake project: main repo + bare origin + two worktrees.

    Returns (project, origin). The worktrees represent the two shapes the
    prune cares about: `wt-landed` whose branch is already on main
    (cherry returns empty), and `wt-unlanded` whose branch carries one
    extra commit (cherry returns `+`).
    """
    project = tmpdir / "proj"
    project.mkdir()
    origin = tmpdir / "origin.git"
    origin.mkdir()
    git(origin, "init", "--bare", "--quiet", "--initial-branch=main")
    git(project, "init", "--quiet")
    for k, v in [("user.email", "test@test"), ("user.name", "test")]:
        git(project, "config", k, v)
    # `git init` defaults to `master` on this host; the rest of the
    # tooling assumes main, so rename up front rather than carrying the
    # old name through every assertion.
    git(project, "checkout", "-q", "-b", "main")
    # A manifest the reader accepts: the prune resolves the role from
    # this file via lib/manifest.py.
    (project / "gates.toml").write_text(
        '[[task]]\nname = "bench"\nrole = "builder"\n'
        'command = "echo bench"\n')
    git(project, "remote", "add", "origin", str(origin))
    (project / "README").write_text("seed\n")
    git(project, "add", "README")
    git(project, "commit", "--quiet", "-m", "seed")
    git(project, "push", "--quiet", "origin", "main")

    wt_landed = tmpdir / "wt-landed"
    git(project, "worktree", "add", "--quiet", str(wt_landed), "-b",
        "landed-branch", "main")
    # landed-branch has the same content as main; `git cherry` will be empty.
    git(wt_landed, "push", "--quiet", "origin", "landed-branch")

    wt_unlanded = tmpdir / "wt-unlanded"
    git(project, "worktree", "add", "--quiet", str(wt_unlanded), "-b",
        "unlanded-branch", "main")
    (wt_unlanded / "EXTRA").write_text("work\n")
    git(wt_unlanded, "add", "EXTRA")
    git(wt_unlanded, "commit", "--quiet", "-m", "extra work")
    git(wt_unlanded, "push", "--quiet", "origin", "unlanded-branch")

    # refresh origin/main so the cherry call has a fresh upstream ref
    git(project, "fetch", "--quiet", "origin")
    return project.resolve(), origin.resolve()


def make_fakebin(tmpdir: Path, idle_days: int = 0,
                 idle_bytes: int = 0,
                 landed_bytes: int = 1234567,
                 bench_rc: int = 0,
                 ghost_in_bench: bool = True,
                 extra_bench: tuple = ()) -> Path:
    """A fake ssh answering the bench listing and the size queries.

    `idle_days=0` makes every unlanded tree old by the predicate, so the idle
    path runs without depending on the clock. `landed_bytes` is what the
    bench-info query returns as the size, pinned so a regression that zeroes
    the sum without changing a label is caught. `bench_rc` non-zero exercises
    the unreachable branch.

    The bench-info query (`bash -s -- <name>`) returns `<mtime> <size>`; the
    mtime is `date +%s`, i.e. now, which is strictly after the test branch was
    created, so the fresh-branch signal does not fire. The idle query
    (`bash -s -- <name> <days>`) is the two-arg form.
    """
    fake = tmpdir / "fakebin"
    fake.mkdir()
    bench_lines = ["wt_landed", "wt_unlanded", *extra_bench]
    if ghost_in_bench:
        # A bench dir with no matching worktree behind it. The predicate
        # must classify it as uncertain, never delete it.
        bench_lines.append("ghost_tree")
    bench_block = "\n".join(f'echo "{l}"' for l in bench_lines) + "\n"
    # The incremental-check heredoc returns idle_bytes when the script's
    # [ -d ] test would have passed and the age threshold is met; with
    # idle_days=0, the script's age check is always true, so the [ -d ]
    # test alone decides. We force the "yes, drop it" path here.
    inc_block = (
        'cat > /dev/null\n'
        f'echo "{idle_bytes}"\n'
        'exit 0\n'
    )
    script = f"""#!/bin/bash
HOST=$1; shift
CMD="$*"
case "$HOST" in
  fakehost)
    if [[ "$CMD" == "ls -1 \\$HOME/bench"* ]]; then
{bench_block}      exit {bench_rc}
    elif [[ "$CMD" == flock*".reap.lock"* ]]; then
      cat
    elif [ "$1" = "bash" ] && [ "$2" = "-s" ]; then
      shift 3
      if [ "$#" -eq 1 ]; then
        # bench-info query: one arg (the dir name). mtime defaults to now
        # (newer than the branch's creation, so the fresh-branch signal
        # does not fire); the test can pin an old mtime via
        # FAKE_BENCH_MTIME to exercise that signal instead.
        echo "${{FAKE_BENCH_MTIME:-$(date +%s)}} {landed_bytes}"
      else
        # idle query: two args (dir name, days).
{inc_block}      fi
    fi
    ;;
esac
"""
    p = fake / "ssh"
    p.write_text(script)
    p.chmod(0o755)
    return fake


def install_cherry_git(fakebin: Path) -> None:
    """Put a fake git in `fakebin`: the real git, with `cherry` answered
    from a file.

    The verdict `git cherry` gives, and how long it takes to give it, is
    what this suite varies; every other git call is forwarded, so the
    worktrees, the fetch and the reflog still answer for themselves.
    """
    script = f"""#!/bin/bash
for arg in "$@"; do
  if [ "$arg" = "cherry" ]; then
    cat "${{FAKE_CHERRY_FILE}}"
    exit "${{FAKE_CHERRY_RC:-0}}"
  fi
done
exec "{shutil.which('git')}" "$@"
"""
    (fakebin / "git").write_text(script)
    (fakebin / "git").chmod(0o755)


def make_cherry_fake(tmpdir: Path, bench_names: tuple) -> Path:
    """A fake ssh listing only the named bench dirs, and a fake git.

    The ssh answers the bench-info query with an mtime of now (so the
    fresh-branch signal stays quiet) and the idle query with a size, so
    a tree that reads as carrying work lands in the idle block.
    """
    fake = tmpdir / "cherrybin"
    fake.mkdir()
    block = "\n".join(f'echo "{n}"' for n in bench_names) + "\n"
    script = f"""#!/bin/bash
HOST=$1; shift
CMD="$*"
case "$HOST" in
  fakehost)
    if [[ "$CMD" == "ls -1 \\$HOME/bench"* ]]; then
{block}    elif [[ "$CMD" == flock*".reap.lock"* ]]; then
      cat
    elif [ "$1" = "bash" ] && [ "$2" = "-s" ]; then
      shift 3
      if [ "$#" -eq 1 ]; then
        echo "$(date +%s) 99999"
      else
        cat > /dev/null
        echo "4096"
      fi
    fi
    ;;
esac
"""
    (fake / "ssh").write_text(script)
    (fake / "ssh").chmod(0o755)
    install_cherry_git(fake)
    return fake


def cherry_landed_source() -> str:
    """The `cherry_landed` function, read out of the script.

    The file-size case runs the function on its own, so the text under
    test has to be the script's own.
    """
    lines = REMOTE_PRUNE.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.startswith("cherry_landed()"):
            for j in range(i + 1, len(lines)):
                if lines[j] == "}":
                    return "\n".join(lines[i:j + 1]) + "\n"
    raise ValueError("cherry_landed not found in bin/remote-prune")


def run_cherry_landed(tmpdir: Path, cherry_file: Path, cherry_rc: int,
                      worktree: Path, fakebin: Path,
                      file_limit_kb: int = 0) -> subprocess.CompletedProcess:
    """Run the script's own `cherry_landed` against a stubbed cherry.

    The function is run on its own because a file-size limit belongs to
    the whole process: under it, a match that has to write a file
    cannot. `file_limit_kb` puts the limit on the subprocess, in the
    1 KiB blocks `ulimit -f` counts.
    """
    func = tmpdir / "cherry_landed.sh"
    func.write_text(cherry_landed_source())
    limit = "ulimit -f %d; " % file_limit_kb if file_limit_kb else ""
    env = {
        "PATH": os.pathsep.join([str(fakebin), "/usr/bin", "/bin"]),
        "FAKE_CHERRY_FILE": str(cherry_file),
        "FAKE_CHERRY_RC": str(cherry_rc),
    }
    return subprocess.run(
        ["bash", "-c",
         limit + 'set -euo pipefail; set +e; . "$1"; cherry_landed "$2"',
         "_", str(func), str(worktree)],
        capture_output=True, text=True, env=env)


def make_bench_fake(tmpdir: Path, bench_names: tuple,
                    mtime_expr: str, size: int = 777) -> Path:
    """A fake ssh that lists exactly `bench_names` and answers the
    bench-info query with a caller-chosen mtime. `mtime_expr` is a shell
    word (e.g. `$(date +%s)` or a literal) so a test can pin the bench
    dir's mtime relative to a branch's creation. The idle query answers
    non-zero so no incremental dir is ever proposed.
    """
    fake = tmpdir / "benchfake"
    fake.mkdir()
    block = "\n".join(f'echo "{n}"' for n in bench_names) + "\n"
    script = f"""#!/bin/bash
HOST=$1; shift
CMD="$*"
case "$HOST" in
  fakehost)
    if [[ "$CMD" == "ls -1 \\$HOME/bench"* ]]; then
{block}    elif [[ "$CMD" == flock*".reap.lock"* ]]; then
      cat
    elif [ "$1" = "bash" ] && [ "$2" = "-s" ]; then
      shift 3
      if [ "$#" -eq 1 ]; then
        echo "{mtime_expr} {size}"
      else
        cat > /dev/null
        exit 1
      fi
    fi
    ;;
esac
"""
    (fake / "ssh").write_text(script)
    (fake / "ssh").chmod(0o755)
    return fake


def add_fresh_branch_worktree(project: Path, tmpdir: Path,
                              dirname: str, dirty: bool) -> Path:
    """A worktree on a fresh branch cut from main, with no commits ahead.

    `dirname` is in the alphabet tree_name emits, so the bench dir a
    builder would make for it is named exactly `dirname`. `dirty` leaves
    uncommitted edits in the tree.
    """
    wt = tmpdir / dirname
    git(project, "worktree", "add", "--quiet", str(wt), "-b",
        dirname + "_branch", "main")
    if dirty:
        (wt / "WIP").write_text("mid-implementation\n")
    return wt.resolve()


def write_lane_final(state_root: Path, worktree: Path,
                     sha: str) -> None:
    """Plant the lane-final record so `lane-settled` reads the tree as
    settled at `sha`. A settled, clean tree is the shape where the
    fresh-branch signal is the only thing that keeps its bench dir."""
    h = hashlib.sha256(str(worktree).encode()).hexdigest()
    target = state_root / "lane-final" / h
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"sha={sha}\nlast_edit_at={time.strftime('%Y-%m-%dT%H:%M:%SZ')}\n")


def run_prune(project: Path, fakebin: Path, *args: str,
              env_extra: dict | None = None,
              cwd: Path | None = None,
              with_path: bool = True) -> subprocess.CompletedProcess:
    """Invoke the real remote-prune against a hermetic environment.

    `with_path` names the checkout on the command line; without it the
    tool has to find the checkout itself, as a timer does.
    """
    env_file = project / "tools.env"
    env_file.write_text("")
    env = {
        "PATH": os.pathsep.join([str(fakebin), "/usr/bin", "/bin"]),
        "HOST_BUILDER": "fakehost",
        "TOOLS_ENV": str(env_file),
        "HOME": str(project.parent),
    }
    if env_extra:
        env.update(env_extra)
    argv = [str(REMOTE_PRUNE), *args]
    if with_path:
        argv.append(str(project))
    return subprocess.run(argv, capture_output=True, text=True, env=env,
                          cwd=cwd)


# ---------------------------------------------------------------------------
# Assertions
# ---------------------------------------------------------------------------


def fail(failures: list, msg: str, detail: str = "") -> None:
    failures.append(f"{msg}: {detail}" if detail else msg)


def assert_in(label: str, needle: str, haystack: str,
              failures: list) -> None:
    if needle not in haystack:
        fail(failures, label, f"{needle!r} not in {haystack!r}")


def assert_not_in(label: str, needle: str, haystack: str,
                  failures: list) -> None:
    if needle in haystack:
        fail(failures, label, f"{needle!r} should not appear in {haystack!r}")


def report_block(out: str, header: str) -> str:
    """The names under a report header, up to the next header."""
    if header not in out:
        return ""
    return out.split(header)[-1].split("==>")[0]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_dry_run_partitions_bench(failures: list) -> None:
    """A bench of landed, unlanded and ghost dirs is reported by shape.

    Each shape gets its own block and size line. Pinning the numbers catches a
    sum that silently drops a candidate or counts one twice.
    """
    with tempfile.TemporaryDirectory() as t:
        project, _ = setup_project(Path(t))
        # idle_days=0 makes every unlanded tree qualify as idle.
        # The fake returns 99999 for `du -sb <dir>` and 4096 for the
        # incremental check; both are echoed back in the report's byte
        # line, so the assertions pin real numbers, not just labels.
        fakebin = make_fakebin(Path(t), idle_days=0, idle_bytes=4096,
                               landed_bytes=99999)
        r = run_prune(project, fakebin, env_extra={
            "REMOTE_PRUNE_IDLE_DAYS": "0",
        })

        if r.returncode != 0:
            fail(failures, "dry run exit code", f"got {r.returncode}, stderr={r.stderr!r}")
        out = r.stdout

        assert_in("dry run banner", "==> dry run: fakehost", out, failures)
        assert_in("landed block header", "landed, safe to remove", out, failures)
        assert_in("landed name", "wt_landed", out, failures)
        # The fake returns 99999 from `du -sb`. Pin the raw byte count so
        # a regression that zeroes the sum without changing the labels
        # still fails.
        assert_in("landed byte sum",
                  "reclaimable from landed: 99999", out, failures)

        assert_in("uncertain block header", "left alone, no local worktree", out, failures)
        assert_in("ghost name", "ghost_tree", out, failures)

        assert_in("idle block header", "idle >= 0d, incremental cache droppable", out, failures)
        assert_in("idle name", "wt_unlanded", out, failures)
        assert_in("idle byte sum",
                  "reclaimable from incremental: 4096", out, failures)

        # The dangerous word -- the only thing that tells the reader this
        # run did not delete anything.
        assert_in("no deletion in dry run", "dry run", out, failures)
        # The "would go" wording for the report is what they look at to
        # decide whether to re-run with --prune.
        assert_in("re-run hint",
                  "re-run with --prune", out, failures)


def test_prune_acquires_lock_and_names_targets(failures: list) -> None:
    """`--prune` acquires the same lock every `remote-task` run holds.

    The remote lock is the only thing that stops two agents on two
    machines from deleting each other's build. Pin that the script
    reaches for it, then names each dir it is about to remove, in the
    same flocked session.

    We can't introspect the heredoc that flew across ssh in the test
    environment without the fake recording it. The fake here records
    the heredoc verbatim, and the assertion is on its contents.
    """
    with tempfile.TemporaryDirectory() as t:
        project, _ = setup_project(Path(t))
        # A separate fake that captures the prune heredoc to a file we
        # can read back, plus the full ssh argv so we can pin the lock
        # command (the lock is in argv, the body of the heredoc runs
        # *under* it).
        fake = Path(t) / "fakebin"
        fake.mkdir()
        log_file = Path(t) / "prune-heredoc.txt"
        argv_file = Path(t) / "prune-argv.txt"
        script = f"""#!/bin/bash
echo "$*" > "{argv_file}"
HOST=$1; shift
CMD="$*"
case "$HOST" in
  fakehost)
    if [[ "$CMD" == "ls -1 \\$HOME/bench"* ]]; then
      echo "wt_landed"
      echo "ghost_tree"
    elif [[ "$CMD" == flock*".reap.lock"* ]]; then
      cat > "{log_file}"
    elif [ "$1" = "bash" ] && [ "$2" = "-s" ]; then
      shift 3
      if [ "$#" -eq 1 ]; then
        # bench-info query: mtime now, size 9999.
        echo "$(date +%s) 9999"
      else
        cat > /dev/null
        echo "0"
      fi
    fi
    ;;
esac
"""
        (fake / "ssh").write_text(script)
        (fake / "ssh").chmod(0o755)

        r = run_prune(project, fake, "--prune")
        if r.returncode != 0:
            fail(failures, "prune exit code",
                 f"got {r.returncode}, stderr={r.stderr!r}")

        assert_in("lock acquired", "acquiring $HOME/bench/.reap.lock", r.stdout, failures)

        if not log_file.exists():
            fail(failures, "prune heredoc never reached the fake ssh",
                 f"stdout={r.stdout!r}")
            return
        body = log_file.read_text()
        # Only the landed branch's tree should be in the rm list. Ghost
        # is left alone -- this is the dangerous half, and a regression
        # that lets "uncertain" through would silently delete an unknown
        # bench dir.
        assert_in("prune names landed tree", "wt_landed", body, failures)
        assert_not_in("prune does not name ghost",
                      "ghost_tree", body, failures)
        # The lock lives in the wrapping ssh argv, not the heredoc body
        # -- the heredoc is the script that runs under the lock. Pin
        # both halves so a regression that removes either one is caught.
        if argv_file.exists():
            argv = argv_file.read_text()
            assert_in("prune ssh argv is flocked",
                      "flock", argv, failures)


def test_dry_run_does_not_acquire_lock(failures: list) -> None:
    """A dry run must not call flock -- only `--prune` ever deletes files.

    A reader who runs the tool without --prune and sees the lock
    acquired in the log has no way to tell whether something was
    deleted. Pin the absence so the dry-run-vs-prune boundary is
    observable, not just implied by the absence of `rm -rf`.
    """
    with tempfile.TemporaryDirectory() as t:
        project, _ = setup_project(Path(t))
        # The fake ssh records every flock invocation to a file; reading
        # it back shows whether the dry run reached the lock.
        fake = Path(t) / "fakebin"
        fake.mkdir()
        flock_hits = Path(t) / "flock-hits.txt"
        flock_hits.write_text("")
        script = f"""#!/bin/bash
HOST=$1; shift
CMD="$*"
case "$HOST" in
  fakehost)
    if [[ "$CMD" == "ls -1 \\$HOME/bench"* ]]; then
      echo "wt_landed"
    elif [[ "$CMD" == "du -sb "* ]]; then
      echo "1"
    elif [[ "$CMD" == flock*".reap.lock"* ]]; then
      echo "FLOCK_INVOKED" >> "{flock_hits}"
    elif [ "$1" = "bash" ] && [ "$2" = "-s" ]; then
      cat > /dev/null
      exit 1
    fi
    ;;
esac
"""
        (fake / "ssh").write_text(script)
        (fake / "ssh").chmod(0o755)

        r = run_prune(project, fake)
        if r.returncode != 0:
            fail(failures, "dry-run exit code",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        body = flock_hits.read_text().strip()
        if body:
            fail(failures, "dry run acquired flock",
                 f"flock was invoked: {body!r}")
        assert_in("dry run banner", "==> dry run", r.stdout, failures)


def test_unreachable_host_reports_exit_3(failures: list) -> None:
    """An ssh failure must surface as exit 3, not exit 0 with empty bench.

    gate-verify reports exit 3 on its own line so it cannot be read as a
    pass. A tool that fails to measure and exits 0 is a worse bug than
    one that refuses to run -- the operator trusts a green run, and a
    wrong "nothing to do" is the dangerous lie the exit-3 convention
    exists to keep off the green list.
    """
    with tempfile.TemporaryDirectory() as t:
        project, _ = setup_project(Path(t))
        fakebin = make_fakebin(Path(t), bench_rc=7)
        r = run_prune(project, fakebin)
        if r.returncode != 3:
            fail(failures, "ssh failure exit code",
                 f"want 3, got {r.returncode}, stderr={r.stderr!r}")
        assert_in("ssh failure named", "cannot reach fakehost", r.stderr, failures)
        assert_in("ssh exit code named", "exit 7", r.stderr, failures)


def test_empty_bench_reports_nothing_to_do(failures: list) -> None:
    """A builder with no bench dirs exits 0 with a named "nothing" line."""
    with tempfile.TemporaryDirectory() as t:
        project, _ = setup_project(Path(t))
        # bench_rc=0 but bench_lines=[]
        fake = Path(t) / "fakebin"
        fake.mkdir()
        (fake / "ssh").write_text(
            '#!/bin/bash\nHOST=$1; shift\n[[ "$1" == "ls -1 \\$HOME/bench"* ]]\n'
        )
        (fake / "ssh").chmod(0o755)
        r = run_prune(project, fake)
        if r.returncode != 0:
            fail(failures, "empty bench exit code",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_in("empty bench named",
                  "nothing to prune", r.stdout, failures)


def test_fresh_incremental_is_not_dropped(failures: list) -> None:
    """A worktree whose incremental dir was touched recently stays alone.

    A fresh mtime means a build is still running, and dropping the
    incremental cache underneath it is the race the lock is supposed to
    stop -- but the predicate itself must not propose it. The fake ssh
    returns exit 1 (no idle dir) for the incremental check, simulating
    the "touched today" answer.
    """
    with tempfile.TemporaryDirectory() as t:
        project, _ = setup_project(Path(t))
        # idle_bytes=4096 but with rc=1, the script won't pick it up.
        fake = Path(t) / "fakebin"
        fake.mkdir()
        script = """#!/bin/bash
HOST=$1; shift
CMD="$*"
case "$HOST" in
  fakehost)
    if [[ "$CMD" == "ls -1 \\$HOME/bench"* ]]; then
      echo "wt_unlanded"
    elif [[ "$CMD" == "du -sb "* ]]; then
      echo "1"
    elif [ "$1" = "bash" ] && [ "$2" = "-s" ]; then
      cat > /dev/null
      exit 1
    fi
    ;;
esac
"""
        (fake / "ssh").write_text(script)
        (fake / "ssh").chmod(0o755)

        r = run_prune(project, fake)
        if r.returncode != 0:
            fail(failures, "fresh-incremental exit code",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        # The unlanded tree's incremental dir is fresh: nothing should
        # appear under the idle block. The landed/uncertain blocks may
        # be empty too -- wt_unlanded is the only dir -- so the report
        # should say so explicitly.
        assert_in("no idle block when nothing qualifies",
                  "nothing to prune", r.stdout, failures)
        assert_not_in("unlanded tree not under idle",
                      "idle >=", r.stdout, failures)


def test_trunk_checkout_is_not_landed(failures: list) -> None:
    """The trunk checkout answers `git cherry origin/main HEAD` trivially --
    every commit on main is on main -- so it reads as landed. Its bench dir is
    the warmest cache on the builder, and removing it on every run turns each
    trunk build cold. "Landed" means a branch whose work reached the trunk,
    which the trunk is not."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        # The primary worktree's own bench dir, as a builder that has ever run
        # remote-task from the main checkout would carry.
        fake = make_fakebin(tmp, extra_bench=(project.name,))
        r = run_prune(project, fake)
        if r.returncode != 0:
            fail(failures, "trunk dry run exit", f"got {r.returncode}, {r.stderr!r}")
        landed = r.stdout.split("landed, safe to remove")[-1].split("==>")[0]
        if project.name in landed:
            fail(failures, "trunk listed as landed",
                 f"{project.name!r} is in the removable list: {landed!r}")
        assert_in("trunk named as held back", "trunk checkout", r.stdout, failures)


def test_hostile_bench_name_is_refused(failures: list) -> None:
    """Bench names are interpolated into remote command strings and this tool
    runs `rm -rf`. The listing comes from the builder's filesystem, so a
    directory nobody here created would otherwise decide what that string
    says. tree_name only ever emits [A-Za-z0-9._-]; anything else is refused
    rather than measured or deleted."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        hostile = "evil; touch /tmp/pwned"
        fake = make_fakebin(tmp, extra_bench=(hostile,))
        r = run_prune(project, fake)
        if r.returncode != 0:
            fail(failures, "hostile name exit", f"got {r.returncode}, {r.stderr!r}")
        landed = r.stdout.split("landed, safe to remove")[-1].split("==>")[0] \
            if "landed, safe to remove" in r.stdout else ""
        if "evil" in landed:
            fail(failures, "hostile name reached the removable list", landed)
        assert_in("hostile name refused by name",
                  "not one this tooling produces", r.stdout, failures)



def test_fresh_branch_dirty_keeps_bench(failures: list) -> None:
    """The issue's bug: a fresh branch with uncommitted edits and no commits
    ahead of main reads "landed" from `git cherry`, and its bench dir went in
    the `landed` set and was removed whole. A dirty tree carries work, so the
    dir must stay under `--prune`.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        add_fresh_branch_worktree(project, tmp, "wt_fresh", dirty=True)
        fake = make_bench_fake(tmp, ("wt_fresh",), "$(date +%s)")
        r = run_prune(project, fake, "--prune")
        if r.returncode != 0:
            fail(failures, "fresh-dirty exit", f"got {r.returncode} {r.stderr!r}")
        # It is carried, not landed.
        assert_in("fresh-dirty named carrying",
                  "carrying unlanded work", r.stdout, failures)
        assert_in("fresh-dirty name under carrying", "wt_fresh", r.stdout, failures)
        landed = r.stdout.split("landed, safe to remove")[-1].split("==>")[0]             if "landed, safe to remove" in r.stdout else ""
        assert_not_in("fresh-dirty not in landed list",
                      "wt_fresh", landed, failures)
        # --prune must not list it for rm either: the only rm list is the
        # landed one, and it is empty here.
        assert_not_in("fresh-dirty not rm'd",
                      "rm -rf $wt_fresh", r.stdout, failures)


def test_fresh_branch_clean_and_settled_keeps_bench(failures: list) -> None:
    """The other half of the bug with the dirty-tree signal removed: a clean,
    settled fresh branch still carries no commits, and the bench dir's mtime
    predates the branch. The fresh-branch signal is the only one left to keep
    it.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        wt = add_fresh_branch_worktree(project, tmp, "wt_freshc", dirty=False)
        # Settle the tree so the lane-held and dirty signals are both false:
        # the fresh-branch signal is the only thing left to keep the dir.
        state = tmp / "state"
        state.mkdir()
        tip = git(wt, "rev-parse", "HEAD").stdout.strip()
        write_lane_final(state, wt, tip)
        # mtime pinned to the epoch: strictly older than the branch created
        # seconds ago, so the bench dir predates the branch.
        fake = make_bench_fake(tmp, ("wt_freshc",), "1")
        r = run_prune(project, fake, env_extra={"AGENT_STATE_DIR": str(state)})
        if r.returncode != 0:
            fail(failures, "fresh-clean exit", f"got {r.returncode} {r.stderr!r}")
        assert_in("fresh-clean named carrying",
                  "carrying unlanded work", r.stdout, failures)
        assert_in("fresh-clean name under carrying", "wt_freshc", r.stdout, failures)


def test_fresh_branch_dirty_and_new_bench_keeps_bench(failures: list) -> None:
    """Signal isolation: the bench dir's mtime postdates the branch (so the
    fresh-branch signal is false) and a live lane holds the tree (so the
    lane-held signal is true).
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        wt = add_fresh_branch_worktree(project, tmp, "wt_livelane", dirty=True)
        state = tmp / "state"
        state.mkdir()
        # A live pid (the test's own) in the lane-active marker: lane-settled
        # reports the tree as held and exits 1.
        import hashlib
        h = hashlib.sha256(str(wt).encode()).hexdigest()
        act = state / "lane-active" / h
        act.parent.mkdir(parents=True, exist_ok=True)
        act.write_text(str(os.getpid()) + "\n")
        fake = make_bench_fake(tmp, ("wt_livelane",), "$(date +%s)")
        r = run_prune(project, fake, env_extra={"AGENT_STATE_DIR": str(state)})
        if r.returncode != 0:
            fail(failures, "live-lane exit", f"got {r.returncode} {r.stderr!r}")
        assert_in("live-lane named carrying",
                  "carrying unlanded work", r.stdout, failures)
        assert_in("live-lane name under carrying", "wt_livelane", r.stdout, failures)


def test_merged_clean_branch_still_lands(failures: list) -> None:
    """The counter-case that must not be over-corrected: a clean, settled
    branch whose commits are on main and whose bench dir's mtime postdates
    the branch. All three carry-work signals are false, so the dir still
    goes in the `landed` set.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        wt = add_fresh_branch_worktree(project, tmp, "wt_merged", dirty=False)
        state = tmp / "state"
        state.mkdir()
        tip = git(wt, "rev-parse", "HEAD").stdout.strip()
        write_lane_final(state, wt, tip)
        # mtime now: newer than the branch's creation, so the fresh-branch
        # signal is false.
        fake = make_bench_fake(tmp, ("wt_merged",), "$(date +%s)")
        r = run_prune(project, fake, "--prune",
                      env_extra={"AGENT_STATE_DIR": str(state)})
        if r.returncode != 0:
            fail(failures, "merged exit", f"got {r.returncode} {r.stderr!r}")
        assert_in("merged named landed", "landed, safe to remove", r.stdout, failures)
        landed = r.stdout.split("landed, safe to remove")[-1].split("==>")[0]
        assert_in("merged name under landed", "wt_merged", landed, failures)
        if "carrying unlanded work" in r.stdout:
            carrying = r.stdout.split("carrying unlanded work")[-1].split("==>")[0]
            assert_not_in("merged not under carrying",
                          "wt_merged", carrying, failures)


def test_prune_tree_with_the_issue_arguments(failures: list) -> None:
    """The landing path run by hand: `--prune --tree NAME PATH` (#292).

    This is the manual cleanup a lane needs when its own finish could
    not prune, and it has to work as it stands, with the options and
    the worktree the issue named.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        fake = make_fakebin(tmp)
        r = run_prune(project, fake, "--prune", "--tree", "wt_landed",
                      env_extra={"BUILDER_LANES": ""})
        if r.returncode != 0:
            fail(failures, "issue-arguments exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_in("issue-arguments prunes", 'rm -rf "$HOME/bench/wt_landed"',
                  r.stdout, failures)
        assert_in("issue-arguments prunes the prove copy",
                  'rm -rf "$HOME/bench/wt_landed_prove"', r.stdout, failures)
        assert_in("issue-arguments finishes", "==> done", r.stdout, failures)


def test_option_shaped_argument_is_refused(failures: list) -> None:
    """An unknown option is refused with its name (#292)."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        fake = make_fakebin(tmp)
        r = run_prune(project, fake, "--prune", "--tree", "wt_landed",
                      "--bogus", env_extra={"BUILDER_LANES": ""})
        if r.returncode == 0:
            fail(failures, "unknown option was accepted", r.stdout)
        assert_in("unknown option is named", "unknown option: --bogus",
                  r.stderr, failures)
        assert_not_in("no cd error leaks through", "cd: --", r.stderr,
                      failures)


def test_dash_dash_precedes_a_dash_leading_path(failures: list) -> None:
    """`--` ends the options, so a worktree named `-proj` is a path.

    repo_root's `cd` reads `--` before its directory; without it the
    path reads as an option cluster and the run dies before it prunes.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        dash = tmp / "-proj"
        project.rename(dash)
        fake = make_fakebin(tmp)
        r = run_prune(dash, fake, "--prune", "--tree", "proj", "--",
                      "-proj", env_extra={"BUILDER_LANES": ""}, cwd=tmp)
        if r.returncode != 0:
            fail(failures, "dash-leading path exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_in("dash-leading path prunes", 'rm -rf "$HOME/bench/proj"',
                  r.stdout, failures)


def make_real_fake(tmpdir: Path, remote_root: Path,
                   flock_rc: int = 0,
                   argv_log: Path | None = None,
                   ssh_rc: int = 0) -> Path:
    """A fake ssh that runs every command for real against `remote_root`.

    Single-argument ssh calls (the bench listing, `test -d`, the flocked
    prune) run through `bash -c`; multi-argument calls (`bash -s -- name`)
    run directly. Both get HOME pointed at the fake remote root, so the
    heredoc scripts the prune sends execute against real files.
    `flock_rc` non-zero makes the reap lock refuse, for the deadline path.
    `argv_log` records every command the tool sent, so a test can show
    which remote commands a mode did and did not run.
    `ssh_rc` non-zero makes every call fail, for an unreachable builder.
    """
    fake = tmpdir / "realbin"
    fake.mkdir()
    log = "" if argv_log is None else \
        f'printf \'%s\\n\' "$*" >> "{argv_log}"\n'
    script = f"""#!/bin/bash
HOST="$1"; shift
{log}if [ "{ssh_rc}" -ne 0 ]; then
  exit {ssh_rc}
fi
case "$1" in
  flock*)
    if [ "{flock_rc}" -ne 0 ]; then
      exit {flock_rc}
    fi
    ;;
esac
if [ "$#" -eq 1 ]; then
  HOME="{remote_root}" bash -c "$1"
else
  HOME="{remote_root}" "$@"
fi
"""
    (fake / "ssh").write_text(script)
    (fake / "ssh").chmod(0o755)
    return fake


def test_prune_leaves_a_tree_a_slot_holds(failures: list) -> None:
    """A tree named in a slot record is a build in flight: it stays.

    The prune takes the reap lock, never a bench slot, and deletes only
    what no slot holds, without waiting for the build to finish.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        (bench / "wt_landed").mkdir()
        (bench / ".slot.0.tree").write_text("wt_landed\n")
        fake = make_real_fake(tmp, remote_root)
        r = run_prune(project, fake, "--prune",
                      env_extra={"REMOTE_ROOT": str(remote_root)})
        if r.returncode != 0:
            fail(failures, "held-tree exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the held tree is named",
                  "left alone: a bench slot holds wt_landed", r.stdout,
                  failures)
        if not (bench / "wt_landed").exists():
            fail(failures, "the held tree was removed",
                 f"stdout={r.stdout!r}")


def test_prune_tree_path_leaves_a_tree_a_slot_holds(failures: list) -> None:
    """The landing path skips a held tree too; its `_prove` copy names a
    different tree and still goes."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        (bench / "wt_landed").mkdir()
        (bench / "wt_landed_prove").mkdir()
        (bench / ".slot.0.tree").write_text("wt_landed\n")
        fake = make_real_fake(tmp, remote_root)
        r = run_prune(project, fake, "--prune", "--tree", "wt_landed",
                      env_extra={"BUILDER_LANES": "",
                                 "REMOTE_ROOT": str(remote_root)})
        if r.returncode != 0:
            fail(failures, "held-tree landing exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the held tree is named on the landing path",
                  "left alone: a bench slot holds wt_landed", r.stdout,
                  failures)
        if not (bench / "wt_landed").exists():
            fail(failures, "the landing path removed a held tree",
                 f"stdout={r.stdout!r}")
        if (bench / "wt_landed_prove").exists():
            fail(failures, "the prove copy was kept without a slot",
                 f"stdout={r.stdout!r}")


def test_prune_reports_a_reap_lock_it_cannot_take(failures: list) -> None:
    """A busy reap lock is reported and the trees stay.

    The old prune queued behind the build lock with no deadline; the
    deadline is what stops a `lane finish` waiting hours for a slot.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        (bench / "wt_landed").mkdir()
        fake = make_real_fake(tmp, remote_root, flock_rc=75)
        r = run_prune(project, fake, "--prune",
                      env_extra={"REMOTE_ROOT": str(remote_root)})
        if r.returncode != 4:
            fail(failures, "busy reap lock exit",
                 f"want 4, got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the busy reap lock is named",
                  "could not take the reap lock", r.stderr, failures)
        if not (bench / "wt_landed").exists():
            fail(failures, "a refused prune still removed the tree",
                 f"stdout={r.stdout!r} stderr={r.stderr!r}")


def plant_slot_records(bench: Path, held: str) -> None:
    """The held tree's record early in glob order, then 64 KiB of padding.

    With a pipe through printf, the padding is what makes the failure
    deterministic: grep matches the held name early and printf dies of
    SIGPIPE writing the rest, and pipefail turns the match into a reap.
    """
    (bench / ".slot.1.tree").write_text(held + "\n")
    # The drift suite's fixture comment says why the padding is sized
    # past a pipe buffer.
    padding = "p" * 7000
    for i in range(300):
        (bench / f".slot.{100 + i}.tree").write_text(padding + "\n")


def test_prune_tree_path_many_records_keeps_the_held_tree(failures: list) -> None:
    """The landing path keeps a held tree with 64 KiB of records after it."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        (bench / "wt_landed").mkdir()
        (bench / "wt_landed_prove").mkdir()
        plant_slot_records(bench, "wt_landed")
        fake = make_real_fake(tmp, remote_root)
        r = run_prune(project, fake, "--prune", "--tree", "wt_landed",
                      env_extra={"BUILDER_LANES": "",
                                 "REMOTE_ROOT": str(remote_root)})
        if r.returncode != 0:
            fail(failures, "many-records landing exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if not (bench / "wt_landed").exists():
            fail(failures, "the landing path reaped a held tree",
                 f"stdout={r.stdout!r}")
        assert_in("the held tree is named",
                  "left alone: a bench slot holds wt_landed", r.stdout,
                  failures)
        if (bench / "wt_landed_prove").exists():
            fail(failures, "the unheld prove copy stayed",
                 f"stdout={r.stdout!r}")


def _second_worktree(project: Path, tmp: Path, dirname: str,
                     extra: bool) -> Path:
    """A sibling worktree: landed when `extra` is false, carrying when true."""
    wt = tmp / dirname
    git(project, "worktree", "add", "--quiet", str(wt), "-b",
        dirname + "_branch", "main")
    if extra:
        (wt / "EXTRA").write_text("work\n")
        git(wt, "add", "EXTRA")
        git(wt, "commit", "--quiet", "-m", "extra work")
    return wt


def test_prune_landed_many_records_keeps_the_held_tree(failures: list) -> None:
    """The landed loop keeps a held tree with 64 KiB of records after it,
    and still removes the unheld one."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        _second_worktree(project, tmp, "wt_landed2", extra=False)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        (bench / "wt_landed").mkdir()
        (bench / "wt_landed2").mkdir()
        plant_slot_records(bench, "wt_landed")
        fake = make_real_fake(tmp, remote_root)
        r = run_prune(project, fake, "--prune",
                      env_extra={"REMOTE_ROOT": str(remote_root)})
        if r.returncode != 0:
            fail(failures, "many-records landed exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if not (bench / "wt_landed").exists():
            fail(failures, "a held landed tree was removed",
                 f"stdout={r.stdout!r}")
        assert_in("the held tree is named",
                  "left alone: a bench slot holds wt_landed", r.stdout,
                  failures)
        if (bench / "wt_landed2").exists():
            fail(failures, "the unheld landed tree stayed",
                 f"stdout={r.stdout!r}")


def test_prune_idle_many_records_keeps_the_held_tree(failures: list) -> None:
    """The idle loop keeps a held tree's incremental cache with 64 KiB of
    records after it, and still drops the unheld one."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        _second_worktree(project, tmp, "wt_unlanded2", extra=True)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        for name in ("wt_unlanded", "wt_unlanded2"):
            (bench / name / "target" / "debug" / "incremental").mkdir(
                parents=True)
        plant_slot_records(bench, "wt_unlanded")
        fake = make_real_fake(tmp, remote_root)
        r = run_prune(project, fake, "--prune",
                      env_extra={"REMOTE_ROOT": str(remote_root),
                                 "REMOTE_PRUNE_IDLE_DAYS": "0"})
        if r.returncode != 0:
            fail(failures, "many-records idle exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if not (bench / "wt_unlanded" / "target" / "debug"
                / "incremental").exists():
            fail(failures, "a held tree's incremental cache was dropped",
                 f"stdout={r.stdout!r}")
        assert_in("the held tree is named",
                  "left alone: a bench slot holds wt_unlanded", r.stdout,
                  failures)
        if (bench / "wt_unlanded2" / "target" / "debug"
                / "incremental").exists():
            fail(failures, "the unheld tree's incremental cache stayed",
                 f"stdout={r.stdout!r}")


def test_cherry_landed_reads_a_big_cherry(failures: list) -> None:
    """A `+` line followed by a long tail still reads as carrying work.

    `git cherry` prints a line per commit, and a long branch prints more
    than a pipe buffer. The verdict is pinned against six cherry
    outputs: empty, only `-` lines, one `+` line, a `+` line first with
    a long tail after it, a long tail with the `+` line last, and a
    cherry that cannot be read.

    The verdict is read off the report: a landed tree is in the "landed,
    safe to remove" block, a tree carrying work is in the idle block
    (only its incremental cache is a candidate there), and a tree whose
    cherry could not be read is in the "no local worktree" block.
    """
    rows = [
        ("an empty cherry", "", 0, "landed"),
        ("only minus lines", "-a\n-b\n-c\n", 0, "landed"),
        ("one plus line", "+a\n", 0, "carrying"),
        ("a plus line first, then a big tail", "+a\n" + BIG_TAIL, 0,
         "carrying"),
        ("a big tail, then the plus line", BIG_TAIL + "+a\n", 0, "carrying"),
        ("a cherry that cannot be read", "+a\n", 7, "unknown"),
    ]
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        wt = add_fresh_branch_worktree(project, tmp, "wt-big", dirty=False)
        # Clean and settled, so the cherry is the only signal left: the
        # tree reaches the landed block when the cherry says landed.
        state = tmp / "state"
        state.mkdir()
        tip = git(wt, "rev-parse", "HEAD").stdout.strip()
        write_lane_final(state, wt, tip)
        fake = make_cherry_fake(tmp, ("wt_big",))
        for label, content, rc, expected in rows:
            cherry = tmp / ("cherry-%s.txt" % label.replace(" ", "-"))
            cherry.write_text(content)
            r = run_prune(project, fake, env_extra={
                "AGENT_STATE_DIR": str(state),
                "REMOTE_PRUNE_IDLE_DAYS": "0",
                "FAKE_CHERRY_FILE": str(cherry),
                "FAKE_CHERRY_RC": str(rc),
            })
            if r.returncode != 0:
                fail(failures, f"{label}: exit code",
                     f"got {r.returncode}, stderr={r.stderr!r}")
                continue
            out = r.stdout
            landed = report_block(out, "landed, safe to remove")
            idle = report_block(out, "idle >=")
            unknown = report_block(out, "left alone, no local worktree")
            if expected == "landed":
                if "wt_big" not in landed:
                    fail(failures, f"{label}: reads as landed",
                         f"not in the landed block: {out!r}")
            elif expected == "carrying":
                if "wt_big" not in idle:
                    fail(failures, f"{label}: reads as carrying work",
                         f"not in the idle block: {out!r}")
                if "wt_big" in landed:
                    fail(failures, f"{label}: reads as landed",
                         f"in the landed block: {out!r}")
            else:
                if "wt_big" not in unknown:
                    fail(failures, f"{label}: reads as cannot tell",
                         f"not in the unknown block: {out!r}")


def test_cherry_landed_under_a_file_limit(failures: list) -> None:
    """The verdict is independent of a file the match has to write.

    A here-string is written to a temp file before the match runs, so a
    file-size limit turns it into a failure that reads as "no + line",
    which means landed. The function is run on its own under
    `ulimit -f 64`, against the `+`-first big cherry: it has to answer
    1, carrying work.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        wt = add_fresh_branch_worktree(project, tmp, "wt-big", dirty=False)
        fakebin = tmp / "cherrybin"
        fakebin.mkdir()
        install_cherry_git(fakebin)
        cherry = tmp / "cherry-big.txt"
        cherry.write_text("+a\n" + BIG_TAIL)
        r = run_cherry_landed(tmp, cherry, 0, wt, fakebin, file_limit_kb=64)
        if r.returncode != 1:
            fail(failures, "cherry verdict under a file limit",
                 f"want 1, got {r.returncode}, stderr={r.stderr!r}")


def test_prune_keeps_a_bench_dir_whose_cherry_carries_work(failures: list) -> None:
    """What the verdict decides: a branch carrying work keeps its bench dir.

    The dry run says which way the cherry read. This says what the prune
    does about it: a bench dir whose branch still carries work survives
    `--prune`, and the same tree with an empty cherry goes.
    """
    big = BIG_TAIL
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, _ = setup_project(tmp)
        wt = add_fresh_branch_worktree(project, tmp, "wt-big", dirty=False)
        state = tmp / "state"
        state.mkdir()
        tip = git(wt, "rev-parse", "HEAD").stdout.strip()
        write_lane_final(state, wt, tip)
        remote_root = tmp / "remote"
        bench = remote_root / "bench"
        bench.mkdir(parents=True)
        (bench / "wt_big").mkdir()
        fake = make_real_fake(tmp, remote_root)
        install_cherry_git(fake)
        cherry = tmp / "cherry-big.txt"
        cherry.write_text("+a\n" + big)
        env = {
            "AGENT_STATE_DIR": str(state),
            "REMOTE_ROOT": str(remote_root),
            "FAKE_CHERRY_FILE": str(cherry),
            "FAKE_CHERRY_RC": "0",
        }
        r = run_prune(project, fake, "--prune", env_extra=env)
        if r.returncode != 0:
            fail(failures, "carrying-work prune exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if not (bench / "wt_big").exists():
            fail(failures, "a branch carrying work lost its bench dir",
                 f"stdout={r.stdout!r}")
        # The counter-case: the same tree with an empty cherry does go,
        # so the tree above survived because of the cherry, not because
        # the prune cannot delete this shape.
        cherry.write_text("")
        r = run_prune(project, fake, "--prune", env_extra=env)
        if r.returncode != 0:
            fail(failures, "landed prune exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if (bench / "wt_big").exists():
            fail(failures, "a landed tree kept its bench dir",
                 f"stdout={r.stdout!r}")


# ---------------------------------------------------------------------------
# The database container
# ---------------------------------------------------------------------------


def key(name: str) -> str:
    """A run key's digest, as a hypatia template carries it."""
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def make_db_world(tmp: Path, dbs: list, live: list | None,
                  in_use: tuple = (),
                  argv_log: Path | None = None,
                  ssh_rc: int = 0) -> tuple:
    """A bench task with a database, a fake `docker` answering as psql,
    and a fake keeper listing `live` worktrees (None: no answer).

    Returns (project, fakebin, env, pg directory, bench).
    """
    project, _ = setup_project(tmp)
    (project / "gates.toml").write_text(
        '[[task]]\nname = "bench"\nrole = "builder"\n'
        'command = "echo bench"\n'
        '[task.database]\ncontainer = "ci-pg"\nuser = "ci"\n'
        'port = "5432"\nname-prefix = "proj"\n')
    remote_root = tmp / "remote"
    bench = remote_root / "bench"
    bench.mkdir(parents=True)
    fake = make_real_fake(tmp, remote_root, argv_log=argv_log, ssh_rc=ssh_rc)
    pg = tmp / "pg"
    pg.mkdir()
    (pg / "dbs").write_text("".join(f"{d}\n" for d in dbs))
    (pg / "in_use").write_text("".join(f"{d}\n" for d in in_use))
    (pg / "log").write_text("")
    (fake / "docker").write_text(f"""#!/bin/bash
# docker exec -i <container> psql ... -c SQL [-c SQL]
pg={pg}
[ "$3" = ci-pg ] || {{ echo "no container $3" >&2; exit 1; }}
while [ $# -gt 0 ]; do
  if [ "$1" = -c ]; then
    sql=$2; shift 2
    echo "$sql" >>"$pg/log"
    case "$sql" in
      SELECT*) cat "$pg/dbs" ;;
      ALTER*) ;;
      DROP*)
        name=${{sql#*\\"}}; name=${{name%\\"*}}
        grep -Fxq -- "$name" "$pg/in_use" && exit 1
        grep -Fxv -- "$name" "$pg/dbs" >"$pg/dbs.new"
        mv "$pg/dbs.new" "$pg/dbs"
        ;;
    esac
  else
    shift
  fi
done
""")
    (fake / "docker").chmod(0o755)
    if live is None:
        lane = "#!/bin/sh\necho 'the keeper did not answer' >&2\nexit 1\n"
    else:
        rows = "".join(f"{i + 1}\tidle\t{w}\n" for i, w in enumerate(live))
        lane = (f"#!/bin/sh\n[ \"$1\" = check ] && [ $# -eq 1 ] || exit 2\n"
                f"printf '%s' '{rows}'\n")
    (fake / "lane").write_text(lane)
    (fake / "lane").chmod(0o755)
    env = {"REMOTE_ROOT": str(remote_root), "BUILDER_LANES": ""}
    return project, fake, env, pg, bench


def remaining(pg: Path) -> set:
    return set((pg / "dbs").read_text().split())


LEFTOVERS = ["proj_wt_gone", "proj_wt_gone_prove", "explain_wt_gone",
             f"hypatia_tpl_{key('proj_wt_gone')}_00ff00ff00ff00ff",
             "praxis_test_4242_1766000000_7",
             "_hypatia_test_0123456789abcdef0123456789abcdef"]
LIVE_DBS = ["proj_wt_live", "proj_wt_live_prove", "explain_wt_live",
            "hypatia_wt_live",
            f"hypatia_tpl_{key('proj_wt_live')}_00ff00ff00ff00ff"]
SYSTEM_DBS = ["postgres", "template0", "template1", "ci"]


def test_db_sweep_keeps_a_live_lease_and_drops_the_leftovers(
        failures: list) -> None:
    """The live lease's base, prove copy, explain database and template
    stay; a gone lane's and the test runs' leftovers go."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(
            tmp, SYSTEM_DBS + LIVE_DBS + LEFTOVERS,
            live=["/home/x/wt/wt-live"])
        r = run_prune(project, fake, "--prune", env_extra=env)
        if r.returncode != 0:
            fail(failures, "db sweep exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        left = remaining(pg)
        for name in LIVE_DBS + SYSTEM_DBS:
            if name not in left:
                fail(failures, f"db sweep dropped {name}, which is held",
                     r.stdout)
        for name in LEFTOVERS:
            if name in left:
                fail(failures, f"db sweep kept the leftover {name}",
                     r.stdout)
        log = (pg / "log").read_text()
        assert_in("a leftover template is unmarked before its drop",
                  f'ALTER DATABASE "{LEFTOVERS[3]}" IS_TEMPLATE false', log,
                  failures)
        assert_not_in("no drop is forced", "FORCE", log, failures)


def test_db_sweep_drops_nothing_without_the_keeper(failures: list) -> None:
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=None)
        r = run_prune(project, fake, "--prune", env_extra=env)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "db sweep dropped without the keeper", r.stdout)
        assert_in("the missing keeper is named",
                  "the keeper did not list the live leases", r.stderr,
                  failures)


def test_db_sweep_waits_for_free_slots_and_tree_locks(failures: list) -> None:
    """A build in a slot may own any test database: nothing goes. A run
    holding a tree's lock keeps that tree's base, lease or not."""
    import fcntl
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, bench = make_db_world(tmp, LEFTOVERS,
                                                      live=[])
        with open(bench / ".slot.0", "w") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            r = run_prune(project, fake, "--prune", env_extra=env)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "db sweep dropped while a slot was held",
                 r.stdout)
        assert_in("the held slot is named", "a build holds a bench slot",
                  r.stdout, failures)
        with open(bench / ".tree-wt_gone.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            r = run_prune(project, fake, "--prune", env_extra=env)
        left = remaining(pg)
        for name in ("proj_wt_gone", "proj_wt_gone_prove", "explain_wt_gone",
                     LEFTOVERS[3]):
            if name not in left:
                fail(failures, f"db sweep dropped {name} while its tree's "
                               "lock was held", r.stdout)
        if "praxis_test_4242_1766000000_7" in left:
            fail(failures, "db sweep kept a test database with the slots "
                           "free", r.stdout)


def test_db_sweep_leaves_a_database_in_use(failures: list) -> None:
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        busy = "praxis_test_4242_1766000000_7"
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[],
                                                  in_use=(busy,))
        r = run_prune(project, fake, "--prune", env_extra=env)
        if r.returncode != 0 or busy not in remaining(pg):
            fail(failures, "db sweep forced a database in use",
                 f"rc={r.returncode} {r.stdout!r}")
        assert_in("the database in use is named",
                  f"left alone: {busy} is in use", r.stdout, failures)


def test_db_dry_run_drops_nothing(failures: list) -> None:
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[])
        r = run_prune(project, fake, env_extra=env)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "a db dry run dropped", r.stdout)
        assert_in("the dry run lists a leftover", "would drop proj_wt_gone",
                  r.stdout, failures)


def test_db_tree_path_drops_the_finished_trees_bases(failures: list) -> None:
    """`lane finish` prunes while the lease is live and the keeper is
    down: the tree's bases and templates go, other databases stay."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        own = ["proj_wt_done", "proj_wt_done_prove",
               f"hypatia_tpl_{key('proj_wt_done')}_00ff00ff00ff00ff"]
        others = ["proj_wt_other", "praxis_test_4242_1766000000_7",
                  f"hypatia_tpl_{key('proj_wt_other')}_00ff00ff00ff00ff"]
        project, fake, env, pg, _ = make_db_world(
            tmp, SYSTEM_DBS + own + others, live=None)
        r = run_prune(project, fake, "--prune", "--tree", "wt_done",
                      env_extra=env)
        if r.returncode != 0:
            fail(failures, "db tree path exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        left = remaining(pg)
        if left & set(own):
            fail(failures, f"the tree path kept {sorted(left & set(own))}",
                 r.stdout)
        if set(others + SYSTEM_DBS) - left:
            fail(failures, "the tree path dropped another tree's database",
                 r.stdout)


def test_db_only_sweep_drops_the_leftovers_and_touches_no_bench(
        failures: list) -> None:
    """The database-only sweep drops the leftovers and touches no bench
    directory: it measures and removes databases only.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        argv_log = tmp / "ssh-argv.txt"
        project, fake, env, pg, bench = make_db_world(
            tmp, SYSTEM_DBS + LEFTOVERS, live=[], argv_log=argv_log)
        # A bench dir the sweep has to leave alone.
        (bench / "wt_landed").mkdir()
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env)
        if r.returncode != 0:
            fail(failures, "db-only sweep exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        left = remaining(pg)
        for name in LEFTOVERS:
            if name in left:
                fail(failures, f"the db-only sweep kept the leftover {name}",
                     r.stdout)
        for name in SYSTEM_DBS:
            if name not in left:
                fail(failures, f"the db-only sweep dropped {name}", r.stdout)
        if not (bench / "wt_landed").exists():
            fail(failures, "the db-only sweep removed a bench dir",
                 r.stdout)
        # The commands the tool sent: no bench listing, no reap lock and
        # no removal of a tree.
        commands = argv_log.read_text() if argv_log.exists() else ""
        if not commands:
            fail(failures, "the db-only sweep sent no command", r.stdout)
        assert_not_in("no bench listing", "ls -1", commands, failures)
        assert_not_in("no reap lock", ".reap.lock", commands, failures)
        assert_not_in("no bench removal", "rm -rf", commands, failures)


def test_db_only_sweep_drops_nothing_without_the_keeper(failures: list) -> None:
    """A host that cannot reach the keeper drops nothing, and the run says
    so: the unit has to show a sweep that could not happen."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=None)
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env)
        if r.returncode != 3:
            fail(failures, "the keeper-less sweep exit",
                 f"want 3, got {r.returncode}, stderr={r.stderr!r}")
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "the db-only sweep dropped without the keeper",
                 r.stdout)
        assert_in("the missing keeper is named",
                  "the keeper did not list the live leases", r.stderr,
                  failures)


def test_db_only_sweep_drops_nothing_while_a_slot_is_held(
        failures: list) -> None:
    """A build in a slot may own any test database: nothing goes."""
    import fcntl
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, bench = make_db_world(tmp, LEFTOVERS,
                                                      live=[])
        with open(bench / ".slot.0", "w") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            r = run_prune(project, fake, "--prune", "--databases",
                          env_extra=env)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "the db-only sweep dropped while a slot was held",
                 r.stdout)
        assert_in("the held slot is named", "a build holds a bench slot",
                  r.stdout, failures)


def test_db_only_sweep_takes_the_checkout_from_the_environment(
        failures: list) -> None:
    """The timer names the checkout in the environment: a unit file cannot
    carry the operator's path."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[])
        env["REMOTE_PRUNE_REPO"] = str(project)
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env,
                      with_path=False)
        if r.returncode != 0:
            fail(failures, "the environment checkout exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if remaining(pg) != set():
            fail(failures, "the sweep from the environment kept the "
                           "leftovers", r.stdout)


def test_db_only_sweep_without_a_checkout_refuses(failures: list) -> None:
    """No checkout means no container to sweep: the tool says so and drops
    nothing."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[])
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env,
                      with_path=False)
        if r.returncode == 0:
            fail(failures, "the sweep without a checkout went on", r.stdout)
        assert_in("the missing checkout is named", "REMOTE_PRUNE_REPO",
                  r.stderr, failures)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "the sweep without a checkout dropped", r.stdout)


def test_db_only_sweep_refuses_a_bad_checkout_in_the_environment(
        failures: list) -> None:
    """A REMOTE_PRUNE_REPO that names no checkout is refused.

    The fallback would be the directory the run happens in, which is
    nobody's checkout to sweep.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[])
        env["REMOTE_PRUNE_REPO"] = str(tmp / "no-checkout")
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env,
                      with_path=False, cwd=project)
        if r.returncode != 2:
            fail(failures, "the bad checkout exit",
                 f"want 2, got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the bad checkout is named", "REMOTE_PRUNE_REPO", r.stderr,
                  failures)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "the refused sweep dropped", r.stdout)


def test_db_only_sweep_needs_no_fetch(failures: list) -> None:
    """The database pass asks no branch about anything, so it needs no
    forge: a timer cannot ask the forge for credentials every half hour.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[])
        # The forge is out of reach: a fetch would fail the run.
        git(project, "remote", "set-url", "origin", str(tmp / "no-origin"))
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env)
        if r.returncode != 0:
            fail(failures, "the fetchless sweep exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        if remaining(pg) != set():
            fail(failures, "the fetchless sweep kept the leftovers",
                 r.stdout)


def test_db_only_sweep_reports_a_failed_pass(failures: list) -> None:
    """A database pass that failed exits 3, so the unit shows failed."""
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[],
                                                  ssh_rc=255)
        r = run_prune(project, fake, "--prune", "--databases", env_extra=env)
        if r.returncode != 3:
            fail(failures, "the failed sweep exit",
                 f"want 3, got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the failed sweep is named", "were not pruned", r.stderr,
                  failures)
        if remaining(pg) != set(LEFTOVERS):
            fail(failures, "the failed sweep dropped", r.stdout)


def test_db_only_sweep_names_no_container_on_the_task(
        failures: list) -> None:
    """A task with no database container: `--databases` says so and exits
    3, so the unit shows a sweep that did not happen. Without `--databases`
    the same task prunes the bench and exits 0.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        # setup_project's own gates.toml: a task with no database.
        project, _ = setup_project(tmp)
        fakebin = make_fakebin(tmp)
        r = run_prune(project, fakebin, "--prune", "--all-lanes",
                      "--databases", env_extra={"BUILDER_LANES": ""})
        if r.returncode != 3:
            fail(failures, "the no-container sweep exit",
                 f"want 3, got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the missing container is named",
                  "the task names no database container; no database is "
                  "dropped", r.stderr, failures)
        r = run_prune(project, fakebin, "--prune", "--all-lanes",
                      env_extra={"BUILDER_LANES": ""})
        if r.returncode != 0:
            fail(failures, "the same task without --databases exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_not_in("no container complaint without --databases",
                      "names no database container", r.stderr, failures)


def test_db_only_sweep_with_unset_lanes_prunes_the_default_builder(
        failures: list) -> None:
    """`--all-lanes` with no BUILDER_LANES set falls back to the default
    builder.

    The variable is unset on a host whose environment file names no
    lanes, and that host has one builder.
    """
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        project, fake, env, pg, _ = make_db_world(tmp, LEFTOVERS, live=[])
        env.pop("BUILDER_LANES", None)
        r = run_prune(project, fake, "--prune", "--all-lanes", "--databases",
                      env_extra=env)
        if r.returncode != 0:
            fail(failures, "the unset lanes exit",
                 f"got {r.returncode}, stderr={r.stderr!r}")
        assert_in("the default builder is named",
                  "no BUILDER_LANES configured", r.stdout, failures)
        if remaining(pg) != set():
            fail(failures, "the unset lanes sweep kept the leftovers",
                 r.stdout)


def main() -> int:
    failures: list = []
    test_dry_run_partitions_bench(failures)
    test_prune_acquires_lock_and_names_targets(failures)
    test_dry_run_does_not_acquire_lock(failures)
    test_unreachable_host_reports_exit_3(failures)
    test_empty_bench_reports_nothing_to_do(failures)
    test_fresh_incremental_is_not_dropped(failures)
    test_trunk_checkout_is_not_landed(failures)
    test_hostile_bench_name_is_refused(failures)
    test_fresh_branch_dirty_keeps_bench(failures)
    test_fresh_branch_clean_and_settled_keeps_bench(failures)
    test_fresh_branch_dirty_and_new_bench_keeps_bench(failures)
    test_merged_clean_branch_still_lands(failures)
    test_prune_tree_with_the_issue_arguments(failures)
    test_option_shaped_argument_is_refused(failures)
    test_dash_dash_precedes_a_dash_leading_path(failures)
    test_prune_leaves_a_tree_a_slot_holds(failures)
    test_prune_tree_path_leaves_a_tree_a_slot_holds(failures)
    test_prune_reports_a_reap_lock_it_cannot_take(failures)
    test_prune_tree_path_many_records_keeps_the_held_tree(failures)
    test_prune_landed_many_records_keeps_the_held_tree(failures)
    test_prune_idle_many_records_keeps_the_held_tree(failures)
    test_cherry_landed_reads_a_big_cherry(failures)
    test_cherry_landed_under_a_file_limit(failures)
    test_prune_keeps_a_bench_dir_whose_cherry_carries_work(failures)
    test_db_sweep_keeps_a_live_lease_and_drops_the_leftovers(failures)
    test_db_sweep_drops_nothing_without_the_keeper(failures)
    test_db_sweep_waits_for_free_slots_and_tree_locks(failures)
    test_db_sweep_leaves_a_database_in_use(failures)
    test_db_dry_run_drops_nothing(failures)
    test_db_tree_path_drops_the_finished_trees_bases(failures)
    test_db_only_sweep_drops_the_leftovers_and_touches_no_bench(failures)
    test_db_only_sweep_drops_nothing_without_the_keeper(failures)
    test_db_only_sweep_drops_nothing_while_a_slot_is_held(failures)
    test_db_only_sweep_takes_the_checkout_from_the_environment(failures)
    test_db_only_sweep_without_a_checkout_refuses(failures)
    test_db_only_sweep_refuses_a_bad_checkout_in_the_environment(failures)
    test_db_only_sweep_needs_no_fetch(failures)
    test_db_only_sweep_reports_a_failed_pass(failures)
    test_db_only_sweep_names_no_container_on_the_task(failures)
    test_db_only_sweep_with_unset_lanes_prunes_the_default_builder(failures)

    if failures:
        print("FAIL:")
        for f in failures:
            print(" -", f)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
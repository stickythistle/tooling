#!/usr/bin/env python3
"""Pin pr-ready's verdict on the three cases the issue separates.

A check that ran and failed has steps with conclusions, and a log. A
check that never started has zero steps and no log. The two are
different answers about the branch: the first refuses the promotion
because CI produced evidence against it; the second promotes because
CI produced no evidence at all, and an annotation tells the reviewer
what they are getting. Lumping them together is the defect this test
guards against.

The third case -- genuine failure mixed with never-started checks --
is the one most likely to be wrong, because the obvious code path
that "promotes under no evidence" will also promote under a real
failure that simply happens to share the run. The fixture isolates
each shape, and the test asserts the verdict on each in isolation,
so a regression on one case cannot be hidden by another.

A repository that runs no workflows reports no checks for every head,
which is the shape a head that never reached GitHub reports too. The
pushed head tells the two apart: a no-CI repository promotes a clean,
pushed head and refuses every other one.

No network. A stub `gh` answers every subcommand pr-ready invokes,
reading from fixtures on disk so the canned JSON is the kind a real
`gh` actually prints and not something this test only ever feeds
itself. A stub `find_prose.py` emits `$STUB_DATA/find_prose.json`, or `[]`
when a scenario sets none.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PR_READY = REPO_ROOT / "bin" / "pr-ready"
FIXTURES = REPO_ROOT / "tests" / "fixtures"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from roles_fixture import roles_file  # noqa: E402


def make_repo(tmpdir: Path) -> tuple[Path, str, str]:
    """Initialise a git repo with one commit on `issue-28`. Returns
    (worktree, branch, oid) so the test can build a pr_view fixture
    whose HEAD OID matches what `git rev-parse` will return."""
    tmpdir.mkdir(parents=True, exist_ok=True)
    repo = tmpdir / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "issue-28", str(repo)],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name",
                    "Test"], check=True)
    (repo / "README").write_text("test\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("ci\n")
    (repo / ".github" / "workflows" / "lint.yml").write_text("lint\n")
    subprocess.run(["git", "-C", str(repo), "add", "README", ".github"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"],
                   check=True)
    oid = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         check=True, capture_output=True, text=True).stdout.strip()
    # The base the PR is compared against: the tracking ref the tools
    # read, so a checkout of this repository carries one.
    subprocess.run(["git", "-C", str(repo), "update-ref",
                    "refs/remotes/origin/main", oid], check=True)
    return repo, "issue-28", oid


def write_stub_gh(bin_dir: Path, data_dir: Path) -> None:
    """Write a stub `gh` that answers the subcommands pr-ready invokes,
    reading each response from $data_dir so the test sets the canned
    JSON on disk rather than in a here-string the script only sees once.

    Every invocation is logged to data_dir/gh.log so a test can read
    back what pr-ready actually asked for. pr-ready treats `gh pr
    checks` exit non-zero as "no checks reported"; the stub exits 0.

    `pr view` is called with --jq to flatten the JSON into a TSV the
    caller reads into separate variables; the stub pipes the canned
    JSON through the same jq expression so the test sees what
    pr-ready actually sees.
    """
    body = (
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$STUB_DATA/gh.log\"\n"
        "case \"$1\" in\n"
        "  repo)\n"
        "    # A scenario can ask the repository view to fail, so the\n"
        "    # script is expected to refuse rather than post.\n"
        "    if [ -e \"$STUB_DATA/gh_repo_view_fail\" ]; then\n"
        "      echo \"gh: could not view the repository (simulated)\" >&2\n"
        "      exit 1\n"
        "    fi\n"
        "    echo \"${STUB_REPO_SLUG:-example-org/tooling}\"\n"
        "    ;;\n"
        "  pr)\n"
        "    case \"$2\" in\n"
        "      view)\n"
        "        # args: pr view <PR> --json FIELDS --jq EXPR\n"
        "        json=() jq_expr=\"\"\n"
        "        prev=\"\"\n"
        "        for arg in \"$@\"; do\n"
        "          case \"$prev\" in\n"
        "            --json) json=(\"$arg\") ;;\n"
        "            --jq)   jq_expr=\"$arg\" ;;\n"
        "          esac\n"
        "          prev=\"$arg\"\n"
        "        done\n"
        "        # A scenario can ask the body fetch to fail by creating\n"
        "        # $STUB_DATA/gh_body_fetch_fail: pr-ready is then expected\n"
        "        # to refuse with a named failure rather than read an empty\n"
        "        # body as a pass.\n"
        "        for f in \"${json[@]}\"; do\n"
        "          if [ \"$f\" = \"body\" ] && [ -e \"$STUB_DATA/gh_body_fetch_fail\" ]; then\n"
        "            echo \"gh: could not fetch PR body (simulated)\" >&2\n"
        "            exit 1\n"
        "          fi\n"
        "        done\n"
        "        if [ -n \"$jq_expr\" ]; then\n"
        "          cat \"$STUB_DATA/pr_view.json\" | jq -r \"$jq_expr\"\n"
        "        else\n"
        "          cat \"$STUB_DATA/pr_view.json\"\n"
        "        fi\n"
        "        ;;\n"
        "      checks)\n"
        "        cat \"$STUB_DATA/pr_checks.json\"\n"
        "        ;;\n"
        "      comment)\n"
        "        # args: pr comment <PR> --body-file <PATH>\n"
        "        prev=\"\" body=\"\"\n"
        "        for arg in \"$@\"; do\n"
        "          [ \"$prev\" = \"--body-file\" ] && body=\"$arg\"\n"
        "          prev=\"$arg\"\n"
        "        done\n"
        "        if [ -n \"$body\" ]; then\n"
        "          cp \"$body\" \"$STUB_DATA/comment_body.txt\"\n"
        "        fi\n"
        "        ;;\n"
        "      ready)\n"
        "        echo \"$3\" > \"$STUB_DATA/ready_called\"\n"
        "        ;;\n"
        "    esac\n"
        "    ;;\n"
        "  run)\n"
        "    # args: run view <RUN_ID> --json jobs\n"
        "    cat \"$STUB_DATA/run_$3.json\" 2>/dev/null || echo '{\"jobs\":[]}'\n"
        "    ;;\n"
        "  api)\n"
        "    # The login this run would act as; a scenario can name one\n"
        "    # the binding does not implement with.\n"
        "    if [ \"$2\" = user ]; then\n"
        "      echo \"${STUB_LOGIN:-implementer-login}\"\n"
        "      exit 0\n"
        "    fi\n"
        "    # args: api repos/{owner}/{repo}/git/ref/heads/NAME --jq .object.sha\n"
        "    # The live base tip comes from $STUB_DATA/base_ref_tip; the\n"
        "    # PR's baseRefOid stands in when no file says otherwise, as\n"
        "    # a scenario whose snapshot is current would see.\n"
        "    case \" $* \" in *\"git/ref/heads/\"*)\n"
        "      if [ -e \"$STUB_DATA/base_ref_tip\" ]; then\n"
        "        cat \"$STUB_DATA/base_ref_tip\"\n"
        "      else\n"
        "        jq -r '.baseRefOid // \" \"' \"$STUB_DATA/pr_view.json\"\n"
        "      fi\n"
        "      ;;\n"
        "    *\"actions/jobs/\"*)\n"
        "    # args: api repos/{owner}/{repo}/actions/jobs/ID --jq EXPR\n"
        "    # The job's own state comes from $STUB_DATA/job_ID.json; a\n"
        "    # missing file is a job the stub cannot fetch, which pr-ready\n"
        "    # must read as running, not as stale.\n"
        "    job_id=\"${2##*/}\"\n"
        "    if [ ! -e \"$STUB_DATA/job_$job_id.json\" ]; then\n"
        "      echo \"gh: could not fetch job $job_id (simulated)\" >&2\n"
        "      exit 1\n"
        "    fi\n"
        "    jq_expr=\"\"\n"
        "    prev=\"\"\n"
        "    for arg in \"$@\"; do\n"
        "      case \"$prev\" in\n"
        "        --jq) jq_expr=\"$arg\" ;;\n"
        "      esac\n"
        "      prev=\"$arg\"\n"
        "    done\n"
        "    if [ -n \"$jq_expr\" ]; then\n"
        "      jq -r \"$jq_expr\" \"$STUB_DATA/job_$job_id.json\"\n"
        "    else\n"
        "      cat \"$STUB_DATA/job_$job_id.json\"\n"
        "    fi\n"
        "    ;;\n"
        "    *\"/pulls?\"*)\n"
        "    # The open pull requests the ADR check reads. A scenario can\n"
        "    # ask the listing to fail by creating\n"
        "    # $STUB_DATA/gh_open_prs_fail: the check is then expected to\n"
        "    # refuse, not to read the failure as no open pull requests.\n"
        "    if [ -e \"$STUB_DATA/gh_open_prs_fail\" ]; then\n"
        "      echo \"gh: could not list open pull requests (simulated)\" >&2\n"
        "      exit 1\n"
        "    fi\n"
        "    cat \"$STUB_DATA/open_prs.json\" 2>/dev/null || echo '[]'\n"
        "    ;;\n"
        "    *\"/files?\"*)\n"
        "    # The files a pull request adds, one file per open pull\n"
        "    # request, named after its number.\n"
        "    pr_number=\"\"\n"
        "    for arg in \"$@\"; do\n"
        "      case \"$arg\" in\n"
        "        */pulls/*/files*)\n"
        "          pr_number=\"${arg##*/pulls/}\"\n"
        "          pr_number=\"${pr_number%%/files*}\"\n"
        "          ;;\n"
        "      esac\n"
        "    done\n"
        "    cat \"$STUB_DATA/open_pr_files_$pr_number.json\" 2>/dev/null || echo '[]'\n"
        "    ;;\n"
        "    *)\n"
        "    # args: api repos/{owner}/{repo}/actions/workflows [--paginate] --jq EXPR\n"
        "    # The registered paths come from a file, one per line, so a\n"
        "    # scenario can say which workflow files the repository has\n"
        "    # registered. A scenario can also ask the listing to fail by\n"
        "    # creating\n"
        "    # $STUB_DATA/gh_workflow_count_fail: pr-ready is then expected\n"
        "    # to refuse, not to read the failure as a repository with no\n"
        "    # workflows.\n"
        "    # A second page, in workflow_paths_page2, is joined to page\n"
        "    # one only when --paginate is passed: a pr-ready that forgets\n"
        "    # --paginate sees page one alone, as real gh would.\n"
        "    if [ -e \"$STUB_DATA/gh_workflow_count_fail\" ]; then\n"
        "      echo \"gh: could not count workflows (simulated)\" >&2\n"
        "      exit 1\n"
        "    fi\n"
        "    if [ -e \"$STUB_DATA/workflow_paths_page2\" ]; then\n"
        "      cat \"$STUB_DATA/workflow_paths\"\n"
        "      case \" $* \" in *\" --paginate \"*)\n"
        "        cat \"$STUB_DATA/workflow_paths_page2\"\n"
        "        ;;\n"
        "      esac\n"
        "    else\n"
        "      cat \"$STUB_DATA/workflow_paths\" 2>/dev/null || true\n"
        "    fi\n"
        "    ;;\n"
        "    esac\n"
        "esac\n"
    )
    gh = bin_dir / "gh"
    gh.write_text(body)
    gh.chmod(0o755)


def write_stub_gate_verify(bin_dir: Path) -> None:
    """Stub gate-verify so a test that runs it does not have to build a
    real one. Two faces:
      --list: prints one gate per line.
      default: exits 0 (pass).
    """
    body = (
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$STUB_DATA/gate_verify.log\"\n"
        "# --status is the recorded-run lookup: a scenario that creates\n"
        "# $STUB_DATA/gate_status_pass holds a recorded passing run for the\n"
        "# head, and pr-ready is expected to trust it and never call the\n"
        "# run face.\n"
        "if [ \"$1\" = \"--status\" ]; then\n"
        "  if [ -e \"$STUB_DATA/gate_status_pass\" ]; then\n"
        "    echo 'state: done'\n"
        "    echo 'verdict: ==> all gates passed: bench,artifacts'\n"
        "    exit 0\n"
        "  fi\n"
        "  echo 'no recorded gate run' >&2\n"
        "  exit 2\n"
        "fi\n"
        "case \"$2\" in\n"
        "  --list)\n"
        "    echo '  bench       remote-task $REPO'\n"
        "    echo '  artifacts   redaction-check $REPO'\n"
        "    ;;\n"
        "  *)\n"
        "    echo '==> all gates passed: bench,artifacts'\n"
        "    ;;\n"
        "esac\n"
    )
    p = bin_dir / "gate-verify"
    p.write_text(body)
    p.chmod(0o755)


def write_stub_python(bin_dir: Path) -> None:
    """A `python3` that crashes on the hygiene module and passes the rest on.

    A check that crashes says nothing about the change, so the run has to
    refuse on an empty answer.
    """
    body = (
        "#!/usr/bin/env bash\n"
        "for arg in \"$@\"; do\n"
        "  case \"$arg\" in\n"
        "    *change_hygiene.py*)\n"
        "      if [ -e \"$STUB_DATA/crash_python\" ]; then\n"
        "        echo \"the change hygiene check crashed (simulated)\" >&2\n"
        "        exit 1\n"
        "      fi\n"
        "      ;;\n"
        "  esac\n"
        "done\n"
        f"exec \"{sys.executable}\" \"$@\"\n"
    )
    p = bin_dir / "python3"
    p.write_text(body)
    p.chmod(0o755)


def write_stub_find_prose(bin_dir: Path) -> None:
    """Emits $STUB_DATA/find_prose.json whatever its arguments, or [] when absent."""
    body = (
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$STUB_DATA/find_prose.log\"\n"
        "# A scenario can ask the finder to exit non-zero by creating\n"
        "# $STUB_DATA/find_prose_fail: pr-ready is then expected to refuse\n"
        "# with a named failure rather than read an empty finding list as\n"
        "# a pass.\n"
        "if [ -e \"$STUB_DATA/find_prose_fail\" ]; then\n"
        "  echo \"find_prose: simulated crash\" >&2\n"
        "  exit 1\n"
        "fi\n"
        "# The diff pass alone can be given its own crash or output, as a\n"
        "# merge-base failure breaks only that pass.\n"
        "case \" $* \" in *\" --diff \"*)\n"
        "  if [ -e \"$STUB_DATA/find_prose_diff_fail\" ]; then\n"
        "    echo \"find_prose: simulated crash\" >&2\n"
        "    exit 1\n"
        "  fi\n"
        "  if [ -e \"$STUB_DATA/find_prose_diff.json\" ]; then\n"
        "    cat \"$STUB_DATA/find_prose_diff.json\"\n"
        "    exit 0\n"
        "  fi ;;\n"
        "esac\n"
        "if [ -e \"$STUB_DATA/find_prose.json\" ]; then\n"
        "  cat \"$STUB_DATA/find_prose.json\"\n"
        "else\n"
        "  echo '[]'\n"
        "fi\n"
    )
    p = bin_dir / "find_prose.py"
    p.write_text(body)
    p.chmod(0o755)


def write_real_finder_wrapper(bin_dir: Path, real_finder: Path) -> Path:
    """The real finder behind a wrapper that logs each path it is given and keeps
    a copy of the file, so a test can check what pr-ready handed it.
    """
    body = (
        "#!/usr/bin/env bash\n"
        f"REAL_FINDER=\"{real_finder}\"\n"
        "# Log every invocation: a single line of \"$@\" so the test can\n"
        "# assert the path ends in `.md` -- the regression the wrapper\n"
        "# exists to catch.\n"
        "printf '%s\\n' \"$*\" >> \"$STUB_DATA/real_finder.log\"\n"
        "# Copy the body file (the last arg) so the test can read back\n"
        "# what the finder actually scanned. A regression that writes\n"
        "# the fetched JSON to the `.md` file instead of the decoded\n"
        "# body would still pass an extension check, but the content\n"
        "# would not match what the test sent through the stub `gh`.\n"
        "BODY_PATH=\"${@: -1}\"\n"
        "if [ -e \"$BODY_PATH\" ]; then\n"
        "  cp \"$BODY_PATH\" \"$STUB_DATA/real_finder_body\"\n"
        "fi\n"
        "exec \"$REAL_FINDER\" \"$@\"\n"
    )
    p = bin_dir / "real_finder_wrapper.sh"
    p.write_text(body)
    p.chmod(0o755)
    return p


def install_fixtures(data_dir: Path, scenario: str, oid: str,
                     branch: str, body: str | None = None,
                     base_oid: str | None = None,
                     base_name: str = "main") -> None:
    """Copy a scenario's canned JSON into data_dir with the test repo's HEAD
    and branch substituted, so the pushed-head comparison passes.

    ``body`` is what ``gh pr view --json body`` returns; None leaves the
    field out. ``base_oid`` is the PR's base commit; None defaults to
    the repo HEAD, which every local path check can resolve.
    """
    pr_view = {
        "state": "OPEN",
        "isDraft": True,
        "headRefName": branch,
        "headRefOid": oid,
        "mergeable": "MERGEABLE",
        "baseRefName": base_name,
        "baseRefOid": base_oid if base_oid is not None else oid,
    }
    if body is not None:
        pr_view["body"] = body
    (data_dir / "pr_view.json").write_text(json.dumps(pr_view))

    if scenario == "all_pass":
        shutil.copy(FIXTURES / "gh_pr_checks_pass.json",
                    data_dir / "pr_checks.json")
    elif scenario == "real_failure":
        shutil.copy(FIXTURES / "gh_pr_checks_failed.json",
                    data_dir / "pr_checks.json")
        shutil.copy(FIXTURES / "gh_run_view_failed.json",
                    data_dir / "run_2001.json")
    elif scenario == "never_started":
        shutil.copy(FIXTURES / "gh_pr_checks_never_started.json",
                    data_dir / "pr_checks.json")
        shutil.copy(FIXTURES / "gh_run_view_never_started.json",
                    data_dir / "run_3001.json")
    elif scenario == "no_checks":
        # A head with no checks at all: what a repository that runs no
        # CI reports for every head, and what a head that never reached
        # GitHub reports too.
        (data_dir / "pr_checks.json").write_text("[]")
    elif scenario == "mixed":
        shutil.copy(FIXTURES / "gh_pr_checks_mixed.json",
                    data_dir / "pr_checks.json")
        shutil.copy(FIXTURES / "gh_run_view_mixed_5001.json",
                    data_dir / "run_5001.json")
        shutil.copy(FIXTURES / "gh_run_view_mixed_5002.json",
                    data_dir / "run_5002.json")
    elif scenario == "stale_run":
        # A check run still pending after its workflow job completed.
        shutil.copy(FIXTURES / "gh_pr_checks_pending.json",
                    data_dir / "pr_checks.json")
        shutil.copy(FIXTURES / "gh_job_completed.json",
                    data_dir / "job_6002.json")
    elif scenario == "job_running":
        shutil.copy(FIXTURES / "gh_pr_checks_pending.json",
                    data_dir / "pr_checks.json")
        shutil.copy(FIXTURES / "gh_job_in_progress.json",
                    data_dir / "job_6002.json")
    elif scenario == "job_unreadable":
        # A pending check whose job state cannot be read: no job
        # file, so the stub's fetch of it fails.
        shutil.copy(FIXTURES / "gh_pr_checks_pending.json",
                    data_dir / "pr_checks.json")
    else:
        raise AssertionError(f"unknown scenario: {scenario}")


def run_pr_ready(worktree: Path, stub_path: Path, data_dir: Path,
                 *extra: str,
                 finder: str | None = None,
                 condense: bool = False,
                 extra_env: dict | None = None) -> subprocess.CompletedProcess:
    """Run pr-ready with the stubs first on PATH and STUB_DATA at the
    scenario. ``finder`` overrides CONDENSE_PROSE, a missing path standing
    for a finder that is not installed. ``condense`` runs the diff pass,
    which every other scenario skips with --no-condense.
    """
    env = os.environ.copy()
    env["PATH"] = f"{stub_path}:{env['PATH']}"
    env["STUB_DATA"] = str(data_dir)
    if finder is None:
        env["CONDENSE_PROSE"] = str(stub_path / "find_prose.py")
    else:
        env["CONDENSE_PROSE"] = finder
    env.pop("PR_READY_BASE", None)
    env.pop("ROLES_CONFIG", None)
    env["HOME"] = str(worktree.parent)
    if extra_env:
        env.update(extra_env)
    if "ROLES_CONFIG" not in env:
        # The binding the comment-free question is asked of: a default
        # that names an ordinary repository, so a scenario that wants a
        # refusal says so in extra_env.
        binding = data_dir / "roles.toml"
        if not binding.exists():
            roles_file(binding)
        env["ROLES_CONFIG"] = str(binding)
    return subprocess.run(
        ["bash", str(PR_READY), "42", str(worktree),
         *([] if condense else ["--no-condense"]), *extra],
        capture_output=True, text=True, env=env,
    )


def main() -> int:
    failures = []

    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        worktree, branch, oid = make_repo(tmp / "src")

        # One stub dir shared across scenarios; the per-scenario data dir
        # is what the stub reads from, so swapping fixtures swaps the
        # canned `gh` behaviour without rewriting the script.
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        write_stub_gh(bin_dir, bin_dir)
        write_stub_gate_verify(bin_dir)
        write_stub_find_prose(bin_dir)
        write_stub_python(bin_dir)

        try:
            # Scenario 1: every CI check has passed. Promote, no
            # annotation needed (no never-started checks to call out).
            data = tmp / "data_all_pass"
            data.mkdir()
            install_fixtures(data, "all_pass", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data, "--check")
            if r.returncode != 0:
                failures.append(
                    f"all_pass --check should exit 0: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r} stdout={r.stdout.strip()!r}"
                )
            else:
                # --check must not have posted an annotation, and must
                # not have called `gh pr ready`. Both are writes.
                if (data / "comment_body.txt").exists():
                    failures.append(
                        "all_pass --check posted a comment: "
                        f"{(data / 'comment_body.txt').read_text()!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "all_pass --check called `gh pr ready`"
                    )

            # Same scenario without --check: must call `gh pr ready`
            # (the PR is a draft) and post no annotation.
            data = tmp / "data_all_pass_real"
            data.mkdir()
            install_fixtures(data, "all_pass", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"all_pass (promote) should exit 0: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "all_pass (promote) did not call `gh pr ready`"
                    )
                if (data / "comment_body.txt").exists():
                    failures.append(
                        "all_pass (promote) posted a comment without "
                        "any never-started check to annotate"
                    )

            # Scenario 1b: a recorded passing run for this head.
            # pr-ready must trust it: gate-verify is asked for the
            # record and never run again on the tree.
            data = tmp / "data_recorded_pass"
            data.mkdir()
            install_fixtures(data, "all_pass", oid, branch)
            (data / "gate_status_pass").write_text("")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"recorded_pass should promote: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r}")
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "recorded_pass did not call `gh pr ready`")
                if not (data / "gate_verify.log").exists():
                    failures.append(
                        "recorded_pass: gate-verify was never consulted")
                else:
                    log_lines = (data / "gate_verify.log").read_text(
                        ).splitlines()
                    if not any(ln.startswith("--status") for ln in log_lines):
                        failures.append(
                            "recorded_pass: pr-ready never looked up the "
                            f"recorded run: {log_lines!r}")
                    runs = [ln for ln in log_lines
                            if not ln.startswith("--status")]
                    if runs:
                        failures.append(
                            "recorded_pass re-ran the gates on a head the "
                            f"record already proved: {runs!r}")

            # Scenario 1c: no recorded run. The gates run, as before.
            data = tmp / "data_no_record"
            data.mkdir()
            install_fixtures(data, "all_pass", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"no_record should promote: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r}")
            else:
                log_lines = (data / "gate_verify.log").read_text(
                    ).splitlines()
                runs = [ln for ln in log_lines
                        if not ln.startswith("--status")]
                if not runs:
                    failures.append(
                        "no_record did not run the gates: "
                        f"{log_lines!r}")

            # Scenario 2: one check failed for real (steps present).
            # Refuse. The reason must name the failing check, and
            # crucially must not claim the account is at fault.
            data = tmp / "data_real_failure"
            data.mkdir()
            install_fixtures(data, "real_failure", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "real_failure should refuse (exit 1): "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                msg = r.stderr
                if "bench" not in msg:
                    failures.append(
                        f"real_failure reason did not name 'bench': "
                        f"{msg!r}"
                    )
                # The fix the issue names: nothing pr-ready prints may
                # say the cause is on the account rather than the
                # branch. Refusing to promote here is about the
                # branch -- the check ran and produced a failure --
                # so the reason must read as such.
                for word in ("quota", "account", "runner not",
                             "never started", "no evidence"):
                    if word in msg.lower():
                        failures.append(
                            f"real_failure reason frames a real "
                            f"failure as '{word}': {msg!r}"
                        )
                if (data / "ready_called").exists():
                    failures.append(
                        "real_failure promoted after refusing"
                    )

            # Scenario 3: one check reports bucket=fail but the
            # matching job has zero steps. Promote, annotate, do not
            # refuse.
            data = tmp / "data_never_started"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"never_started should promote (exit 0): "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "never_started did not call `gh pr ready`"
                    )
                body_file = data / "comment_body.txt"
                if not body_file.exists():
                    failures.append(
                        "never_started did not post an annotation"
                    )
                else:
                    body = body_file.read_text()
                    if "bench" not in body:
                        failures.append(
                            f"annotation did not name the never-started "
                            f"check: {body!r}"
                        )
                    if oid[:7] not in body:
                        failures.append(
                            f"annotation did not name the local sha "
                            f"({oid[:7]}): {body!r}"
                        )

            # Same scenario with --no-verify: the annotation must say
            # no local gates ran, because --no-verify skipped them.
            # A check name happens to overlap with a gate name in the
            # canonical fixture, so we read the gate-list line out of
            # the annotation rather than scanning for the names --
            # what the test really pins is that the annotation's
            # gate section says none ran, not that no gate name string
            # appears anywhere in the file.
            data = tmp / "data_never_started_no_verify"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data, "--no-verify")
            if r.returncode != 0:
                failures.append(
                    f"never_started --no-verify should promote: "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            elif (data / "comment_body.txt").exists():
                body = (data / "comment_body.txt").read_text()
                gates_line = [
                    ln for ln in body.splitlines()
                    if ln.startswith("Local gates run")
                ]
                if not gates_line:
                    failures.append(
                        f"--no-verify annotation missing 'Local gates "
                        f"run' line: {body!r}"
                    )
                elif "none" not in gates_line[0].lower():
                    failures.append(
                        f"--no-verify annotation lists local gates that "
                        f"did not run: {gates_line[0]!r}"
                    )

            # A comment-free repository: the annotation never reaches
            # the PR. It is written to a file under the run directory,
            # the path is printed, and the PR is still promoted.
            cf_bin = tmp / "cfbin"
            cf_bin.mkdir()
            for name in ("gate-verify", "find_prose.py"):
                shutil.copy(bin_dir / name, cf_bin / name)
            cf_gh = cf_bin / "gh"
            cf_gh.write_text(
                "#!/usr/bin/env bash\n"
                "if [ \"$1\" = repo ]; then echo example-org/public; exit 0; fi\n"
                f'exec "{bin_dir / "gh"}" "$@"\n'
            )
            cf_gh.chmod(0o755)
            cf_state = tmp / "cf-state"
            data = tmp / "data_never_started_comment_free"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            r = run_pr_ready(
                worktree, cf_bin, data, "--no-verify",
                extra_env={
                    "AGENT_STATE_DIR": str(cf_state),
                    "ROLES_CONFIG": str(roles_file(
                        tmp / "cf-roles.toml",
                        comment_free=("example-org/public",))),
                })
            if r.returncode != 0:
                failures.append(
                    f"never_started comment-free should promote: "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            elif (data / "comment_body.txt").exists():
                failures.append(
                    "never_started comment-free posted an annotation: "
                    f"{(data / 'comment_body.txt').read_text()!r}"
                )
            elif not (data / "ready_called").exists():
                failures.append(
                    "never_started comment-free did not call `gh pr ready`"
                )
            else:
                annotation = cf_state / "pr-ready" / "pr-42-annotation.md"
                if not annotation.is_file():
                    failures.append(
                        f"no annotation file under the run directory: "
                        f"{cf_state!r} stdout={r.stdout!r}"
                    )
                else:
                    if "bench" not in annotation.read_text():
                        failures.append(
                            "the kept annotation does not name the "
                            "never-started check"
                        )
                    if str(annotation) not in r.stdout:
                        failures.append(
                            f"the annotation path was not printed: "
                            f"stdout={r.stdout!r}"
                        )

            # The login this run would act as has to be one of the
            # repository's implementers; any other refuses before the
            # promotion and the annotation.
            data = tmp / "data_wrong_login"
            data.mkdir()
            install_fixtures(data, "all_pass", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data,
                             extra_env={"STUB_LOGIN": "somebody-else"})
            if r.returncode == 0:
                failures.append(
                    "a login outside the implementers promoted the PR"
                )
            elif "not an implementer" not in r.stderr:
                failures.append(
                    f"the wrong login is not named: {r.stderr.strip()!r}"
                )
            elif (data / "ready_called").exists():
                failures.append("the wrong login promoted the PR")
            elif (data / "comment_body.txt").exists():
                failures.append("the wrong login posted an annotation")

            # A repository the script cannot name refuses: it will not
            # post an annotation it cannot check against a policy.
            data = tmp / "data_repo_view_fails"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            (data / "gh_repo_view_fail").write_text("")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "repo view failing should refuse, not post: "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            elif "could not tell which repository" not in r.stderr:
                failures.append(
                    f"repo view failure does not name the cause: "
                    f"{r.stderr.strip()!r}"
                )
            elif (data / "comment_body.txt").exists():
                failures.append(
                    "repo view failing still posted an annotation"
                )

            # An unreadable binding refuses the same way: the policy is
            # unknown, so nothing is posted.
            data = tmp / "data_binding_unreadable"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data, "--no-verify",
                             extra_env={"ROLES_CONFIG": str(
                                 tmp / "absent-binding.toml")})
            if r.returncode == 0:
                failures.append(
                    "an unreadable binding should refuse, not post"
                )
            elif "could not be read" not in r.stderr:
                failures.append(
                    f"an unreadable binding does not name the cause: "
                    f"{r.stderr.strip()!r}"
                )
            elif (data / "comment_body.txt").exists():
                failures.append(
                    "an unreadable binding still posted an annotation"
                )

            # An ordinary repository still posts its annotation; a leaked
            # binding variable would break the run here.
            data = tmp / "data_ordinary_binding"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data, "--no-verify")
            if r.returncode != 0:
                failures.append(
                    f"an ordinary binding should promote: "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            elif not (data / "comment_body.txt").exists():
                failures.append("an ordinary binding posted no annotation")
            elif "integer expression expected" in r.stderr:
                failures.append(
                    f"the binding's variables leaked into the script: "
                    f"{r.stderr.strip()!r}"
                )

            # Mixed: one check failed for real (steps present), one
            # never started (steps empty). The issue calls this the case
            # to get right: the obvious "promote under no evidence"
            # branch would also promote a real failure that happens to
            # sit alongside a never-started one. The verdict must
            # refuse, and the reason must name the real failure -- not
            # the never-started one, and not both.
            data = tmp / "data_mixed"
            data.mkdir()
            install_fixtures(data, "mixed", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "mixed (real failure + never-started) should refuse "
                    f"(exit 1): stderr={r.stderr.strip()!r}"
                )
            else:
                msg = r.stderr
                if "real-failure" not in msg:
                    failures.append(
                        f"mixed reason did not name the real failure "
                        f"('real-failure'): {msg!r}"
                    )
                if "quota-blocked" in msg:
                    failures.append(
                        "mixed reason named the never-started check "
                        "as a reason to refuse: "
                        f"{msg!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "mixed promoted after refusing"
                    )

            # Scenario 5: the run fetches, but carries no job with the
            # id the check's link names. That is a run we could not
            # inspect, not a run with no steps, and reading it as
            # never-started promotes a check that ran and failed.
            data = tmp / "data_job_absent"
            data.mkdir()
            install_fixtures(data, "real_failure", oid, branch)
            run = json.loads((data / "run_2001.json").read_text())
            for job in run["jobs"]:
                job["databaseId"] = 999999
            (data / "run_2001.json").write_text(json.dumps(run))
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "job absent from run: promoted a failing check "
                    f"because its job id matched nothing: "
                    f"stderr={r.stderr.strip()!r}"
                )
            if (data / "ready_called").exists():
                failures.append(
                    "job absent from run: called `gh pr ready`"
                )

            # Scenario 5b: a check run still pending after its
            # workflow job completed is stale. Refuse, but name it
            # as stale and say to re-run the job, not as if CI were
            # still running.
            data = tmp / "data_stale_run"
            data.mkdir()
            install_fixtures(data, "stale_run", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    f"stale_run should refuse (exit 1): "
                    f"rc={r.returncode}"
                )
            else:
                msg = r.stderr
                if "stale" not in msg:
                    failures.append(
                        f"stale_run reason did not name the check run "
                        f"as stale: {msg!r}"
                    )
                if "detect-changed-paths" not in msg:
                    failures.append(
                        f"stale_run reason did not name the check run: "
                        f"{msg!r}"
                    )
                if "re-run" not in msg:
                    failures.append(
                        f"stale_run reason did not say to re-run the "
                        f"job: {msg!r}"
                    )
                if "still running" in msg:
                    failures.append(
                        f"stale_run framed the stale run as CI still "
                        f"running: {msg!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "stale_run promoted after refusing"
                    )

            # Scenario 5c: a pending check whose job is genuinely
            # still running stays running: refuse, not stale.
            data = tmp / "data_job_running"
            data.mkdir()
            install_fixtures(data, "job_running", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    f"job_running should refuse (exit 1): "
                    f"rc={r.returncode}"
                )
            else:
                msg = r.stderr
                if "still running" not in msg:
                    failures.append(
                        f"job_running reason did not treat the job as "
                        f"still running: {msg!r}"
                    )
                if "stale" in msg:
                    failures.append(
                        f"job_running named the running job stale: "
                        f"{msg!r}"
                    )

            # Scenario 5d: a pending check whose job state cannot be
            # read stays running. Unproven staleness must not read
            # as a pass.
            data = tmp / "data_job_unreadable"
            data.mkdir()
            install_fixtures(data, "job_unreadable", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    f"job_unreadable should refuse (exit 1): "
                    f"rc={r.returncode}"
                )
            else:
                msg = r.stderr
                if "still running" not in msg:
                    failures.append(
                        f"job_unreadable reason did not treat the "
                        f"unreadable job as running: {msg!r}"
                    )
                if "stale" in msg:
                    failures.append(
                        f"job_unreadable named the unreadable job "
                        f"stale: {msg!r}"
                    )

            # Scenario 6: the PR is already ready. The script documents
            # re-running as a no-op, and posting another annotation on
            # every run is not one.
            data = tmp / "data_already_ready"
            data.mkdir()
            install_fixtures(data, "never_started", oid, branch)
            pv = json.loads((data / "pr_view.json").read_text())
            pv["isDraft"] = False
            (data / "pr_view.json").write_text(json.dumps(pv))
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"already-ready should exit 0: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r}"
                )
            if (data / "comment_body.txt").exists():
                failures.append(
                    "already-ready re-run posted another annotation: "
                    f"{(data / 'comment_body.txt').read_text()!r}"
                )

            # Scenario 7: a `provenance` finding in the body refuses, naming the
            # body line, on a branch whose CI would otherwise promote.
            data = tmp / "data_body_provenance"
            data.mkdir()
            install_fixtures(
                data, "never_started", oid, branch,
                body=(
                    "# What changed\n"
                    "\n"
                    "Refuses on a provenance link in the body.\n"
                    "\n"
                    "Session: https://hermes.example/sessions/abc\n"
                ),
            )
            (data / "find_prose.json").write_text(json.dumps([
                {
                    "path": "PR_BODY",
                    "line": 5,
                    "kind": "list-item",
                    "words": 6,
                    "findings": ["provenance"],
                    "text": "Session: https://hermes.example/sessions/abc",
                },
            ]))
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "body_provenance should refuse (exit 1): "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                msg = r.stderr
                if "provenance" not in msg:
                    failures.append(
                        f"body_provenance reason did not name 'provenance': "
                        f"{msg!r}"
                    )
                if "line 5" not in msg:
                    failures.append(
                        f"body_provenance reason did not name the offending "
                        f"line number (5): {msg!r}"
                    )
                # The mktemp file handed to the finder is gone by now.
                if "Session: https://hermes.example/sessions/abc" not in msg:
                    failures.append(
                        f"body_provenance reason did not name the body "
                        f"line text: {msg!r}"
                    )
                if "pr-ready-body-" in msg:
                    failures.append(
                        f"body_provenance reason named the mktemp path "
                        f"(deleted before the refusal prints): {msg!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "body_provenance promoted after refusing"
                    )

            # Scenario 8: the body carries no `provenance` finding. The
            # same stub setup emits a non-provenance finding (oversize)
            # to prove the filter distinguishes kinds: a non-provenance
            # finding in the body is advisory and must not refuse.
            data = tmp / "data_body_no_provenance"
            data.mkdir()
            install_fixtures(
                data, "never_started", oid, branch,
                body="# A heading\n\nA short body that does not link anywhere.\n",
            )
            (data / "find_prose.json").write_text(json.dumps([
                {
                    "path": "PR_BODY",
                    "line": 1,
                    "kind": "heading",
                    "words": 3,
                    "findings": ["oversize"],
                    "text": "A heading",
                },
            ]))
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"body_no_provenance should promote (exit 0): "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "body_no_provenance did not call `gh pr ready`"
                    )

            # Scenario 9: --no-condense does not waive a provenance finding.
            data = tmp / "data_body_provenance_no_condense"
            data.mkdir()
            install_fixtures(
                data, "never_started", oid, branch,
                body=(
                    "# What changed\n"
                    "\n"
                    "Refuses on a provenance link in the body.\n"
                    "\n"
                    "Session: https://hermes.example/sessions/abc\n"
                ),
            )
            (data / "find_prose.json").write_text(json.dumps([
                {
                    "path": "PR_BODY",
                    "line": 5,
                    "kind": "list-item",
                    "words": 6,
                    "findings": ["provenance"],
                    "text": "Session: https://hermes.example/sessions/abc",
                },
            ]))
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "body_provenance with --no-condense should still "
                    f"refuse: stderr={r.stderr.strip()!r}"
                )
            else:
                msg = r.stderr
                if "provenance" not in msg:
                    failures.append(
                        f"--no-condense reason did not name 'provenance': "
                        f"{msg!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "--no-condense bypassed the body check"
                    )

            # Scenario 10: a body that could not be fetched refuses, naming the
            # failure.
            data = tmp / "data_body_fetch_fail"
            data.mkdir()
            install_fixtures(
                data, "never_started", oid, branch,
                body="A body that should never be scanned, because "
                     "the fetch should fail.\n",
            )
            (data / "gh_body_fetch_fail").write_text("")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "body_fetch_fail should refuse (exit 1): "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                msg = r.stderr
                if "could not be fetched" not in msg:
                    failures.append(
                        f"body_fetch_fail reason did not name the "
                        f"fetch failure: {msg!r}"
                    )
                if "gh: could not fetch PR body (simulated)" not in msg:
                    failures.append(
                        f"body_fetch_fail reason did not surface the "
                        f"underlying gh error: {msg!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "body_fetch_fail promoted after refusing"
                    )
                # The fetch failure should refuse before the finder
                # is even invoked; if the body check did fall through,
                # ready_called would not exist, but neither would any
                # provenance refuse line.
                if "provenance" in msg:
                    failures.append(
                        f"body_fetch_fail refused for the wrong "
                        f"reason (provenance): {msg!r}"
                    )

            # Scenario 11: a finder that exits non-zero refuses, naming the failure.
            data = tmp / "data_finder_fail"
            data.mkdir()
            install_fixtures(
                data, "never_started", oid, branch,
                body=(
                    "# What changed\n"
                    "\n"
                    "Refuses on a finder crash, not on a finding.\n"
                ),
            )
            (data / "find_prose_fail").write_text("")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "finder_fail should refuse (exit 1): "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                msg = r.stderr
                if "finder failed" not in msg:
                    failures.append(
                        f"finder_fail reason did not name the finder "
                        f"failure: {msg!r}"
                    )
                if "find_prose: simulated crash" not in msg:
                    failures.append(
                        f"finder_fail reason did not surface the "
                        f"underlying finder error: {msg!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "finder_fail promoted after refusing"
                    )
                if "provenance" in msg:
                    failures.append(
                        f"finder_fail refused for the wrong reason "
                        f"(provenance): {msg!r}"
                    )

            # Scenario 12: with no finder installed the PR promotes, and stderr says
            # the body was not scanned.
            data = tmp / "data_finder_absent"
            data.mkdir()
            install_fixtures(
                data, "never_started", oid, branch,
                body="# A heading\n\nA body with no provenance.\n",
            )
            r = run_pr_ready(
                worktree, bin_dir, data,
                finder=str(tmp / "no-such-finder.py"),
            )
            if r.returncode != 0:
                failures.append(
                    f"finder_absent should promote (exit 0): "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "finder_absent did not call `gh pr ready`"
                    )
                # Any wording passes as long as it says the body was skipped.
                notes = [
                    ln for ln in r.stderr.splitlines()
                    if ln.startswith("note:") and "body" in ln
                ]
                if not notes:
                    failures.append(
                        f"finder_absent did not print a body-check "
                        f"note: stderr={r.stderr!r}"
                    )

            # Scenarios 13-14 run the real finder, which, unlike the stub,
            # reads a file only by its extension. An oversize paragraph
            # proves the finder read the body pr-ready handed it.
            real_finder = REPO_ROOT / "skills" / "condense-prose" / "find_prose.py"
            wrapper = write_real_finder_wrapper(bin_dir, real_finder)

            # Scenario 13: the body file pr-ready passes ends in `.md`, and
            # the real finder reports the paragraph; oversize is advisory.
            data = tmp / "data_real_finder_oversize"
            data.mkdir()
            oversize_body = (
                "# What changed\n"
                "\n"
                "This body paragraph runs well past the forty words the finder "
                "allows a single block, so the real finder has a finding to "
                "report about it, and that finding can only appear if the "
                "finder opened the file pr-ready wrote and read it as prose "
                "rather than skipping it for its name.\n"
            )
            install_fixtures(
                data, "never_started", oid, branch, body=oversize_body,
            )
            r = run_pr_ready(worktree, bin_dir, data, finder=str(wrapper))
            if r.returncode != 0:
                failures.append(
                    f"real_finder_oversize should promote (exit 0): "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "real_finder_oversize did not call `gh pr ready`"
                    )
                log_path = data / "real_finder.log"
                if not log_path.exists():
                    failures.append(
                        "real_finder_oversize: wrapper was never invoked -- "
                        "the body file the finder reads is what this test "
                        "is meant to confirm, and a missing log means it "
                        "was never passed anything"
                    )
                else:
                    log_text = log_path.read_text()
                    # The last token of the wrapper's log line is the path pr-ready passed.
                    body_paths = [
                        ln.split()[-1] for ln in log_text.splitlines() if ln
                    ]
                    md_paths = [p for p in body_paths if p.endswith(".md")]
                    if not md_paths:
                        failures.append(
                            "real_finder_oversize: no body path passed to "
                            "the finder ended in `.md`, so the finder "
                            "skipped it. Wrapper log:\n"
                            f"{log_text!r}"
                        )
                    else:
                        # Verify the wrapper captured the right content.
                        # A regression that wrote the fetched JSON to the
                        # body file (or any other string) would still pass
                        # the extension check, but the content here would
                        # not match what the stub `gh` returned.
                        captured_body_path = data / "real_finder_body"
                        if not captured_body_path.exists():
                            failures.append(
                                "real_finder_oversize: wrapper did not "
                                "copy the body file the finder scanned"
                            )
                        else:
                            captured = captured_body_path.read_text()
                            if captured.strip() != oversize_body.strip():
                                failures.append(
                                    "real_finder_oversize: body the "
                                    "finder scanned does not match the "
                                    "body the stub `gh` returned. "
                                    f"Expected {oversize_body!r}, "
                                    f"got {captured!r}"
                                )
                        # The real finder, run on the same body as a `.md` file, reports it.
                        sample_body = data / "sample_body.md"
                        sample_body.write_text(oversize_body)
                        finder_proc = subprocess.run(
                            [str(real_finder), "--json", str(sample_body)],
                            capture_output=True, text=True,
                        )
                        try:
                            findings = json.loads(finder_proc.stdout)
                        except json.JSONDecodeError:
                            findings = []
                        kinds = [
                            f.get("findings", [])
                            for f in findings
                            if isinstance(f, dict)
                        ]
                        if "oversize" not in [k for sub in kinds for k in sub]:
                            failures.append(
                                "real_finder_oversize: the real finder "
                                "did not emit an `oversize` finding for "
                                "the oversize body -- the file format "
                                "the test pins is not the one the real "
                                "finder reads. Findings: "
                                f"{findings!r}"
                            )
                        sample_body.unlink()

            # Scenario 14: a short body the real finder has nothing to
            # say about. pr-ready promotes, the wrapper still received a
            # `.md` path (which is the regression assertion), and the
            # real finder run directly against the same body emits no
            # findings.
            data = tmp / "data_real_finder_ordinary"
            data.mkdir()
            ordinary_body = "# A heading\n\nA short body that links nowhere.\n"
            install_fixtures(
                data, "never_started", oid, branch, body=ordinary_body,
            )
            r = run_pr_ready(worktree, bin_dir, data, finder=str(wrapper))
            if r.returncode != 0:
                failures.append(
                    f"real_finder_ordinary should promote (exit 0): "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "real_finder_ordinary did not call `gh pr ready`"
                    )
                log_path = data / "real_finder.log"
                if not log_path.exists():
                    failures.append(
                        "real_finder_ordinary: wrapper was never invoked"
                    )
                else:
                    log_text = log_path.read_text()
                    body_paths = [
                        ln.split()[-1] for ln in log_text.splitlines() if ln
                    ]
                    md_paths = [p for p in body_paths if p.endswith(".md")]
                    if not md_paths:
                        failures.append(
                            "real_finder_ordinary: no body path passed to "
                            "the finder ended in `.md`. Wrapper log:\n"
                            f"{log_text!r}"
                        )
                    else:
                        # A body the real finder has nothing to say about.
                        sample_body = data / "sample_body.md"
                        sample_body.write_text(ordinary_body)
                        finder_proc = subprocess.run(
                            [str(real_finder), "--json", str(sample_body)],
                            capture_output=True, text=True,
                        )
                        try:
                            findings = json.loads(finder_proc.stdout)
                        except json.JSONDecodeError:
                            findings = []
                        if findings:
                            failures.append(
                                "real_finder_ordinary: the real finder "
                                "emitted findings against the ordinary "
                                "body, so this scenario no longer pins "
                                "the case it claims to. Findings: "
                                f"{findings!r}"
                            )
                        sample_body.unlink()

            # Scenarios 15-18 run the diff pass. A finder that crashed or
            # printed something unreadable must refuse with a reason and exit
            # 1, not end the script on the finder's own status.
            def diff_pass(name, finder_out=None, crash=False):
                data = tmp / f"data_diff_{name}"
                data.mkdir()
                install_fixtures(data, "never_started", oid, branch,
                                 body="# What changed\n\nA short body.\n")
                if finder_out is not None:
                    (data / "find_prose_diff.json").write_text(finder_out)
                if crash:
                    (data / "find_prose_diff_fail").write_text("")
                return data, run_pr_ready(worktree, bin_dir, data, condense=True)

            # Scenario 15: the finder exits non-zero on the diff.
            data, r = diff_pass("crash", crash=True)
            if r.returncode != 1 or (data / "ready_called").exists():
                failures.append(f"diff_crash should refuse: stderr={r.stderr.strip()!r}")
            elif ("finder failed on the diff" not in r.stderr
                  or "find_prose: simulated crash" not in r.stderr):
                failures.append(f"diff_crash did not name the failure: {r.stderr!r}")

            # Scenario 16: the finder prints something other than a JSON array.
            data, r = diff_pass("garbage", finder_out="Traceback: not json\n")
            if r.returncode != 1 or (data / "ready_called").exists():
                failures.append(f"diff_garbage should refuse: stderr={r.stderr.strip()!r}")
            elif "other than a JSON array" not in r.stderr:
                failures.append(f"diff_garbage did not name the failure: {r.stderr!r}")

            # Scenario 17: an empty finding list promotes.
            data, r = diff_pass("clean", finder_out="[]\n")
            if r.returncode != 0 or not (data / "ready_called").exists():
                failures.append(f"diff_clean should promote: rc={r.returncode} "
                                f"stderr={r.stderr.strip()!r}")

            # Scenario 18: a finding refuses, as before.
            data, r = diff_pass("flagged", finder_out=json.dumps(
                [{"path": "a.md", "line": 1, "text": "long", "findings": ["oversize"]}]))
            if r.returncode == 0 or (data / "ready_called").exists():
                failures.append(f"diff_flagged should refuse: stderr={r.stderr.strip()!r}")
            elif "flagged 1 block(s)" not in r.stderr:
                failures.append(f"diff_flagged did not count the block: {r.stderr!r}")

            # Scenarios 19-24: a repository that runs no workflows, where
            # every head reports no checks. The count is asked for only
            # when there are no checks at all.
            def no_ci(name, paths=(), count_fails=False, prepare=None):
                """A head with no checks, in a repository whose registered
                workflow paths the scenario sets."""
                data = tmp / f"data_no_ci_{name}"
                data.mkdir()
                install_fixtures(data, "no_checks", oid, branch)
                if count_fails:
                    (data / "gh_workflow_count_fail").write_text("")
                elif paths:
                    (data / "workflow_paths").write_text(
                        "".join(p + "\n" for p in paths))
                if prepare is not None:
                    prepare(data)
                return data, run_pr_ready(worktree, bin_dir, data)

            def stale_head(data):
                """The PR's pushed head differs from the local head."""
                pv = json.loads((data / "pr_view.json").read_text())
                pv["headRefOid"] = "0" * 40
                (data / "pr_view.json").write_text(json.dumps(pv))

            def dirty_tree(data):
                """The worktree has an uncommitted change."""
                (worktree / "README").write_text("test\nuncommitted\n")

            # Scenario 19: no workflows, no checks, clean tree, local head
            # is the pushed head. The PR is promoted, and stderr says that
            # no CI applies.
            data, r = no_ci("no_workflows")
            if r.returncode != 0:
                failures.append(
                    f"no_ci (no workflows) should promote: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "no_ci (no workflows) did not call `gh pr ready`"
                    )
                if "note: this repository has no workflows; no CI applies" not in r.stderr:
                    failures.append(
                        "no_ci (no workflows) did not say that no CI "
                        f"applies: {r.stderr!r}"
                    )

            # Scenario 20: no workflows, and the local head differs from
            # the pushed head. The head never reached GitHub, so it is
            # refused.
            data, r = no_ci("stale_head", prepare=stale_head)
            if r.returncode == 0:
                failures.append(
                    "no_ci (stale head) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "not the pushed head" not in r.stderr:
                    failures.append(
                        "no_ci (stale head) did not name the pushed head: "
                        f"{r.stderr!r}"
                    )
                if "no CI checks reported" in r.stderr:
                    failures.append(
                        "no_ci (stale head) refused for the checks: "
                        f"{r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (stale head) promoted after refusing"
                    )

            # Scenario 21: no workflows, and the worktree is dirty. The
            # refusal names the dirty tree.
            data, r = no_ci("dirty_tree", prepare=dirty_tree)
            subprocess.run(["git", "-C", str(worktree), "checkout", "--",
                            "README"], check=True)
            if r.returncode == 0:
                failures.append(
                    "no_ci (dirty tree) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "uncommitted changes" not in r.stderr:
                    failures.append(
                        "no_ci (dirty tree) did not name the uncommitted "
                        f"changes: {r.stderr!r}"
                    )
                if "no CI checks reported" in r.stderr:
                    failures.append(
                        "no_ci (dirty tree) refused for the checks: "
                        f"{r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (dirty tree) promoted after refusing"
                    )

            # Scenario 22: the repository has workflows registered whose
            # files exist at the head, and reports no checks for this
            # head. The head's checks have not registered yet, so it is
            # refused.
            data, r = no_ci("with_workflows",
                            paths=(".github/workflows/ci.yml",
                                   ".github/workflows/lint.yml"))
            if r.returncode == 0:
                failures.append(
                    "no_ci (repository has workflows) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "no CI checks reported" not in r.stderr:
                    failures.append(
                        "no_ci (repository has workflows) did not name the "
                        f"missing checks: {r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (repository has workflows) promoted after "
                        "refusing"
                    )

            # Scenario 22b: the repository's only registered workflow is
            # a stale registration -- its file left every branch, so no
            # check run can ever appear for it. The head is treated the
            # same as a repository with zero workflows.
            data, r = no_ci(
                "stale_workflow",
                paths=(".github/workflows/hypatia-roles.yml",),
            )
            if r.returncode != 0:
                failures.append(
                    "no_ci (stale workflow) should promote: "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "no_ci (stale workflow) did not call `gh pr ready`"
                    )
                if "note: this repository has no workflows; no CI applies" not in r.stderr:
                    failures.append(
                        "no_ci (stale workflow) did not say that no CI "
                        f"applies: {r.stderr!r}"
                    )

            # Scenario 22c: page one of the workflow listing is full of
            # stale registrations and the one live workflow sits on page
            # two. Only the live workflow can produce a check run, so the
            # head is refused as pushed-but-unreported -- a pr-ready that
            # reads page one alone would treat the repository as no-CI.
            data = tmp / "data_no_ci_paginated"
            data.mkdir()
            install_fixtures(data, "no_checks", oid, branch)
            (data / "workflow_paths").write_text("".join(
                f".github/workflows/stale-{i}.yml\n" for i in range(30)))
            (data / "workflow_paths_page2").write_text(
                ".github/workflows/ci.yml\n")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "no_ci (paginated) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "no CI checks reported" not in r.stderr:
                    failures.append(
                        "no_ci (paginated) did not name the missing "
                        f"checks: {r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (paginated) promoted after refusing"
                    )

            # Scenario 22d: a workflow added to the base after the branch
            # forked -- present at the PR's base tip only, while the
            # local tracking ref sits stale at the fork point. It runs on
            # the PR's merge result, so the head is refused as pushed-
            # but-unreported; reading the base from the stale tracking
            # ref instead would treat the repository as no-CI.
            data = tmp / "data_no_ci_base_tip"
            data.mkdir()
            install_fixtures(data, "no_checks", oid, branch)
            (worktree / ".github" / "workflows" / "new.yml").write_text(
                "new\n")
            subprocess.run(["git", "-C", str(worktree), "add",
                            ".github/workflows/new.yml"], check=True)
            subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                            "-m", "base adds a workflow"], check=True)
            BASE_TIP = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(worktree), "reset", "--hard",
                            oid], check=True)
            subprocess.run(["git", "-C", str(worktree), "update-ref",
                            "refs/remotes/origin/main", oid], check=True)
            pv = json.loads((data / "pr_view.json").read_text())
            pv["baseRefOid"] = BASE_TIP
            (data / "pr_view.json").write_text(json.dumps(pv))
            (data / "workflow_paths").write_text(
                ".github/workflows/new.yml\n")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "no_ci (base tip) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "no CI checks reported" not in r.stderr:
                    failures.append(
                        "no_ci (base tip) did not name the missing "
                        f"checks: {r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (base tip) promoted after refusing"
                    )

            # Scenario 22f: both the local tracking ref and the PR's
            # baseRefOid snapshot trail the live tip, and the workflow
            # exists only at the live tip. It runs on the merge result,
            # so the head is refused; a pr-ready that trusts either the
            # snapshot or the tracking ref would read no-CI.
            data = tmp / "data_no_ci_base_live_ahead"
            data.mkdir()
            install_fixtures(data, "no_checks", oid, branch,
                             base_oid=oid)
            (worktree / ".github" / "workflows" / "live.yml").write_text(
                "live\n")
            subprocess.run(["git", "-C", str(worktree), "add",
                            ".github/workflows/live.yml"], check=True)
            subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                            "-m", "base adds a workflow"], check=True)
            LIVE_TIP = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(worktree), "reset", "--hard",
                            oid], check=True)
            subprocess.run(["git", "-C", str(worktree), "update-ref",
                            "refs/remotes/origin/main", oid], check=True)
            (data / "base_ref_tip").write_text(LIVE_TIP + "\n")
            (data / "workflow_paths").write_text(
                ".github/workflows/live.yml\n")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "no_ci (base live ahead) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "no CI checks reported" not in r.stderr:
                    failures.append(
                        "no_ci (base live ahead) did not name the missing "
                        f"checks: {r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (base live ahead) promoted after refusing"
                    )

            # Scenario 22g: the inverse of 22f -- the workflow exists
            # only at the PR's stale baseRefOid snapshot, with HEAD, the
            # merge base, and the live tip all past it. The live tip is
            # the authority, so the repository reads as no-CI and the
            # head promotes.
            data = tmp / "data_no_ci_snapshot_only"
            data.mkdir()
            install_fixtures(data, "no_checks", oid, branch)
            (worktree / ".github" / "workflows" / "gone.yml").write_text(
                "gone\n")
            subprocess.run(["git", "-C", str(worktree), "add",
                            ".github/workflows/gone.yml"], check=True)
            subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                            "-m", "base adds a workflow"], check=True)
            SNAPSHOT = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(worktree), "reset", "--hard",
                            oid], check=True)
            pv = json.loads((data / "pr_view.json").read_text())
            pv["baseRefOid"] = SNAPSHOT
            (data / "pr_view.json").write_text(json.dumps(pv))
            (data / "base_ref_tip").write_text(oid + "\n")
            (data / "workflow_paths").write_text(
                ".github/workflows/gone.yml\n")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    "no_ci (snapshot only) should promote: "
                    f"rc={r.returncode} stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "no_ci (snapshot only) did not call `gh pr ready`"
                    )
                if "note: this repository has no workflows; no CI applies" not in r.stderr:
                    failures.append(
                        "no_ci (snapshot only) did not say that no CI "
                        f"applies: {r.stderr!r}"
                    )

            # Scenario 22e: the PR's base commit is unfetchable, so
            # the head is refused -- failing closed beats a no-CI
            # promotion.
            data = tmp / "data_no_ci_base_unfetchable"
            data.mkdir()
            install_fixtures(data, "no_checks", oid, branch,
                             base_oid="e" * 40)
            (data / "workflow_paths").write_text(
                ".github/workflows/ci.yml\n")
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode == 0:
                failures.append(
                    "no_ci (base unfetchable) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "could not read the PR's base branch" not in r.stderr:
                    failures.append(
                        "no_ci (base unfetchable) did not name the base "
                        f"read failure: {r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (base unfetchable) promoted after refusing"
                    )

            # Scenario 23: the workflow count could not be read. A failed
            # count refuses.
            data, r = no_ci("count_fails", count_fails=True)
            if r.returncode == 0:
                failures.append(
                    "no_ci (count fails) should refuse: "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if "could not count the repository's workflows" not in r.stderr:
                    failures.append(
                        "no_ci (count fails) did not name the workflow "
                        f"count: {r.stderr!r}"
                    )
                if "could not count workflows (simulated)" not in r.stderr:
                    failures.append(
                        "no_ci (count fails) did not surface the gh "
                        f"error: {r.stderr!r}"
                    )
                if (data / "ready_called").exists():
                    failures.append(
                        "no_ci (count fails) promoted after refusing"
                    )

            # Scenario 24: a PR whose checks have passed. The workflow
            # count is skipped: the repository's CI has already answered
            # it.
            data = tmp / "data_no_api_call"
            data.mkdir()
            install_fixtures(data, "all_pass", oid, branch)
            r = run_pr_ready(worktree, bin_dir, data)
            if r.returncode != 0:
                failures.append(
                    f"no_api_call should promote: rc={r.returncode} "
                    f"stderr={r.stderr.strip()!r}"
                )
            else:
                if not (data / "ready_called").exists():
                    failures.append(
                        "no_api_call did not call `gh pr ready`"
                    )
                log = data / "gh.log"
                api_calls = []
                if log.exists():
                    # The login question is about who acts, not the CI.
                    api_calls = [
                        ln for ln in log.read_text().splitlines()
                        if ln.startswith("api") and ln != "api user --jq .login"
                    ]
                if api_calls:
                    failures.append(
                        "no_api_call asked for the workflow count on a PR "
                        f"with checks: {api_calls!r}"
                    )

            # Scenarios 25-29: which workflows count. A pull_request
            # workflow runs from the PR's merge result, and there the fork
            # point, the head and the live base tip are three commits, each
            # scenario naming the ones that carry the file and the paths the
            # repository has registered.
            def rev(*args) -> str:
                return subprocess.run(["git", "-C", str(worktree), *args],
                                      check=True, capture_output=True,
                                      text=True).stdout.strip()

            def commit(message: str) -> str:
                """Commit what the worktree holds; return the new head."""
                subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                               check=True)
                subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                                "-m", message], check=True)
                return rev("rev-parse", "HEAD")

            def merge_case(name: str, paths: tuple[str, ...], build):
                """Ask pr-ready about one head in one base state. ``build``
                leaves the worktree at the head to read and returns
                (head, base tip); afterwards the worktree goes back to the
                fork point.
                """
                data = tmp / f"data_merge_{name}"
                data.mkdir()
                head_oid, base_tip = build()
                install_fixtures(data, "no_checks", head_oid, branch,
                                 base_oid=base_tip)
                (data / "base_ref_tip").write_text(base_tip + "\n")
                (data / "workflow_paths").write_text(
                    "".join(p + "\n" for p in paths))
                r = run_pr_ready(worktree, bin_dir, data)
                rev("reset", "-q", "--hard", oid)
                return data, r

            def base_deletes():
                (worktree / ".github/workflows/ci.yml").unlink()
                tip = commit("base deletes ci.yml")
                rev("reset", "-q", "--hard", oid)
                return oid, tip

            def head_adds():
                (worktree / ".github/workflows/pr-added.yml").write_text(
                    "pr\n")
                return commit("PR adds a workflow"), oid

            def head_deletes():
                (worktree / ".github/workflows/lint.yml").unlink()
                return commit("PR deletes lint.yml"), oid

            def head_renames():
                (worktree / ".github/workflows/ci.yml").rename(
                    worktree / ".github/workflows/renamed.yml")
                return commit("PR renames ci.yml"), oid

            def base_moves_on():
                (worktree / "README").write_text("test\nbase work\n")
                tip = commit("base touches README")
                rev("reset", "-q", "--hard", oid)
                return oid, tip

            def promoted_no_ci(data: Path, r, label: str) -> None:
                if r.returncode != 0:
                    failures.append(
                        f"{label} should promote: rc={r.returncode} "
                        f"stderr={r.stderr.strip()!r}")
                elif not (data / "ready_called").exists():
                    failures.append(f"{label} did not call `gh pr ready`")
                elif "note: this repository has no workflows; no CI applies" not in r.stderr:
                    failures.append(
                        f"{label} did not say that no CI applies: "
                        f"{r.stderr!r}")

            def refused_no_checks(data: Path, r, label: str) -> None:
                if r.returncode == 0:
                    failures.append(
                        f"{label} should refuse: {r.stderr.strip()!r}")
                elif "no CI checks reported" not in r.stderr:
                    failures.append(
                        f"{label} did not name the missing checks: "
                        f"{r.stderr!r}")
                elif (data / "ready_called").exists():
                    failures.append(f"{label} promoted after refusing")

            # 25: the base deleted the file after the fork and the PR never
            # touched it, so no merge result carries it and no CI applies.
            data, r = merge_case("base_deletes",
                                 (".github/workflows/ci.yml",), base_deletes)
            promoted_no_ci(data, r, "merge result (base deletes)")

            # 26: the PR added the file and GitHub has not registered it
            # yet, so it counts from the PR's own changes and a head
            # reporting no checks is still waiting on its CI.
            data, r = merge_case("head_adds", (), head_adds)
            refused_no_checks(data, r, "merge result (PR adds)")

            # 27: the PR deleted a file the base tip still carries, so the
            # merge result has neither side of it.
            data, r = merge_case("head_deletes",
                                 (".github/workflows/lint.yml",), head_deletes)
            promoted_no_ci(data, r, "merge result (PR deletes)")

            # 28: at the live tip and untouched, where a check does run.
            data, r = merge_case("base_moves_on",
                                 (".github/workflows/ci.yml",), base_moves_on)
            refused_no_checks(data, r, "merge result (base keeps)")

            # 29: the PR renamed the file, so only the old path is
            # registered. The new one reaches the merge result and the
            # deletion of the old one must not cancel it out.
            data, r = merge_case("head_renames",
                                 (".github/workflows/ci.yml",), head_renames)
            refused_no_checks(data, r, "merge result (PR renames)")

            # The change's own hygiene: a stale marker in the body, a
            # text file without a final newline, and two branches adding
            # the same ADR number. The body comes from the stub `gh`,
            # the files from a commit on the branch, and the base stays
            # where it was so the change is what the commit carries.
            def branch_commit(files: dict, message: str) -> str:
                """Commit files on the branch; return the new head."""
                for name, content in files.items():
                    path = worktree / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content)
                subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                               check=True)
                subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                                "-m", message], check=True)
                return rev("rev-parse", "HEAD")

            def branch_commit_bytes(files: dict, message: str) -> str:
                """Commit files whose names are raw bytes; return the head.

                A name that is no UTF-8 is a path a diff can carry, and
                the check has to read it without crashing.
                """
                for name, content in files.items():
                    path = worktree / os.fsdecode(name)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                               check=True)
                subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                                "-m", message], check=True)
                return rev("rev-parse", "HEAD")

            def branch_symlink(target: str, link: str, message: str) -> str:
                """Commit a symlink on the branch; return the new head."""
                path = worktree / link
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink() or path.exists():
                    path.unlink()
                path.symlink_to(target)
                subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                               check=True)
                subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                                "-m", message], check=True)
                return rev("rev-parse", "HEAD")

            def data_dir(name: str) -> Path:
                """The scenario's data directory."""
                path = tmp / f"data_hygiene_{name}"
                path.mkdir(exist_ok=True)
                return path

            def back_to_base() -> None:
                """The branch and the base back where they were."""
                rev("reset", "-q", "--hard", oid)
                rev("update-ref", "refs/remotes/origin/main", oid)

            def hygiene_case(name: str, body: str, files: dict | None = None,
                             base_files: dict | None = None,
                             message: str = "Add the thing\n\nCloses #395\n",
                             prepare=None) -> tuple[Path, object]:
                """A PR whose body is `body` and whose change is `files`.

                `base_files` are committed first and become the base, so
                the change the PR carries is what `files` are.
                """
                data = tmp / f"data_hygiene_{name}"
                data.mkdir()
                if base_files:
                    base_head = branch_commit(base_files, message)
                    rev("update-ref", "refs/remotes/origin/main", base_head)
                head = oid
                if files:
                    head = branch_commit(files, message)
                if prepare is not None:
                    prepare(data, head)
                install_fixtures(data, "all_pass", head, branch, body=body)
                return data, run_pr_ready(worktree, bin_dir, data)

            def promoted(data: Path, r, label: str) -> None:
                if r.returncode != 0:
                    failures.append(
                        f"{label} should promote: rc={r.returncode} "
                        f"stderr={r.stderr.strip()!r}")
                elif not (data / "ready_called").exists():
                    failures.append(f"{label} did not call `gh pr ready`")

            def refused(data: Path, r, label: str, wanted: str) -> None:
                if r.returncode == 0:
                    failures.append(f"{label} should refuse: "
                                    f"stderr={r.stderr.strip()!r}")
                    return
                if wanted not in r.stderr:
                    failures.append(
                        f"{label} did not name {wanted!r}: {r.stderr!r}")
                if (data / "ready_called").exists():
                    failures.append(f"{label} promoted after refusing")

            # A body that still carries a draft marker refuses, and the
            # refusal names the marker and the line it is on. Every
            # scenario here runs with --no-condense, and the refusal
            # comes from the hygiene check.
            data, r = hygiene_case(
                "marker", "# What changed\n\nTODO: write the rest.\n")
            refused(data, r, "body marker", "TODO")
            if "line 3" not in r.stderr:
                failures.append(
                    f"body marker did not name the line: {r.stderr!r}")

            # A marker in a code span or a fence is an example of one,
            # not a leftover, so the same body passes.
            data, r = hygiene_case(
                "marker_quoted",
                "# What changed\n\n"
                "The body quotes a marker as an example: `TODO` and\n"
                "`TBD`.\n\n"
                "```\nWIP\n```\n")
            promoted(data, r, "body marker quoted")

            # A body naming another issue than the head commit is left
            # over from another brief.
            data, r = hygiene_case(
                "issue_mismatch", "Closes #394\n",
                files={"notes.txt": "one\n"})
            refused(data, r, "issue mismatch", "#394")
            if "line 1" not in r.stderr:
                failures.append(
                    f"issue mismatch did not name the line: {r.stderr!r}")
            back_to_base()

            # The same issue on both sides is what a lane writes.
            data, r = hygiene_case(
                "issue_same", "Closes #395\n",
                files={"notes.txt": "one\n"})
            promoted(data, r, "issue same")
            back_to_base()

            # A text file whose content ends in no newline refuses, and
            # the refusal names the file.
            data, r = hygiene_case(
                "no_newline", "Closes #395\n",
                files={"notes.txt": "no newline here"})
            refused(data, r, "no final newline", "notes.txt")
            back_to_base()

            # A binary file is no text file, so its ending is nobody's
            # business.
            data, r = hygiene_case(
                "binary", "Closes #395\n",
                files={"blob.bin": "bytes\x00without a newline"})
            promoted(data, r, "binary file")
            back_to_base()

            # A repository that keeps no ADR passes: the PR adds a file
            # and no ADR number can collide.
            data, r = hygiene_case(
                "no_adr", "Closes #395\n", files={"notes.txt": "one\n"})
            promoted(data, r, "no ADR")
            back_to_base()

            # An ADR number the base already has refuses, and the refusal
            # names the file that has it.
            data, r = hygiene_case(
                "adr_base", "Closes #395\n",
                base_files={"docs/adr/0001-old.md": "# Old\n"},
                files={"docs/adr/0001-new.md": "# New\n"},
                message="Add an ADR\n\nCloses #395\n")
            refused(data, r, "ADR against the base", "docs/adr/0001-old.md")
            back_to_base()

            # An ADR number another open pull request adds refuses, and
            # the refusal names the file and the pull request.
            def other_open_pr(data: Path, head: str) -> None:
                (data / "open_prs.json").write_text(json.dumps(
                    [{"number": 9}]))
                (data / "open_pr_files_9.json").write_text(json.dumps([
                    {"filename": "docs/adr/0007-other.md", "status": "added"}]))

            data, r = hygiene_case(
                "adr_open_pr", "Closes #395\n",
                files={"docs/adr/0007-mine.md": "# Mine\n"},
                message="Add an ADR\n\nCloses #395\n",
                prepare=other_open_pr)
            refused(data, r, "ADR against another PR", "docs/adr/0007-other.md")
            if "#9" not in r.stderr:
                failures.append(
                    f"ADR against another PR did not name the pull "
                    f"request: {r.stderr!r}")
            back_to_base()

            # The ADR moves to another number; the check reads only the
            # files a pull request adds.
            data = tmp / "data_hygiene_adr_renumbered"
            data.mkdir()
            branch_commit({"docs/adr/0002-b.md": "# B\n"},
                          "Add an ADR\n\nCloses #395\n")
            rev("update-ref", "refs/remotes/origin/main", rev("rev-parse",
                                                              "HEAD"))
            subprocess.run(["git", "-C", str(worktree), "mv",
                            "docs/adr/0002-b.md", "docs/adr/0001-a.md"],
                           check=True)
            subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                            "-m", "Renumber the ADR\n\nCloses #395\n"],
                           check=True)
            install_fixtures(data, "all_pass", rev("rev-parse", "HEAD"),
                             branch, body="Closes #395\n")
            r = run_pr_ready(worktree, bin_dir, data)
            promoted(data, r, "ADR renumbered")
            back_to_base()

            # An open pull request listing that cannot be read refuses:
            # the check cannot see the other branches, so it cannot say
            # the ADR number is free.
            def open_prs_fail(data: Path, head: str) -> None:
                (data / "gh_open_prs_fail").write_text("")

            data, r = hygiene_case(
                "adr_open_pr_fail", "Closes #395\n",
                files={"docs/adr/0003-mine.md": "# Mine\n"},
                message="Add an ADR\n\nCloses #395\n",
                prepare=open_prs_fail)
            refused(data, r, "open PR listing failed", "could not read")
            back_to_base()

            # Every marker in the list is refused by name.
            for marker, body in (("WIP", "# What changed\n\nWIP: not yet.\n"),
                                 ("(draft)", "# What changed\n\n"
                                  "Still (draft) here.\n"),
                                 ("TBD", "# What changed\n\nTBD: later.\n")):
                data, r = hygiene_case(
                    f"marker_{marker.strip('()').lower()}", body)
                refused(data, r, f"body marker {marker}", marker)
                back_to_base()

            # The markers match as they are written: lower-case prose and
            # a branch named after one pass.
            data, r = hygiene_case(
                "marker_case",
                "# What changed\n\nThe todo list, and the wip-395 branch.\n")
            promoted(data, r, "body marker case")

            # A fence indented inside a list item, and an indented code
            # block, are code: a marker inside them is an example.
            data, r = hygiene_case(
                "marker_indented",
                "# What changed\n\n"
                "- a list item:\n\n"
                "    ```text\n"
                "    TODO: an example\n"
                "    ```\n\n"
                "An indented block:\n\n"
                "    an example:\n"
                "    WIP: an example\n")
            promoted(data, r, "body marker indented")

            # A heading over a subheading holds that subheading's text.
            data, r = hygiene_case(
                "heading_levels",
                "## Changes\n\n### Lane slots\n\nA slot.\n")
            promoted(data, r, "heading levels")

            # A body naming one of the issues its commit names passes,
            # even when the commit names more.
            data, r = hygiene_case(
                "issue_subset", "Closes #395\n",
                files={"notes.txt": "one\n"},
                message="Add the thing\n\nCloses #395\n\nRefs #41\n")
            promoted(data, r, "issue subset")
            back_to_base()

            # A changed file whose earlier version ended in a newline
            # loses it here, and that is the change's doing.
            data, r = hygiene_case(
                "newline_changed", "Closes #395\n",
                base_files={"notes.txt": "one\n"},
                files={"notes.txt": "one\ntwo"},
                message="Add the thing\n\nCloses #395\n")
            refused(data, r, "newline changed", "notes.txt")
            back_to_base()

            # A file that already lacked the newline keeps it: the change
            # did not take it away.
            data, r = hygiene_case(
                "newline_preexisting", "Closes #395\n",
                base_files={"notes.txt": "one\ntwo"},
                files={"notes.txt": "one\ntwo\nthree"},
                message="Add the thing\n\nCloses #395\n")
            promoted(data, r, "newline preexisting")
            back_to_base()

            # A repository marks a file as not text once, and the check
            # leaves it alone.
            data, r = hygiene_case(
                "newline_not_text", "Closes #395\n",
                files={".gitattributes": "notes.txt -text\n",
                       "notes.txt": "no newline here"},
                message="Add the thing\n\nCloses #395\n")
            promoted(data, r, "newline not text")
            back_to_base()

            # An empty file is left alone.
            data, r = hygiene_case(
                "newline_empty", "Closes #395\n",
                files={"empty.txt": ""},
                message="Add the thing\n\nCloses #395\n")
            promoted(data, r, "newline empty")
            back_to_base()

            # A symlink carries the path it points at, not text.
            symlink_head = branch_symlink(
                "notes.txt", "link.txt",
                "Add a symlink\n\nCloses #395\n")
            install_fixtures(data_dir("newline_symlink"), "all_pass",
                             symlink_head, branch, body="Closes #395\n")
            r = run_pr_ready(worktree, bin_dir,
                             data_dir("newline_symlink"))
            promoted(data_dir("newline_symlink"), r, "newline symlink")
            back_to_base()

            # A rename whose content is unchanged leaves the file's
            # ending as it was.
            rename_data = data_dir("newline_rename")
            rename_base = branch_commit({"old.txt": "no newline here"},
                                        "Add a file\n\nCloses #395\n")
            rev("update-ref", "refs/remotes/origin/main", rename_base)
            subprocess.run(["git", "-C", str(worktree), "mv", "old.txt",
                            "new.txt"], check=True)
            subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                            "-m", "Rename it\n\nCloses #395\n"], check=True)
            rename_head = rev("rev-parse", "HEAD")
            rename_data = data_dir("newline_rename")
            install_fixtures(rename_data, "all_pass", rename_head, branch,
                             body="Closes #395\n")
            r = run_pr_ready(worktree, bin_dir, rename_data)
            promoted(rename_data, r, "newline rename")
            back_to_base()

            # The pull request's own entry in the open pull request
            # listing collides with nothing.
            def own_pr(data: Path, head: str) -> None:
                (data / "open_prs.json").write_text(json.dumps(
                    [{"number": 42}]))
                (data / "open_pr_files_42.json").write_text(json.dumps([
                    {"filename": "docs/adr/0008-mine.md",
                     "status": "added"}]))

            data, r = hygiene_case(
                "adr_own_pr", "Closes #395\n",
                files={"docs/adr/0008-mine.md": "# Mine\n"},
                message="Add an ADR\n\nCloses #395\n",
                prepare=own_pr)
            promoted(data, r, "ADR against itself")
            log = data / "gh.log"
            asked = log.read_text() if log.exists() else ""
            if "/pulls/42/files" in asked:
                failures.append(
                    "ADR against itself: the check read the pull request's "
                    f"own files: {asked!r}")
            back_to_base()

            # The lower-numbered pull request keeps the number, so a newer
            # one blocks nothing.
            def newer_pr(data: Path, head: str) -> None:
                (data / "open_prs.json").write_text(json.dumps(
                    [{"number": 43}]))
                (data / "open_pr_files_43.json").write_text(json.dumps([
                    {"filename": "docs/adr/0009-other.md",
                     "status": "added"}]))

            data, r = hygiene_case(
                "adr_newer_pr", "Closes #395\n",
                files={"docs/adr/0009-mine.md": "# Mine\n"},
                message="Add an ADR\n\nCloses #395\n",
                prepare=newer_pr)
            promoted(data, r, "ADR against a newer PR")
            back_to_base()

            # A pull request stacked on another's branch carries the file
            # it inherited, and that is no collision.
            def inherited(data: Path, head: str) -> None:
                (data / "open_prs.json").write_text(json.dumps(
                    [{"number": 9}]))
                (data / "open_pr_files_9.json").write_text(json.dumps([
                    {"filename": "docs/adr/0007-mine.md",
                     "status": "added"}]))

            data, r = hygiene_case(
                "adr_inherited", "Closes #395\n",
                files={"docs/adr/0007-mine.md": "# Mine\n"},
                message="Add an ADR\n\nCloses #395\n",
                prepare=inherited)
            promoted(data, r, "ADR inherited from another PR")
            back_to_base()

            # The base moves on after the fork, and a file the branch
            # never touched is deleted there. The change is the fork
            # point's, so the file is no part of it.
            data = data_dir("merge_base")
            branch_commit({"legacy.txt": "legacy"},
                          "Add a legacy file\n\nCloses #395\n")
            fork = rev("rev-parse", "HEAD")
            branch_commit({"notes.txt": "one\n"},
                          "Add the thing\n\nCloses #395\n")
            head = rev("rev-parse", "HEAD")
            rev("reset", "-q", "--hard", fork)
            subprocess.run(["git", "-C", str(worktree), "rm", "-q",
                            "legacy.txt"], check=True)
            subprocess.run(["git", "-C", str(worktree), "commit", "-q",
                            "-m", "The base drops the file\n"], check=True)
            rev("update-ref", "refs/remotes/origin/main",
                rev("rev-parse", "HEAD"))
            rev("reset", "-q", "--hard", head)
            install_fixtures(data, "all_pass", head, branch,
                             body="Closes #395\n")
            r = run_pr_ready(worktree, bin_dir, data)
            promoted(data, r, "merge base")
            back_to_base()

            # A path that is no UTF-8 is a path a diff can carry, and
            # the check has to read it without crashing.
            data = data_dir("non_utf8")
            utf8_head = branch_commit_bytes(
                {b"odd\xffname.txt": b"one\n"},
                "Add a file\n\nCloses #395\n")
            install_fixtures(data, "all_pass", utf8_head, branch,
                             body="Closes #395\n")
            r = run_pr_ready(worktree, bin_dir, data)
            promoted(data, r, "a path that is no UTF-8")
            back_to_base()

            # A check that crashes says nothing about the change: the
            # run refuses on an empty answer.
            data = data_dir("crash")
            (data / "crash_python").write_text("")
            install_fixtures(data, "all_pass", oid, branch,
                             body="Closes #395\n")
            r = run_pr_ready(worktree, bin_dir, data)
            refused(data, r, "the check crashed",
                    "the change hygiene check crashed")
            back_to_base()

        except AssertionError as e:
            failures.append(f"unexpected assertion error: {e}")

    if failures:
        print("FAIL:")
        for f in failures:
            print(" -", f)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

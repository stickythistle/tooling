---
name: rust-iterate
description: Edit Rust locally, compile and unit-test it on the builder through `remote-task`, and push only once it is green. Use when implementing or fixing a Rust change, especially with no local `cargo`.
version: 2.0.0
metadata:
  hermes:
    tags: [software-engineering, rust, build, iterative-development]
    category: software-engineering
---

# Rust iterate (`rust-iterate`)

Write Rust, compile it on the builder, read the compiler, fix, repeat, then push
once it builds and its tests pass. This host has no `cargo`, so guessing at an
API and pushing to find out wastes CI runs. The compiler is the authority;
reach it before you push.

`remote-task WT -- cargo ARGS...` runs one cargo command on the builder the
repository's manifest names. It syncs `WT` to that tree, holds the tree's
lock, keeps the build cache warm between runs, and brings back the
`Cargo.lock` the builder resolved. Only `cargo` may follow `--`, and each
argument reaches cargo as one literal word: no pipes, `&&` or `VAR=` prefixes.
No database is set up, so sqlx query macros compile from the checked-in
`.sqlx` cache.

## The loop

Work inside a git worktree on a feature branch (a pushed feature branch does not
trigger CI; only `main` pushes and open PRs do, so iterate freely).
`WT` is the absolute path of your worktree; `CRATE` is the crate you changed
(e.g. `db`, `api-rest`).

**1. Edit** the source in `WT`.

**2. Compile** on the builder and read the errors:

```bash
remote-task "$WT" -- cargo check --workspace --all-targets 2>&1 | tail -60
```

The run's verdict is its last `==>` line. The first run on a tree compiles the
whole dependency graph (minutes); every run after is incremental. If there
are `error[...]` lines, fix them in `WT` and run it again. Do not go on until
the verdict is PASS.

**3. Unit-test** the crate once it compiles:

```bash
remote-task "$WT" -- cargo test -p "$CRATE" --lib 2>&1 | tail -60
```

`--lib` runs the crate's unit tests; tests that need a live database are left
for the bench gate and CI. A failing assertion means the code is wrong, not the
test: fix and return to step 2.

**4. Ship** only when steps 2 and 3 are both green: commit, push your branch, and
open or update the PR. CI then runs on code you have already compiled and
tested.

A run waits while another run of the same tree holds its lock, such as a
`gate-verify` bench; that is a queue, not a hang. In a Pi lane, give the
call a `timeout` long enough for a cold build and that wait.

## Known API traps (these compile in your head, not in rustc)

These are real mistakes that have shipped from here; the compiler catches them,
but avoiding them saves a round:

- `sqlx::PgPoolOptions` setters are **unprefixed**: `.max_connections(n)`, not
  `.with_max_connections(n)`.
- `PgPoolOptions::connect_lazy_with(opts)` returns a `Pool` **directly**, not a
  `Result` — do not `?` or `.map_err()` it. `connect_lazy(url)` (parsing a URL)
  does return a `Result`.
- Check a pool's health with `sqlx::query("SELECT 1").execute(&pool)`, not a
  non-existent `pool.connection()`.
- Build a pool from a URL with `PgPoolOptions::new().connect_lazy(url)`; the old
  `PgPool::builder().database_url(...)` was removed in sqlx 0.4.
- A `String` error does not satisfy `?` into `anyhow::Result`; convert it with
  `.map_err(anyhow::Error::msg)`.
- Axum handlers take state as `State(x): State<Arc<AppState>>` (destructured), so
  `x.pool` resolves; `state: State<...>` then `state.pool` does not.

## Cap the loop
Give a fix a few attempts, not infinite. If the same error resists three edits,
stop and report the exact compiler output and what you tried — a wrong guess
pushed as "done" is worse than an honest stuck.

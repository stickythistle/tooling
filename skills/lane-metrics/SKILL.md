---
name: lane-metrics
description: Measures a batch of lanes from the keeper's leases, the session logs, the proxy's usage.jsonl and the PRs, with bin/lane-metrics. Use after a batch, or before resizing a pool or changing how a model is briefed. Calls no model.
version: 1.0.0
metadata:
  hermes:
    tags: [lanes, measurement, quota, pools]
    category: software-development
---

# Lane metrics (`lane-metrics`)

Run it on the agent host, where the logs are:

    bin/lane-metrics --since 2026-11-29T02:00Z --until 2026-11-29T05:00Z --profile glm

`--since`/`--until` bound the leases (by creation), the session records
and the proxy's requests. Always give `--until`: without it the window
runs to now, and a rerun gives other numbers.

Save `--json` after a batch. Its `leases` and `prs` go back in through
`--leases FILE --prs FILE`. The keeper keeps only its latest leases, and
a PR's diff and reviews keep changing after the batch, so a later run
against the live sources measures something else.

## Reading the tables

| Table | Columns |
|---|---|
| Sessions | per lease: turns; provider errors by code (Pi only); longest run of consecutive errors (Pi's retries); peak context (input + cache read in one turn); active and waiting minutes (a gap over 2 minutes is waiting); test-only and CI-polling turns; test runs; last text ends with `==>` |
| In flight at send vs 429 | per model: requests by how many answered requests were running when each was sent (itself included when answered), and each row's 429 rate. The row where the rate jumps is the concurrency ceiling |
| 5-minute series | requests; 429s; latency p50/p90 of answered requests; output tokens per second; most in flight |
| Quota window | first request; first quota error (1308 or 1310); requests before it; quota reset |
| Pull requests, outcome by diff size | < 150, 150–300, > 300 lines: owner first-pass approvals out of PRs the owner judged; merges; the lanes' median turns, peak context and test runs |

## Traps

- `usage.jsonl` `time` is when the request arrived at the proxy, not
  when it completed. A request is in flight from `time` for
  `latency_ms`. The file is in completion order.
- z.AI's reset times and request ids are UTC+8. The tool converts them;
  a raw id like `20261129115722…` is 03:57:22Z.
- Pi retries 1302 (rate limit) but not 1308 (5-hour quota), so a quota
  stop looks like lanes going quiet, not like errors piling up. Before the
  first 1308, a 429 in `usage.jsonl` is a 1302. Older records carry no
  code.
- A script piped into a loop that runs `pi -p` loses its stdin to `pi`.
  Give `pi -p` `</dev/null`.
- The first-pass verdict is the owner account's first APPROVED or
  CHANGES_REQUESTED, not the merge state. The owner comes from
  `roles.toml` `[owners]`. Pass `--owner LOGIN` for a batch reviewed by
  an account the binding no longer maps.

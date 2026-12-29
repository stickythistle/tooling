#!/usr/bin/env bash
#   pi-lane.sh WINDOW MODEL SESSION_ID
# Starts a Pi lane in the current directory, a lane worktree. MODEL is
# provider/id; the provider is Pi's own configuration, and a metering proxy
# such as bakeoff-proxy is optional. Pi creates SESSION_ID's conversation on
# the first start and resumes it after.
set -euo pipefail
[[ $# -eq 3 ]] || { echo "usage: $0 WINDOW MODEL SESSION_ID" >&2; exit 2; }
NAME=pi-lane WINDOW=$1 MODEL=$2 SESSION=$3
HARNESS=$(cd -P -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
CHECKOUT=$(dirname -- "$HARNESS")
# shellcheck source=lane-start.sh
. "$HARNESS/lane-start.sh"
[[ -n $SESSION ]] || { echo "pi-lane: no session id" >&2; exit 2; }
SKILLS=()
for skill in "${LANE_SKILLS[@]}"; do SKILLS+=(--skill "$CHECKOUT/skills/$skill"); done
# --extension keeps Pi's providers and keys in its own agent directory.
exec pi --name "$WINDOW" --model "$MODEL" --session-id "$SESSION" \
  --extension "$HARNESS/policy.ts" --append-system-prompt "$HARNESS/lane-rules.md" "${SKILLS[@]}"

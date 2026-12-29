#!/usr/bin/env bash
#   claude-lane.sh WINDOW MODEL SESSION_ID
# Starts a Claude Code lane in the current directory, a lane worktree.
# SESSION_ID is 32 hex digits; Claude Code takes it as a dashed UUID, and
# resumes the transcript that id already has.
# The lanes' own CLAUDE_CONFIG_DIR holds their login, settings and skills,
# apart from the person's own.
set -euo pipefail
[[ $# -eq 3 ]] || { echo "usage: $0 WINDOW MODEL SESSION_ID" >&2; exit 2; }
NAME=claude-lane WINDOW=$1 MODEL=$2 SESSION=$3
HARNESS=$(cd -P -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
CHECKOUT=$(dirname -- "$HARNESS")
# shellcheck source=lane-start.sh
. "$HARNESS/lane-start.sh"
[[ $SESSION =~ ^[0-9a-f]{32}$ ]] || { echo "claude-lane: session id '$SESSION' is not 32 hex digits" >&2; exit 2; }
ID=${SESSION:0:8}-${SESSION:8:4}-${SESSION:12:4}-${SESSION:16:4}-${SESSION:20:12}
export CLAUDE_CONFIG_DIR=${AGENT_STATE_DIR:-$HOME/.local/state/agent-tools}/claude-lane
mkdir -p "$CLAUDE_CONFIG_DIR/skills"
# A skill directory that is not a link is the person's own, and is kept.
for skill in "${LANE_SKILLS[@]}"; do
  link=$CLAUDE_CONFIG_DIR/skills/$skill
  if [[ -L $link || ! -e $link ]]; then ln -sfn "$CHECKOUT/skills/$skill" "$link"; fi
done
# A new worktree opens on the folder-trust dialog, and trusting a parent
# does not cover it, so the worktree is marked trusted before the start. The
# lock keeps two lanes starting at once from losing each other's entry.
(
  flock 9
  python3 - "$CLAUDE_CONFIG_DIR/.claude.json" "$PWD" <<'PY'
import json, os, sys, tempfile
path, tree = sys.argv[1:]
try:
    with open(path, encoding="utf-8") as f:
        state = json.load(f)
except FileNotFoundError:
    state = {}
state.setdefault("projects", {}).setdefault(tree, {})["hasTrustDialogAccepted"] = True
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(state, f, indent=2)
os.replace(tmp, path)
PY
) 9>"$CLAUDE_CONFIG_DIR/.claude-lane.lock"
if compgen -G "$CLAUDE_CONFIG_DIR/projects/*/$ID.jsonl" >/dev/null; then
  SESSION_ARGS=(--resume "$ID")
else
  SESSION_ARGS=(--session-id "$ID")
fi
exec claude --model "$MODEL" --permission-mode auto --name "$WINDOW" \
  --append-system-prompt "$(<"$HARNESS/lane-rules.md")" "${SESSION_ARGS[@]}"

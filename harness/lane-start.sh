# Sourced by the launchers here, with NAME, CHECKOUT and MODEL set.
# Every lane counts in its pool, so none starts outside a lease.
if [[ -z ${LANE_LEASE:-} ]]; then
  echo "$NAME: no lease: start lanes with \`lane spawn\` (or resume with \`lane resume\`)" >&2
  exit 2
elif ! "$CHECKOUT/bin/lane" check "$LANE_LEASE" >/dev/null; then
  echo "$NAME: lease $LANE_LEASE is not live; start lanes with \`lane spawn\`" >&2
  exit 2
fi
# An empty or unfilled MODEL would start the harness on its own default.
[[ $MODEL =~ ^[A-Za-z0-9][A-Za-z0-9._:/@-]*$ ]] || {
  echo "$NAME: '$MODEL' is not a model name: set harness_model on the profile" >&2; exit 2; }
# The tmux server hands lanes a bare PATH.
export PATH="$HOME/.local/bin:$HOME/bin:$CHECKOUT/bin:$PATH"
# A repo whose manifest names a builder compiles there, so the lane gets the
# rustc wrapper that refuses a local compile.
# shellcheck source=../lib/common.sh
. "$CHECKOUT/lib/common.sh"
export_lane_build_env "$PWD"
LANE_SKILLS=(swe-updater swe-tester swe-review-fix brief condense-prose rust-iterate)

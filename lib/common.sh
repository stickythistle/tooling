# Sourced by every tool in bin/.

# Sourced here rather than left to the shell profile, so cron jobs and agent
# subprocesses get the values too.
ENV_FILE=${TOOLS_ENV:-$HOME/.config/agent-tools/env}
# An if, not `[ -r ] &&`: under `set -e` the && chain returns 1 when the file is
# absent and takes the whole script with it.
if [ -r "$ENV_FILE" ]; then
	# shellcheck source=/dev/null
	. "$ENV_FILE"
fi
# A lane and every tool it runs must find the same records from whatever
# directory each one runs in, which only an absolute path guarantees.
case "${AGENT_STATE_DIR:-/}" in
/*) ;;
*)
	echo "AGENT_STATE_DIR must be an absolute path, not '$AGENT_STATE_DIR'" >&2
	exit 2
	;;
esac

# -P: bin/ is reached through a symlink, and a logical cd resolves ../lib
# against the link and lands outside the checkout.
TOOLS_LIB=$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# ----- skills -----------------------------------------------------------
#
# A lane dispatches skills by name, and the agent resolves each name from
# the profile's own tree. Two copies of a skill are compared by the content
# of the skill directory.

# The `version:` field of a skill file, or empty when there is none. It
# labels a skill for a human. It never decides whether two copies match.
skill_version() {
	local file="$1"
	[ -r "$file" ] || return 0
	sed -n 's/^version:[[:space:]]*//p' "$file" | head -1 | tr -d '"'"'"' \r'
}

# The digest of a skill directory: the hash of every file under it, by
# path. File names are part of the digest because a skill's references and
# scripts are part of what the lane loads.
skill_digest() {
	local dir="$1"
	[ -d "$dir" ] || return 0
	(
		cd "$dir" || exit 1
		find . -type f ! -name '*.pyc' ! -path '*/__pycache__/*' -print0 \
			| LC_ALL=C sort -z \
			| xargs -0 -r sha256sum
	) | sha256sum | cut -d' ' -f1
}

# The root home of the agent: the directory that holds `skills/` and
# `profiles/`. The layout is:
#   <root>/skills                    the root tree
#   <root>/profiles/<p>/skills       a profile's tree
#
# HERMES_HOME names whichever home is active.
hermes_root_home() {
	local hh="${HERMES_HOME:-}"
	if [ -z "$hh" ]; then
		printf '%s\n' "$HOME/.hermes"
		return 0
	fi
	if [ -d "$hh/skills" ]; then
		# HERMES_HOME is the root home itself: it holds the skills tree
		# every profile inherits from. Checked before the profiles
		# directory, because a home can hold both.
		printf '%s\n' "$hh"
		return 0
	fi
	if [ -d "$hh/profiles" ]; then
		printf '%s\n' "$hh"
		return 0
	fi
	# HERMES_HOME is a profile home: <root>/profiles/<p>.
	printf '%s\n' "$(dirname "$(dirname "$hh")")"
}

# The skills tree of a profile, or of the root tree when the profile is
# empty.
skills_tree() {
	local profile="$1"
	if [ -z "$profile" ]; then
		printf '%s/skills\n' "$(hermes_root_home)"
		return 0
	fi
	# The profile's own home, when HERMES_HOME is it.
	local hh="${HERMES_HOME:-}"
	if [ -n "$hh" ] && [ "$(basename "$hh")" = "$profile" ] && [ ! -d "$hh/profiles" ] && [ -d "$hh/skills" ]; then
		printf '%s/skills\n' "$hh"
		return 0
	fi
	printf '%s/profiles/%s/skills\n' "$(hermes_root_home)" "$profile"
}

# The directory a tree keeps a skill in, or empty when the tree carries
# no copy.
#
# The repository keeps `skills/<name>/`. Agent trees keep
# `skills/<category>/<name>/`. The search walks the whole tree.
#
# A live copy wins over an archived one. The archived copy sorts first,
# so taking the first match would aim the check and the sync at it and
# leave the live one stale. The archive is used only when it is the tree's
# sole copy.
find_skill_dir() {
	local tree="$1" name="$2" hit archived=""
	[ -d "$tree" ] || return 0
	# `find`, not a glob. A glob skips dot-prefixed entries. `.archive/`
	# is where an operator files a skill.
	while IFS= read -r hit; do
		[ -r "$hit/SKILL.md" ] || continue
		case "$hit" in
		*/.archive/*) [ -n "$archived" ] || archived="$hit" ;;
		*) printf '%s\n' "$hit"; return 0 ;;
		esac
	done < <(find "$tree" -mindepth 1 -maxdepth 3 -type d -name "$name" 2>/dev/null | LC_ALL=C sort)
	[ -n "$archived" ] && printf '%s\n' "$archived"
	return 0
}

# The path of a skill's SKILL.md inside a tree, or empty when the tree
# carries no such skill.
find_skill_file() {
	local tree="$1" name="$2" dir
	dir=$(find_skill_dir "$tree" "$name")
	[ -n "$dir" ] || return 0
	printf '%s/SKILL.md\n' "$dir"
}

# The version of a skill in a tree, or empty when the tree carries no
# such skill or the skill carries no version.
tree_skill_version() {
	local tree="$1" name="$2" file
	file=$(find_skill_file "$tree" "$name")
	[ -n "$file" ] || return 0
	skill_version "$file"
}

# The version of a skill in the repository, or empty when the repository
# ships it without a version.
repo_skill_version() {
	local repo="$1" name="$2"
	tree_skill_version "$repo/skills" "$name"
}

# `check_skill_versions <repo> <profile> <name...>`: refuse when a
# dispatched skill's installed copy differs from the repository's copy.
#
# A mismatch stops the run before it starts, naming the skill and what
# differs. A copy the tree never carried is a mismatch too: the lane
# dispatches a skill the agent cannot load. A skill the repository leaves
# out is left alone.
#
# The names arrive as one comma-separated list. The agent splits it and
# trims each name. The check trims and drops empties the same way.
#
# Prints one line per mismatch and returns 1 when there was one.
check_skill_versions() {
	local repo="$1" profile="$2"
	shift 2
	local name repo_dir tree_dir repo_digest tree_digest tree
	local failed=0
	tree=$(skills_tree "$profile")
	for name in "$@"; do
		name=$(printf '%s' "$name" | tr -d '[:space:]')
		[ -n "$name" ] || continue
		repo_dir=$(find_skill_dir "$repo/skills" "$name")
		# The repository ships no such skill. There is nothing to be out
		# of date with.
		[ -n "$repo_dir" ] || continue
		tree_dir=$(find_skill_dir "$tree" "$name")
		if [ -z "$tree_dir" ]; then
			echo "skill '$name' is not installed in ${profile:-the root tree}" >&2
			echo "  the lane would load no rules for it; run hermes-skills-sync to install the repository's version" >&2
			failed=1
			continue
		fi
		repo_digest=$(skill_digest "$repo_dir")
		tree_digest=$(skill_digest "$tree_dir")
		[ -n "$repo_digest" ] && [ "$repo_digest" = "$tree_digest" ] && continue
		echo "skill '$name' in ${profile:-the root tree} is not the repository's copy" >&2
		echo "  the lane would run the old rules; run hermes-skills-sync to install the repository's version" >&2
		failed=1
	done
	[ "$failed" -eq 0 ] || return 1
	return 0
}

# `manifest <repo> <query> [default]`. Without a default a missing field is
# fatal, which is the right outcome for a gate that would otherwise guess.
manifest() { python3 "$TOOLS_LIB/manifest.py" "$@"; }

# Turn any string into a portable env-var suffix: upper case, with every
# non-alphanumeric collapsed to a single underscore. A repo like "owner/name"
# becomes OWNER_NAME, matching what an env var holding a path expects.
env_name() { printf '%s' "$1" | tr '[:lower:]' '[:upper:]' | tr -c '[:alnum:]' '_' | tr -s '_'; }

# `profile_name_ok` -- whether a profile name may be used as one component
# of a path or a git ref.
#
# A profile name goes into a branch, a worktree path and a lock file, so
# it has to be one path component and one git ref component at once.
#
# Sanitising it would map two different profiles onto the same name --
# `review.a` and `reviewa` both become `reviewa` -- and they would then
# share a branch, a worktree and a slot lock. So the name is checked.
profile_name_ok() { # <profile>
	[[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]
}

# Roles are named for what a host can do, so a project asks for `cluster` and
# never for anyone's hostname.
#
# A lane is an alternative builder: REMOTE_LANE selects HOST_BUILDER_<LANE>
# and leaves every other role alone. There is no fallback, because the env file
# above may set HOST_BUILDER unconditionally, and falling back would send a
# lane's build to the default host silently.
host_for() {
	local var
	var="HOST_$(env_name "$1")"
	if [ "$1" = builder ] && [ -n "${REMOTE_LANE:-}" ]; then
		var="${var}_$(env_name "$REMOTE_LANE")"
	fi
	if [ -z "${!var:-}" ]; then
		echo "set $var to an ssh target for the '$1' role (see hosts.env.example)" >&2
		return 1
	fi
	printf '%s' "${!var}"
}

# How long anything waits for the reap lock before giving up and saying so.
# The lock is held only around an rm, so seconds suffice; the deadline exists
# so a prune never queues behind a build again.
REAP_LOCK_WAIT=300

# Builders whose memory comes from one pool share a dispatch lock. A lane
# without LANE_POOL_<LANE> shares it too: a wrong shared lock costs
# parallelism, a wrong private one costs the protection the lock exists for.
lock_for() {
	local var pool=build
	if [ -n "${REMOTE_TASK_LOCK:-}" ]; then
		printf '%s' "$REMOTE_TASK_LOCK"
		return
	fi
	if [ -n "${REMOTE_LANE:-}" ]; then
		var="LANE_POOL_$(env_name "$REMOTE_LANE")"
		pool=${!var:-build}
	fi
	printf '%s' "$HOME/.local/state/agent-tools/$pool.lock"
}

# A project that declares a builder task compiles there, so its lanes are
# refused a local rustc.
export_lane_build_env() {
	local roles
	roles=$(manifest "$1" roles 2>/dev/null) || return 0
	case " $roles " in
	*" builder "*) export RUSTC_WRAPPER="$TOOLS_LIB/lane-rustc" ;;
	esac
}

# Bench slots for the builder in force: BUILDER_SLOTS_<LANE> for a lane,
# BUILDER_SLOTS for the default builder, 1 when neither is set. A lane
# never inherits the default's count. Bad input refuses: a silent 1
# oversubscribes the host.
builder_slots() {
	local var n
	if [ -n "${REMOTE_LANE:-}" ]; then
		var="BUILDER_SLOTS_$(env_name "$REMOTE_LANE")"
		n=${!var:-}
	else
		var=BUILDER_SLOTS
		n=${BUILDER_SLOTS:-}
	fi
	[ -n "$n" ] || { printf '1\n'; return 0; }
	if ! [[ "$n" =~ ^[1-9][0-9]*$ ]]; then
		echo "builder_slots: $var must be a positive integer, got '$n'" >&2
		return 1
	fi
	printf '%s\n' "$n"
}

# The lock file of pool slot <k>. Slot 0 is the pool's own lock path, so one
# slot locks exactly where it always did; slot k>0 sits beside it, shared by
# every pool of that name.
slot_lock_path() { # <pool lock path> <k>
	local base=$1 k=$2
	if [ "$k" = 0 ]; then
		printf '%s\n' "$base"
		return
	fi
	printf '%s/%s.slot.%d.lock\n' "$(dirname "$base")" "$(basename "$base" .lock)" "$k"
}

# Runs of one tree share one bench directory and one database, so they queue
# on their own lock beside the pool's slots. Sets TREE_LOCK and treefd; the
# wait uses the caller's LOCK_WAIT deadline, with the reason in FAIL_REASON.
acquire_tree_lock() { # <tree name> <pool directory>
	local tree=$1 dir=$2
	TREE_LOCK="$dir/tree-$tree.lock"
	mkdir -p "$dir"
	if ! exec {treefd}>"$TREE_LOCK"; then
		FAIL_REASON="cannot open local lock $TREE_LOCK"
		return 1
	fi
	if ! flock -w "${LOCK_WAIT:-7200}" "$treefd"; then
		FAIL_REASON="timed out after ${LOCK_WAIT:-7200}s waiting on local lock $TREE_LOCK"
		return 1
	fi
}

# `pick_builder_lane <tree>` returns 0 holding an idle lane's pool slot,
# with REMOTE_LANE, BUILD_LOCK and lockfd set; 1 all busy; 2 an unopenable
# lock. The tree's last lane goes first: moving a tree costs a cold compile.
pick_builder_lane() {
	local tree=$1 lane last deadline n k lock lanes=()
	local record="$HOME/.local/state/agent-tools/builder-lane/$tree"
	read -ra lanes <<<"$BUILDER_LANES"
	last=$(cat "$record" 2>/dev/null || true)
	if [ -n "$last" ] && [[ " ${lanes[*]} " == *" $last "* ]]; then
		lanes=("$last" "${lanes[@]}")
	fi
	mkdir -p "$(dirname "$record")"
	deadline=$((SECONDS + LOCK_WAIT))
	while :; do
		for lane in "${lanes[@]}"; do
			REMOTE_LANE=$lane
			BUILD_LOCK=$(lock_for)
			mkdir -p "$(dirname "$BUILD_LOCK")" || return 2
			n=$(builder_slots) || return 2
			for ((k = 0; k < n; k++)); do
				lock=$(slot_lock_path "$BUILD_LOCK" "$k")
				exec {lockfd}>"$lock" || return 2
				if flock -n "$lockfd"; then
						BUILD_LOCK=$lock
						printf '%s\n' "$lane" >"$record"
						return 0
					fi
					exec {lockfd}>&-
			done
		done
		[ "$SECONDS" -lt "$deadline" ] || return 1
		sleep "${PICK_LANE_POLL:-10}"
	done
}

# A non-interactive ssh reads no profile, so a version manager that puts tools on
# PATH from an interactive shell puts nothing there. Override for a host that
# keeps its shims elsewhere.
# The dollars stay literal here and expand on the far side: these name the
# remote account's home and the remote PATH, and expanding them locally sends
# this machine's paths to a host that has none of them.
: "${REMOTE_PATH:=\$HOME/.local/share/mise/shims:\$HOME/.local/bin:\$PATH}"

# A stable per-tree name for remote directories and databases, so two branches
# never share one.
tree_name() { basename "$1" | tr -c 'A-Za-z0-9_' '_' | tr -s '_' | sed 's/_$//'; }

# `--` so a caller-supplied path beginning with a dash is a directory,
# not an option cluster: `cd -foo` is `cd: -f: invalid option`, an error
# that names neither the path nor the tool that misread it.
repo_root() { (cd -- "${1:-$PWD}" && git rev-parse --show-toplevel); }

# The identity a lane's commits must carry: the operator's role binding,
# read through lib/roles.py. The binding names it per repository, and a
# repository whose commits carry a sign-off names the signer.

# The worktree's user.name and user.email are never consulted: a host
# whose identity is wrong would pin every lane to it and pass its own
# check.
lane_expected_identity() { # [repo] -> stdout: "<name>|<email>"
	# The three assignments are declared local: the eval must not leave a
	# role behind in the caller's scope.
	local IMPLEMENTER_LOGINS COMMENT_FREE LANE_GIT_NAME LANE_GIT_EMAIL
	local bindings name email
	if ! bindings=$(roles_bindings "$@"); then
		return 1
	fi
	eval "$bindings"
	name="${LANE_GIT_NAME:-}" email="${LANE_GIT_EMAIL:-}"
	if [ -z "$name" ] || [ -z "$email" ]; then
		echo "cannot pin lane identity: the role binding names no name and email" >&2
		return 1
	fi
	printf '%s|%s\n' "$name" "$email"
}

# The operator's role bindings, as shell assignments.
#
# lib/roles.py prints them the way lib/manifest.py prints a gate's:
# quoted for `eval`. A binding that cannot be read exits non-zero with
# its message on stderr, and the caller stops on it.
roles_bindings() { # [repo]
	python3 "$TOOLS_LIB/roles.py" shell "$@"
}

# The repository a checkout belongs to: owner/name, from its origin
# remote. Without that remote the binding answers with the default
# identity.
lane_repo_slug() { # <worktree>
	local wt="$1" url rest owner name
	[ -n "$wt" ] || return 0
	url=$(git -C "$wt" remote get-url origin 2>/dev/null) || return 0
	url=${url%.git}
	case "$url" in
	*://*) url=${url#*://}; url=${url#*/} ;;
	esac
	url=${url##*:}
	url=${url#/}
	case "$url" in
	*/*) ;;
	*) return 0 ;;
	esac
	rest=${url%/*}
	name=${url##*/}
	owner=${rest##*/}
	[ -n "$owner" ] || return 0
	printf '%s/%s' "$owner" "$name"
}

# Resolve the lane identity and export it as the env vars git reads
# before user.name / user.email. Env vars win over `-c user.name=...`
# and the worktree config, so the common case lands authored by the
# expected identity. `--author` and `GIT_AUTHOR_NAME=...` on the
# agent's command line bypass this; the verifier is the backstop.
export_lane_identity_env() { # [repo]
	local identity name email
	identity=$(lane_expected_identity "$@") || return $?
	name=${identity%%|*}
	email=${identity##*|}
	export GIT_AUTHOR_NAME="$name"
	export GIT_AUTHOR_EMAIL="$email"
	export GIT_COMMITTER_NAME="$name"
	export GIT_COMMITTER_EMAIL="$email"
}

# For each commit the lane added between BASE and HEAD, check that the
# author and committer match the expected identity. When they don't,
# re-author the lane's own commits, or refuse if LANE_GIT_IDENTITY=refuse.
# Each rewrite is logged to stderr and, when a handover path is given,
# appended to the handover.
#
# Returns 0 when every lane commit matches, otherwise non-zero:
#   1  identity mismatch in refuse mode;
#   2  base the lane rewrote out of ancestry (HEAD no longer carries
#      the base as an ancestor);
#   3  base does not resolve in the worktree;
#   4  the rewrite changed the tree (the old head is restored);
#   5  the rewrite could not start.
# BASE is read with `git -C`, not interpolated, so a sha is exact.
#
# The ancestry check is the first thing: a lane that amended the base
# makes HEAD no longer carry BASE as an ancestor, and replaying onto
# the original base would look like a clean fast-forward.
#
# The remote default branch, or nothing. The remote's HEAD is the
# canonical answer, and origin/main is the fallback for a clone that
# has no HEAD set.
lane_default_branch() { # <worktree> [default_branch]
	local wt="$1" default="${2:-}"
	if [ -z "$default" ]; then
		default=$(git -C "$wt" symbolic-ref --quiet --short \
			refs/remotes/origin/HEAD 2>/dev/null || echo "")
	fi
	if [ -z "$default" ] && git -C "$wt" rev-parse --verify --quiet \
			"origin/main" >/dev/null 2>&1; then
		default="origin/main"
	fi
	printf '%s' "$default"
}

# The `--not <default>` arguments for a log over the lane's own commits.
#
# Only a default branch that resolves is excluded: a ref that does not
# exist would make every log call fail, and a check that cannot run
# must not look like a check that passed.
lane_default_exclusion() { # <worktree> [default_branch]
	local wt="$1" default
	default=$(lane_default_branch "$wt" "${2:-}")
	if [ -n "$default" ] && git -C "$wt" rev-parse --verify --quiet \
			"$default" >/dev/null 2>&1; then
		printf -- '--not\n%s\n' "$default"
	fi
}

# The commits the lane is responsible for: the ones on its own
# first-parent chain, minus the ones the remote default branch already
# has. Both halves are needed, and they cover different mistakes:
#
#   --first-parent  A merge's second parent is somebody else's commits.
#     A lane whose job is to merge a branch with foreign authors pulls
#     thousands of commits into the range, and every one of them fails
#     the identity check.
#
#   --not <default>  A lane that rebased onto a newer default branch
#     picks up that branch's commits, which land in the range on the
#     first-parent chain. Re-authoring them gives the branch rewritten
#     copies of commits already on main -- the same tree, new shas, and
#     a history duplicated on the pull request.
lane_own_commits() { # <worktree> <base> [default_branch]
	local wt="$1" base="$2" not_args=()
	mapfile -t not_args < <(lane_default_exclusion "$wt" "${3:-}")
	# --reverse puts the commits oldest-first: the rewrite below
	# rebuilds each commit with its parents looked up in the set of the
	# ones already rewritten, so a parent must be rewritten before its
	# child.
	git -C "$wt" log --reverse --first-parent --format='%H' "$base..HEAD" \
		"${not_args[@]}"
}

verify_lane_identity() { # <worktree> <base> [handover_path] [default_branch]
	local wt="$1" base="$2" handover="${3:-}" default="${4:-}"
	local identity name email old_head new_head mismatch=0 rewrites=() rc=0 base_sha head_sha
	# The base must resolve to a sha; refusing is the only safe answer
	# when it does not (a typo, a branch not pushed yet).
	if ! base_sha=$(git -C "$wt" rev-parse --verify "$base" 2>/dev/null); then
		echo "refusing: base '$base' does not resolve in $wt" >&2
		return 3
	fi
	head_sha=$(git -C "$wt" rev-parse HEAD)
	# Nothing to check: a lane that exited at BASE did not commit.
	# An empty range makes `git log` print an error, so the comparison
	# below treats it as a no-op.
	[ "$base_sha" = "$head_sha" ] && return 0
	# A lane that amended or rebased the base is rewritten history.
	# The verifier must not launder that into a clean fast-forward by
	# replaying the rewritten commit onto the original base.
	if ! git -C "$wt" merge-base --is-ancestor "$base_sha" HEAD; then
		echo "refusing: base $base_sha is not an ancestor of $head_sha in $wt (history rewritten)" >&2
		return 2
	fi
	identity=$(lane_expected_identity "$(lane_repo_slug "$wt")") || return 1
	name=${identity%%|*}
	email=${identity##*|}
	# The lane's own commits, computed once and used for both the check
	# and the rewrite below. The two must agree, or the verifier would
	# refuse to fix a commit it is not allowed to touch, or touch a
	# commit it did not check.
	local -a own=()
	mapfile -t own < <(lane_own_commits "$wt" "$base" "$default")
	if [ "${#own[@]}" -eq 0 ]; then
		# The lane's range has no commits of its own: it committed
		# nothing, or its whole range is the default branch's (a pure
		# rebase). Returning here also keeps the `git log --no-walk`
		# below from being called with no commit arguments, which would
		# otherwise default to HEAD.
		return 0
	fi
	# Format %x1f separates the fields so the parsing below is
	# straightforward; `name <email>` alone could collide with a name
	# that contains ` <`.
	# The check runs over `own` -- the same set the rewrite runs over
	# below -- so the two cannot disagree about whose commits are in
	# scope. `--no-walk` keeps the log to exactly those commits.
	local check_sha
	while IFS=$'\x1f' read -r check_sha a_name a_email c_name c_email; do
		[ -z "$check_sha" ] && continue
		if [ "$a_name" != "$name" ] || [ "$a_email" != "$email" ] \
			|| [ "$c_name" != "$name" ] || [ "$c_email" != "$email" ]; then
			mismatch=1
			if [ "${LANE_GIT_IDENTITY:-}" = refuse ]; then
				echo "refusing: commit $check_sha has author '$a_name <$a_email>' / committer '$c_name <$c_email>', expected '$name <$email>'" >&2
				return 1
			fi
			break
		fi
	done < <(git -C "$wt" log --no-walk --format='%H%x1f%an%x1f%ae%x1f%cn%x1f%ce' "${own[@]}")
	if [ "$mismatch" = 0 ]; then return 0; fi
	old_head=$(git -C "$wt" rev-parse HEAD)
	# The pinned identity is scoped to the rewrite alone
	# (`env GIT_AUTHOR_NAME=… git …`) rather than exported into this
	# function's caller: exporting would leak into the calling shell
	# and every subprocess that follows (the gate, the push).
	#
	# The rewrite rebuilds the lane's own commits and nothing else. A
	# rebase is the wrong tool here, for two reasons:
	#
	#   It rewrites everything it replays. A lane that rebased onto a
	#   newer default branch has that branch's commits in the range, and
	#   a rebase gives them new shas: the branch ends up carrying
	#   rewritten copies of commits already on main, and a later merge
	#   duplicates main's history on the pull request.
	#
	#   It drops merges. A plain `git rebase` flattens a merge, so a
	#   lane whose job was to merge a branch with foreign authors would
	#   have its merge undone by the verifier that was supposed to be
	#   checking it.
	#
	# `git commit-tree` rebuilds one commit at a time: the same tree,
	# the same message, the same parents, and the identity the caller
	# expects. A commit's sha covers its parents, so a rewritten
	# commit's children are rebuilt with the new parent -- which is
	# why the commits are rewritten oldest first and each one's parents
	# are looked up in the map of the ones already rewritten.
	local -a rewritten=() mapped=()
	local old new tree message parent parents_arg commit_sha
	local -A parent_map=()
	for commit_sha in "${own[@]}"; do
		tree=$(git -C "$wt" rev-parse "$commit_sha^{tree}") || return 5
		message=$(git -C "$wt" log -1 --format=%B "$commit_sha")
		parents_arg=()
		for parent in $(git -C "$wt" log -1 --format=%P "$commit_sha"); do
			parents_arg+=(-p "${parent_map[$parent]:-$parent}")
		done
		if ! new=$(printf '%s' "$message" | env GIT_AUTHOR_NAME="$name" \
				GIT_AUTHOR_EMAIL="$email" GIT_COMMITTER_NAME="$name" \
				GIT_COMMITTER_EMAIL="$email" \
				git -C "$wt" commit-tree "$tree" "${parents_arg[@]}"); then
			echo "refusing: could not re-author commit $commit_sha in $wt" >&2
			return 5
		fi
		parent_map["$commit_sha"]="$new"
		rewritten+=("$new")
		mapped+=("$commit_sha")
	done
	new_head="${parent_map[$old_head]:-$old_head}"
	if [ "$new_head" = "$old_head" ]; then
		echo "refusing: the re-author produced no new commit in $wt" >&2
		return 5
	fi
	# The branch moves to the rewritten head. The tree is the same by
	# construction -- every commit was rebuilt with its own tree -- so
	# this is a ref update and not a checkout.
	if ! git -C "$wt" update-ref HEAD "$new_head" "$old_head"; then
		echo "refusing: could not move $wt to the re-authored head" >&2
		return 5
	fi
	# Trees must be byte-identical: the rewrite is a re-author, not
	# a redraft. A non-empty diff means something went wrong that we
	# cannot safely hand the expected identity for; restore the old
	# head and refuse.
	if [ -n "$(git -C "$wt" diff "$old_head" "$new_head")" ]; then
		git -C "$wt" update-ref HEAD "$old_head" "$new_head" || true
		echo "refusing: re-author in $wt changed the tree; restored $old_head" >&2
		return 4
	fi
	# Record each rewritten commit (old sha -> new sha) so a reader of
	# the run directory knows the branch was rewritten. The pair is
	# by position, because the rewritten commit has new parents and is
	# otherwise indistinguishable from the old.
	local i
	for ((i = 0; i < ${#mapped[@]}; i++)); do
		# Sanity: lengths must match; otherwise the rewrite dropped a
		# commit (an unlikely failure mode, but the cost of catching it
		# is one line and the cost of missing it is a silent rewrite
		# that produced a different shape).
		[ $i -lt ${#rewritten[@]} ] || break
		rewrites+=("${mapped[$i]} -> ${rewritten[$i]}")
	done
	for r in "${rewrites[@]}"; do
		echo "re-authored: $r" >&2
		if [ -n "$handover" ]; then
			# Append: the handover may already exist with its own
			# content, and the verifier writer who rotates through
			# rounds must see every rewrite, not just the last.
			printf '%s\n' "- re-authored: $r" >>"$handover"
		fi
	done
	return 0
}

# Returns holding a review slot for PROFILE on fd 9, waiting for one first.
# The wait sits outside the review's timeout, because a review queued inside a
# single-slot model server spends its timeout waiting and dies having written
# nothing. The caller closes fd 9, and passes `9>&-` to anything it spawns, or
# that process holds the slot for its whole life.
# The state directory, because a lane sets its own TMPDIR.
acquire_review_slot() {
	local profile="$1" slots_var slots lock i dir printed=0
	slots_var="REVIEW_SLOTS_$(env_name "$profile")"
	slots=${!slots_var:-1}
	dir="${AGENT_STATE_DIR:-$HOME/.local/state/agent-tools}"
	mkdir -p "$dir"
	# The lock file is a path, so the profile name is one component of
	# it. The name is used as it is given.
	while true; do
		for ((i = 1; i <= slots; i++)); do
			lock="$dir/hermes-review-${profile}-${i}.lock"
			exec 9>"$lock"
			if flock -n 9; then
				return 0
			fi
			exec 9>&-
		done
		if [ "$printed" -eq 0 ]; then
			echo "waiting for a review slot on profile $profile (have $slots)" >&2
			printed=1
		fi
		sleep 2
	done
}

# Returns holding the lock for PROFILE's GPU group (GPU_GROUP_<PROFILE>, or
# GPU_GROUP_DEFAULT for the root profile) on fd 8, or holding nothing when no
# group is set. Two models sharing GPUs swap on every alternating call, so
# their callers queue here instead, outside their timeouts. Closing fd 8
# releases it.
acquire_gpu_lock() {
	local profile="$1" var group dir printed=0
	var="GPU_GROUP_$(env_name "${profile:-DEFAULT}")"
	group="${!var:-}"
	[ -z "$group" ] && return 0
	dir="${AGENT_STATE_DIR:-$HOME/.local/state/agent-tools}"
	mkdir -p "$dir"
	while true; do
		exec 8>"$dir/gpu-$group.lock"
		if flock -n 8; then
			return 0
		fi
		exec 8>&-
		if [ "$printed" -eq 0 ]; then
			echo "waiting for GPU group $group (profile $profile)" >&2
			printed=1
		fi
		sleep 2
	done
}

# The explicit value, then REVIEW_TIMEOUT_<PROFILE>, then HERMES_REVIEW_TIMEOUT,
# then 900. A caller passes the explicit value only when its own --timeout was
# given: forwarding its default would silently outrank the per-profile value.
review_timeout_for() {
	local profile="$1" explicit="${2:-}" var
	if [ -n "$explicit" ]; then
		printf '%s\n' "$explicit"
		return
	fi
	var="REVIEW_TIMEOUT_$(env_name "$profile")"
	if [ -n "${!var:-}" ]; then
		printf '%s\n' "${!var}"
		return
	fi
	printf '%s\n' "${HERMES_REVIEW_TIMEOUT:-900}"
}

# `hermes_query <agent_cmd> <prompt_file> <out_stdout> <out_stderr> [args...]`
# runs the agent CLI with `chat --query-file FILE --oneshot -Q` and writes
# stdout/stderr to the given paths. The prompt is read from a file the
# caller owns (never an argv string), so a 200 KB brief with quotes, $(...)
# and backticks survives intact instead of bumping into MAX_ARG_STRLEN.
#
# Argument convention. `<agent_cmd>` is a single string the helper
# word-splits itself; the helper adds nothing to the agent's argv
# (no -m, no chat). The remaining args after the four positionals are
# split on the `--` sentinel:
#
#   hermes_query "AGENT_CMD" PROMPT OUT ERR -p PROFILE -- --skills X --yolo
#
# Everything before `--` is pre-chat (profile / model overrides) and goes
# before the literal `chat` subcommand. Everything after `--` is post-chat
# (--skills, --yolo, --no-restore-cwd, --continue, --resume) and goes
# after `--query-file FILE --oneshot -Q`. A single `--` with nothing on
# either side is fine: an empty pre or post is allowed. The two sentinels
# split each side, so the helper takes exactly the args the caller
# composed in two arrays.
#
# Callers compose AGENT_CMD in the shape the agent itself expects:
#
#   - bin/ tools and hermes-scrutinize.sh: "$HERMES -m hermes_cli.main"
#   - pipeline phases: "$PIPELINE_AGENT" (a path plus args, split as
#     one command line by the helper the same way `$HERMES` was
#     split before this PR).
#
# This contract means the helper never adds `-m hermes_cli.main`
# itself. A previous shape did: the helper took a single program
# name and added `-m hermes_cli.main` after it. That broke callers
# whose agent is already a multi-word command (the pipeline's
# $PIPELINE_AGENT is `…/python -m hermes_cli.main`), and combined
# with the helper returning 0 unconditionally, the nightly review
# and triage did nothing while reporting no error.
#
# `chat -Q` writes one `session_id: <id>` line before the answer. Older
# versions wrote it to stdout; this one writes it to stderr, after a
# blank line (`cli.py`: `print(f"\nsession_id: {id}", file=sys.stderr)`).
#
# The stdout copy is filtered out on its way back to the file the caller
# named, because a caller whose downstream code reads stdout must not get
# a parsed-as-json answer that suddenly starts with `session_id:`. That
# filter is by position -- the first line -- so it costs nothing when
# the agent wrote the id to stderr. It is kept because an older hermes
# still writes it there, and because the answer itself could carry the
# shape.
#
# A caller that needs the session id must read it from stderr and scan
# for the line rather than take the first one. The id is gone on a killed
# attempt, because the CLI prints it once the conversation ends; a run
# that needs the session survives a kill by naming it up front, as
# `bin/hermes-implement` does.
#
# The helper does NOT close fd 8 (GPU group lock) or fd 9 (review slot):
# callers that need those closed in the child add `8>&- 9>&-` to their
# own invocation. hermes-implement keeps them open so the GPU lock spans
# retries; the review scripts close them so the child cannot outlive its
# slot.
#
# The helper returns the agent's exit status, so callers reading the
# code (`local rc=$?`, `RC=$?`) see what the agent actually did --
# a `timeout`-killed agent's 124, or a hermes crash's 1, rather
# than the 0 the helper's last `case` would otherwise leave behind.
hermes_query() {
	local agent_cmd="$1" prompt_file="$2" out_stdout="$3" out_stderr="$4"
	shift 4
	# Word-split the agent command into argv. The command is what the
	# caller wants the helper to run -- nothing is appended, so a
	# pipeline that names `python -m hermes_cli.main` gets exactly
	# that, and a bin/ tool that names `hermes -m hermes_cli.main`
	# gets the module on its own -m. read -ra splits on $IFS (default
	# whitespace), which matches the way `$HERMES -p ...` was split
	# before this helper existed.
	local -a agent_words
	read -ra agent_words <<<"$agent_cmd"
	local pre=() post=()
	local phase=pre
	for arg in "$@"; do
		if [ "$phase" = pre ] && [ "$arg" = "--" ]; then
			phase=post
			continue
		fi
		if [ "$phase" = pre ]; then
			pre+=("$arg")
		else
			post+=("$arg")
		fi
	done
	# An unset agent is the caller's bug, not ours: refuse with a name so
	# the fix is the line they wrote.
	if [ "${#agent_words[@]}" -eq 0 ]; then
		echo "hermes_query: agent command is empty" >&2
		return 2
	fi
	if [ -z "$prompt_file" ] || [ ! -r "$prompt_file" ]; then
		echo "hermes_query: prompt file not readable: $prompt_file" >&2
		return 2
	fi
	"${agent_words[@]}" "${pre[@]}" chat \
		--query-file "$prompt_file" --oneshot -Q \
		"${post[@]}" \
		>"$out_stdout" 2>"$out_stderr"
	# Save the agent's status before anything else. The function would
	# otherwise return the status of the final `case` below, which is
	# always 0, and a failed agent (or one that `timeout` killed) would
	# look like a success to every caller that reads the code: the
	# retry loop and the 124 handling in bin/hermes-implement, the
	# `RC=$?` checks in bin/hermes-review-pr and hermes-scrutinize.sh.
	local rc=$?
	# Drop the `session_id: <id>` line that `chat -Q` writes on its first stdout
	# line, ahead of the answer. Read only the first line so the marker is
	# identified by *position*, not by pattern match -- an answer whose own
	# first line happens to start with `session_id:` would otherwise have its
	# real content rewritten. head/tail keeps the rest of the file untouched.
	local first
	first=$(head -n 1 "$out_stdout" 2>/dev/null || true)
	case "$first" in
	'session_id: '*)
		tail -n +2 "$out_stdout" >"$out_stdout.tmp"
		cat "$out_stdout.tmp" >"$out_stdout"
		rm -f "$out_stdout.tmp"
		;;
	esac
	return "$rc"
}

# The shape of one `api` call, shared by the repository check and the
# comment-free check. Sets GH_API_ENDPOINT, GH_API_METHOD (POST when
# fields or an input are given, as gh sends), GH_API_FIELDS, and
# GH_API_INPUT (1 for an input file).
gh_as_api_scan() { # <args after "api">
	GH_API_ENDPOINT="" GH_API_METHOD="" GH_API_FIELDS=() GH_API_INPUT=0
	local -a args=("$@")
	local i arg letter
	for ((i = 0; i < ${#args[@]}; i++)); do
		arg="${args[$i]}"
		case "$arg" in
		--)
			[ -z "$GH_API_ENDPOINT" ] \
				&& GH_API_ENDPOINT="${args[$((i + 1))]:-}"
			break
			;;
		--method=*) GH_API_METHOD="${arg#--method=}" ;;
		--raw-field=* | --field=*) GH_API_FIELDS+=("${arg#*=}") ;;
		--input=*) GH_API_INPUT=1 ;;
		--raw-field | --field)
			GH_API_FIELDS+=("${args[$((i + 1))]:-}")
			i=$((i + 1))
			;;
		--method)
			GH_API_METHOD="${args[$((i + 1))]:-}"
			i=$((i + 1))
			;;
		--input)
			GH_API_INPUT=1
			i=$((i + 1))
			;;
		--header | --hostname | --jq | --template | --cache | --media-type | --preview)
			i=$((i + 1))
			;;
		-?*)
			# Short flags, combined or alone, with their value attached
			# (`-fbody=x`, `-X=post`) or the next argument (`-X POST`).
			local rest="${arg:1}" value
			while [[ -n "$rest" ]]; do
				letter="${rest:0:1}"
				rest="${rest:1}"
				value="${rest#=}"
				case "$letter" in
				X | f | F)
					if [[ -n "$value" ]]; then
						rest=""
					else
						value="${args[$((i + 1))]:-}"
						i=$((i + 1))
					fi
					case "$letter" in
					X) GH_API_METHOD="$value" ;;
					f | F) GH_API_FIELDS+=("$value") ;;
					esac
					;;
				H | p | q | t)
					# A value-taking letter with nothing left takes the
					# next argument; anything left is its value.
					if [[ -z "$rest" ]]; then
						i=$((i + 1))
					else
						rest=""
					fi
					;;
				esac
			done
			;;
		*)
			[ -z "$GH_API_ENDPOINT" ] && GH_API_ENDPOINT="$arg"
			;;
		esac
	done
	if [[ -n "$GH_API_METHOD" ]]; then
		GH_API_METHOD=$(printf '%s' "$GH_API_METHOD" \
			| tr '[:lower:]' '[:upper:]')
	elif [[ ${#GH_API_FIELDS[@]} -gt 0 || $GH_API_INPUT -eq 1 ]]; then
		GH_API_METHOD=POST
	else
		GH_API_METHOD=GET
	fi
}

# The repositories a call's arguments name, one OWNER/NAME per line: a
# -R/--repo value (attached or separate), or a github.com or
# api.github.com URL in the argument list.
gh_as_arg_repos() { # <gh args...>
	local -a args=("$@")
	local i arg pending="" value owner
	for ((i = 0; i < ${#args[@]}; i++)); do
		arg="${args[$i]}"
		if [[ -n "$pending" ]]; then
			[[ "$pending" == repo ]] && printf '%s\n' "$arg"
			pending=""
			continue
		fi
		case "$arg" in
		--) break ;;
		-R | --repo) pending=repo ;;
		-b | --body | -t | --title | -c | --comment) pending=value ;;
		-R?*) printf '%s\n' "${arg#-R}" ;;
		--repo=*) printf '%s\n' "${arg#--repo=}" ;;
		-*) ;;
		https://github.com/*)
			value=${arg#https://github.com/}
			owner=${value%%/*}
			value=${value#*/}
			case "$value" in
			*/*) printf '%s/%s\n' "$owner" "${value%%/*}" ;;
			esac
			;;
		https://api.github.com/repos/*)
			value=${arg#https://api.github.com/repos/}
			owner=${value%%/*}
			value=${value#*/}
			case "$value" in
			*/*) printf '%s/%s\n' "$owner" "${value%%/*}" ;;
			esac
			;;
		esac
	done
	return 0
}

# `gh_as_comment_free_allows <repo> <gh args...>` -- whether a call runs
# in a comment-free repository. Allowed: the reads, the pull request's
# own writes, and an `api` GET with no fields and no input. Everything
# else, placed or not, is refused.
gh_as_comment_free_allows() { # <repo> <gh args...>
	local repo=$1
	shift
	local -a args=("$@")
	local refused=""
	case "${args[0]:-}" in
	pr | issue | repo | run)
		refused=$(gh_as_cf_subcommand "${args[0]}" "${args[@]:1}")
		;;
	api)
		refused=$(gh_as_cf_api "${args[@]:1}")
		;;
	*)
		refused="${args[0]:-gh}"
		;;
	esac
	if [[ -z "$refused" ]]; then
		return 0
	fi
	echo "gh_as: refusing '${refused}' for ${repo}: the repository is in [policy] comment_free in the role binding, and only its reads and the pull request's own writes may run there" >&2
	return 1
}

# The subcommand of a non-`api` call. Only -R/--repo may come before
# it; any other flag is refused with the subcommand this places.
# Prints the refused call, or nothing when it is allowed.
gh_as_cf_subcommand() { # <command> <args after it>
	local command=$1
	shift
	local -a args=("$@")
	local sub="" i arg
	for ((i = 0; i < ${#args[@]}; i++)); do
		arg="${args[$i]}"
		case "$arg" in
		--)
			sub="${args[$((i + 1))]:-}"
			break
			;;
		-R | --repo)
			# The repository; its value is the next argument.
			i=$((i + 1))
			;;
		-R?* | --repo=*)
			# The repository, with its value attached.
			;;
		*)
			# The first bare word is the subcommand. A flag there is
			# refused with it: gh treats such a flag's value as the
			# next argument, so what follows one is a guess.
			sub="$arg"
			break
			;;
		esac
	done
	if [[ -z "$sub" ]]; then
		printf '%s (no subcommand this can place)' "$command"
		return 1
	fi
	case "$command $sub" in
	"pr view" | "pr list" | "pr diff" | "pr checks" | "pr status" | \
		"pr create" | "pr edit" | "pr ready" | "issue view" | "issue list" | \
		"repo view" | "run view" | "run list")
		return 0
		;;
	esac
	printf '%s %s' "$command" "$sub"
	return 1
}

# The `api` call of the allowlist: a GET with no fields and no input,
# and not graphql. Prints the refused call, or nothing when allowed.
gh_as_cf_api() { # <args after "api">
	gh_as_api_scan "$@"
	local endpoint="$GH_API_ENDPOINT"
	# A URL endpoint: its path is the endpoint.
	case "$endpoint" in
	http://*/* | https://*/*)
		endpoint="/${endpoint#*://}"
		endpoint="${endpoint#*/}"
		;;
	esac
	case "/$endpoint" in
	/graphql | */graphql)
		printf 'graphql'
		return 1
		;;
	esac
	if [[ -z "$endpoint" || "$GH_API_METHOD" != GET \
		|| ${#GH_API_FIELDS[@]} -gt 0 || $GH_API_INPUT -eq 1 ]]; then
		printf '%s %s' "$GH_API_METHOD" "$GH_API_ENDPOINT"
		return 1
	fi
	return 0
}

# `gh_as <role> <gh args...>` -- run gh as one of the loop's roles, for one call.
#
# The loop has two GitHub identities, and the two are different people: the
# implementer authors the pull request, and the reviewer is the repository's
# owner. Credentials per role are what make both possible.
#
# A role's credentials come from the host the role runs on, never from a
# token carried to another host:
#
#   GH_<ROLE>_TOKEN   a token for that role, used for this one call.
#   GH_<ROLE>_CONFIG_DIR  the gh config directory for that role.
#
# With neither set, the role uses the host's ambient gh auth. The token goes
# in the environment, never on the command line: an argument is visible in
# the process table to every other process on the host.
#
# The login the call would act as is resolved and checked against the role.
#
#   The logins the implementer may act as are in the operator's role binding.
gh_as() {
	local role="${1:-}" token_var config_var token config_dir
	shift || true
	case "$role" in
	implementer) ;;
	*)
		echo "gh_as: role must be implementer, got '${role}'" >&2
		return 2
		;;
	esac
	# ROLE is upper case for the variable name: implementer -> IMPLEMENTER.
	local upper
	upper=$(printf '%s' "$role" | tr '[:lower:]' '[:upper:]')
	token_var="GH_${upper}_TOKEN"
	config_var="GH_${upper}_CONFIG_DIR"
	token=${!token_var:-}
	config_dir=${!config_var:-}
	# The cache of resolved logins lives in a directory this process
	# created, and is named by a hash of the credential in force, so a
	# token never inherits another token's answer.
	local cache_dir="${_GH_AS_CACHE_DIR:-}"
	if [[ -z "$cache_dir" ]]; then
		cache_dir=$(mktemp -d "${TMPDIR:-/tmp}/gh-as-cache.XXXXXX") || cache_dir=""
		_GH_AS_CACHE_DIR="$cache_dir"
	fi
	local login
	if [[ -z "$token" && -z "$config_dir" ]]; then
		# No credentials named for this role. The host's own gh auth may
		# still serve it: a host that serves one role needs no token.
		login=$(GH_AS_CACHE_DIR="$cache_dir" gh_as_login)
		if [[ -z "$login" ]]; then
			echo "gh_as: no credentials for role '$role'; set $token_var, or $config_var, or log in with gh on this host" >&2
			return 1
		fi
	else
		# The login these credentials give: a token names its own
		# account.
		login=$(GH_TOKEN="$token" GH_CONFIG_DIR="$config_dir" \
			GH_AS_CACHE_DIR="$cache_dir" gh_as_login "token")
	fi
	# The repository the call is for: the one its arguments name, else
	# the one of the working directory. The implementer's logins are per
	# repository, so a call that resolves no repository is refused; the
	# unscoped list never answers it. Arguments name a repository with
	# -R/--repo, a github.com or api.github.com URL, or an `api`
	# endpoint's path; two different ones refuse, because the check
	# would answer for one while the call acts on the other.
	local -a gh_args=("$@")
	local -a named=()
	local named_line
	while IFS= read -r named_line; do
		[[ -n "$named_line" ]] && named+=("$named_line")
	done < <(gh_as_arg_repos "${gh_args[@]}")
	if [[ "${gh_args[0]:-}" == "api" ]]; then
		# `gh api` takes no -R: the repository it acts on is in its
		# endpoint, and the endpoint is the call.
		local api_repo
		api_repo=$(gh_as_api_repo "${gh_args[@]:1}")
		[[ -n "$api_repo" ]] && named+=("$api_repo")
	fi
	local repo="" seen=""
	for named_line in "${named[@]}"; do
		if [[ -z "$repo" ]]; then
			repo="$named_line"
			seen="${named_line,,}"
		elif [[ "${named_line,,}" != "$seen" ]]; then
			echo "gh_as: the arguments name two repositories, ${repo} and ${named_line}; a call is for one repository" >&2
			return 1
		fi
	done
	[ -n "$repo" ] || repo=$(gh_as_repo_view "$token" "$config_dir")
	if [ -z "$repo" ]; then
		echo "gh_as: cannot tell which repository this call is for; name it with -R or --repo, or run it in a checkout" >&2
		return 1
	fi

	# The logins the role may act as, for that repository.
	local IMPLEMENTER_LOGINS COMMENT_FREE LANE_GIT_NAME LANE_GIT_EMAIL bindings
	if ! bindings=$(roles_bindings "$repo"); then
		return 1
	fi
	eval "$bindings"

	# Checking that the credentials are there, or that `gh auth status`
	# passes, proves too little: on the coordinator host the ambient
	# login is the reviewer, so an implementer call there would act as
	# the reviewer with no error at all.
	local allowed=" ${IMPLEMENTER_LOGINS} "
	case "$allowed" in
	*" $login "*) ;;
	*)
		local owner
		owner=$(python3 "$TOOLS_LIB/roles.py" owner "$repo" 2>/dev/null)
		echo "gh_as: this call would act as '${login}', which is not an implementer for ${repo}: the role binding names '${IMPLEMENTER_LOGINS}' as implementers there, and the owner '${owner}' reviews it." >&2
		return 1
		;;
	esac
	# A comment-free repository takes no posting: the people's words are
	# the only words on its pull requests.
	if [[ "${COMMENT_FREE:-}" == true ]] \
		&& ! gh_as_comment_free_allows "$repo" "${gh_args[@]}"; then
		return 1
	fi
	if [[ -n "$token" ]]; then
		# In the environment, not on the command line: argv is readable by
		# every other process on the host.
		GH_TOKEN="$token" gh "$@"
	elif [[ -n "$config_dir" ]]; then
		# gh prefers a token over the config dir, so the caller's tokens
		# are unset: the call acts as the login the check saw.
		env -u GH_TOKEN -u GITHUB_TOKEN \
			GH_CONFIG_DIR="$config_dir" gh "$@"
	else
		# An empty GH_CONFIG_DIR would read as unset and drop the login
		# the window set, so the variable is left as the caller has it.
		gh "$@"
	fi
}

# The repository an `api` call is for, from its endpoint.
#
# `gh api` takes no -R: the repository is in the path. The endpoint is the
# first argument that is neither a flag nor a flag's value. Prints
# owner/name, or nothing.
gh_as_api_repo() { # <args after "api">
	gh_as_api_scan "$@"
	local endpoint="$GH_API_ENDPOINT" field value
	# A URL endpoint: its path is the endpoint.
	case "$endpoint" in
	http://*/* | https://*/*)
		endpoint="/${endpoint#*://}"
		endpoint="${endpoint#*/}"
		;;
	esac
	local path_re='^/?repos/([^/]+)/([^/]+)(/|$)'
	# A path names the repository: repos/OWNER/NAME, with or without a
	# leading slash.
	if [[ "$endpoint" =~ $path_re ]]; then
		printf '%s/%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
		return 0
	fi
	# A graphql call names its repository in the fields it sends: the
	# owner and the name.
	if [[ "$endpoint" == "graphql" ]]; then
		local owner="" name=""
		for field in "${GH_API_FIELDS[@]}"; do
			value="${field#*=}"
			case "${field%%=*}" in
			owner) owner="$value" ;;
			name) name="$value" ;;
			esac
		done
		if [ -n "$owner" ] && [ -n "$name" ]; then
			printf '%s/%s\n' "$owner" "$name"
		fi
	fi
	return 0
}

# The repository of the working directory, under the role's credentials.
gh_as_repo_view() { # <token> <config_dir>
	local token="$1" config_dir="$2"
	if [ -n "$token" ]; then
		GH_TOKEN="$token" gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null
	elif [ -n "$config_dir" ]; then
		GH_CONFIG_DIR="$config_dir" gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null
	else
		gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null
	fi
}

# The login the current gh auth acts as, or empty when there is none.
#
# `gh api user` is the question that matters: it asks who the API sees, not
# what the config directory holds.
#
# The answer is cached per credential, because the question costs an API
# call and the login does not change under a single run. The key is a hash
# of the credential in force: a named token must not inherit another
# token's answer, or it would act as a login it was never given.
gh_as_login() {
	local scope="${1:-ambient}"
	# The cache is a file, not a variable: the login is resolved in a
	# command substitution, and a subshell's variables do not outlive
	# it. The directory comes from the caller, which made it with
	# mktemp -d.
	local dir="${GH_AS_CACHE_DIR:-}"
	if [[ -z "$dir" ]]; then
		# No directory was named, so there is no cache: resolve the
		# login again.
		local who
		who=$(gh api user --jq .login 2>/dev/null) || who=""
		printf '%s' "$who"
		return 0
	fi
	# The key is the credential itself, hashed: the token is a secret and
	# must not be written to disk in the clear.
	local key
	key=$(printf '%s' "${GH_TOKEN:-}|${GH_CONFIG_DIR:-}" | sha256sum | cut -d" " -f1)
	local cache="$dir/$scope.$key"
	if [[ -r "$cache" ]]; then
		cat "$cache"
		return 0
	fi
	local who
	who=$(gh api user --jq .login 2>/dev/null) || who=""
	printf '%s' "$who" >"$cache" 2>/dev/null || true
	printf '%s' "$who"
}

# `credential_free_env <dir>` -- the environment a model run gets.
#
# No model run gets GitHub credentials. A lane runs with a gh config
# directory that holds no hosts, so `gh auth status` reports it is not
# logged in, and no token is in the environment for it to pick up. Everything
# a run needs from the pull request is placed in its prompt instead.
#
# The directory is created empty, once, and reused: an empty directory that
# gh writes into would gain a hosts.yml, and a hosts.yml is a credential.
credential_free_env() {
	local dir="${1:-}"
	[[ -n "$dir" ]] || { echo "credential_free_env: a directory is required" >&2; return 2; }
	mkdir -p "$dir"
	# Any hosts.yml that a previous run left behind is a credential file.
	# It is removed rather than trusted: the directory exists to hold none.
	rm -f "$dir/hosts.yml"
	printf '%s\n' "$dir"
}

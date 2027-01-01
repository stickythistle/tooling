#!/usr/bin/env bash
#   setup.sh [--check] [--agent-host HOST | --keeper-url URL]

# No switch: the keeper, `lane` and the lanes all run on this host.
# --agent-host HOST  the lanes run on HOST, over ssh.
# --keeper-url URL   this is the agent host; the keeper runs at URL.
# --check            report, and change nothing.

# Sets up the lane service from this checkout. An existing file is kept,
# so a second run changes nothing.
set -euo pipefail

CHECKOUT=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.." && pwd)
CONF="$HOME/.config/agent-tools"
UNITS="$HOME/.config/systemd/user"
BIN="$HOME/bin"
STATE="$HOME/.local/state/agent-tools"

CHECK=0
AGENT_HOST=""
KEEPER_URL=""
usage() { sed -n '2,8s/^# \{0,1\}//p' "$0"; exit 2; }
while [ $# -gt 0 ]; do
	case "$1" in
	--check) CHECK=1 ;;
	--agent-host) AGENT_HOST=${2:?--agent-host needs a host}; shift ;;
	--keeper-url) KEEPER_URL=${2:?--keeper-url needs a URL}; shift ;;
	*) usage ;;
	esac
	shift
done
if [ -n "$AGENT_HOST" ] && [ -n "$KEEPER_URL" ]; then
	echo "--agent-host and --keeper-url name the two sides; pick one" >&2
	exit 2
fi
# Both reach a TOML string unescaped.
case "$AGENT_HOST$KEEPER_URL" in
*[\"\\\ ]*) echo "a host or URL holds a quote, backslash or space" >&2; exit 2 ;;
esac

say() { printf '%s\n' "$*"; }
run() { if [ "$CHECK" = 1 ]; then say "  would: $*"; else say "  $*"; "$@"; fi; }
mkdirs() { for d in "$@"; do [ -d "$d" ] || run mkdir -p "$d"; done; }

# ----- prerequisites ---------------------------------------------------------

say "==> prerequisites"
missing=0
need() {
	if command -v "$1" >/dev/null 2>&1; then say "  ok: $1"
	else say "  missing: $1"; missing=1; fi
}
if python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
	say "  ok: python3 3.11+"
else
	say "  missing: python3 3.11 or later"; missing=1
fi
need git
need tmux
need gh
if systemctl --user show-environment >/dev/null 2>&1; then
	say "  ok: systemd user session"
else
	say "  missing: a systemd user session (systemctl --user)"; missing=1
fi
if [ "$missing" = 1 ]; then
	say "install what is missing, then run this again"
	exit 1
fi
user=$(id -un)
if [ "$(loginctl show-user "$user" --property=Linger --value 2>/dev/null)" != yes ]; then
	# Turning it on needs the administrator, so it is said and not done.
	say "  note: linger is off, so the units stop when you log out. Turn it on with:"
	say "    loginctl enable-linger $user"
fi

# ----- the tools ---------------------------------------------------------------

# The units run the tools from ~/bin, as a hand install does.
say "==> tools in $BIN"
mkdirs "$BIN"
for tool in lane lane-agent lane-keeper remote-prune; do
	target="$CHECKOUT/bin/$tool"
	if [ -L "$BIN/$tool" ] && [ "$(readlink -f "$BIN/$tool")" = "$target" ]; then
		continue
	elif [ -e "$BIN/$tool" ] || [ -L "$BIN/$tool" ]; then
		say "  left alone: $BIN/$tool is not a link to $target"
	else
		run ln -s "$target" "$BIN/$tool"
	fi
done

# ----- tokens ------------------------------------------------------------------

# A token is written to its file alone, under umask 077, and never printed:
# only its digest goes anywhere else.
token_file() {
	case "$1" in
	writer) printf '%s/lane-token' "$CONF" ;;
	*) printf '%s/lane-%s-token' "$CONF" "$1" ;;
	esac
}
digest() { python3 -c 'import hashlib, sys
print(hashlib.sha256(open(sys.argv[1], encoding="utf-8").read().strip().encode()).hexdigest())' "$1"; }

mkdirs "$CONF"
if [ -z "$KEEPER_URL" ]; then
	say "==> tokens in $CONF"
	for role in writer reporter reader; do
		file=$(token_file "$role")
		[ -s "$file" ] && continue
		if [ "$CHECK" = 1 ]; then
			say "  would: generate the $role token in $file"
		else
			(umask 077 && python3 -c 'import secrets; print(secrets.token_urlsafe(32))' >"$file")
			say "  generated the $role token in $file"
		fi
	done
elif [ ! -s "$CONF/lane-token" ]; then
	say "==> token"
	say "  copy the keeper host's lane-reporter-token here as $CONF/lane-token, mode 600"
fi

# ----- settings ----------------------------------------------------------------

say "==> settings in $CONF"
keeper_conf="$CONF/lane-keeper.toml"
lanes_conf="$CONF/lanes.toml"
if [ -z "$KEEPER_URL" ]; then
	if [ -e "$keeper_conf" ]; then
		say "  kept: $keeper_conf"
		for role in writer reporter reader; do
			file=$(token_file "$role")
			[ -s "$file" ] || continue
			sum=$(digest "$file")
			grep -q "$sum" "$keeper_conf" ||
				say "  note: the $role token's digest is not in $keeper_conf: $sum"
		done
	elif [ "$CHECK" = 1 ]; then
		say "  would: write $keeper_conf with the tokens' digests"
	else
		# The example's placeholder digests become the tokens' own.
		python3 - "$CHECKOUT/lane-keeper.toml.example" "$keeper_conf" \
			"$(digest "$(token_file writer)")" "$(digest "$(token_file reporter)")" \
			"$(digest "$(token_file reader)")" <<'EOF'
import sys
example, out, writer, reporter, reader = sys.argv[1:]
text = open(example, encoding="utf-8").read()
for placeholder, digest in (("0", writer), ("1", reporter), ("2", reader)):
    old = f'sha256 = "{placeholder * 64}"'
    assert text.count(old) == 1, old
    text = text.replace(old, f'sha256 = "{digest}"')
open(out, "x", encoding="utf-8").write(text)
EOF
		say "  wrote: $keeper_conf"
	fi
fi
if [ -e "$lanes_conf" ]; then
	say "  kept: $lanes_conf"
elif [ "$CHECK" = 1 ]; then
	say "  would: write $lanes_conf"
else
	python3 - "$CHECKOUT/lanes.toml.example" "$lanes_conf" "$AGENT_HOST" "$KEEPER_URL" "$CHECKOUT" <<'EOF'
import json, sys
example, out, host, url, checkout = sys.argv[1:]
text = open(example, encoding="utf-8").read()
# The launchers run from the agent host's checkout: here, this one. A JSON
# string, less its closing quote, is a TOML one.
if not host:
    old = '"~/agent-tools/harness/'
    assert text.count(old) == 2, old
    text = text.replace(old, json.dumps(f"{checkout}/harness/")[:-1])
if host:
    old = '# ssh = "agent-host"'
    assert text.count(old) == 1, old
    text = text.replace(old, f'ssh = "{host}"')
if url:
    old = 'url = "http://127.0.0.1:8787"'
    assert text.count(old) == 1, old
    text = text.replace(old, f'url = "{url}"')
open(out, "x", encoding="utf-8").write(text)
EOF
	say "  wrote: $lanes_conf"
fi
mkdirs "$STATE"

# ----- units -------------------------------------------------------------------

# The keeper first: the timers' first tick asks it.
#
# The database sweep runs with the reporter: it reads the live leases
# from the keeper and reaches the builders, and the agent host holds the
# builders' config, their ssh and the checkout whose gates name the
# container.
units=()
[ -z "$KEEPER_URL" ] && units+=(
	lane-keeper/lane-keeper.service
	lane-dispatch/lane-dispatch.timer
)
[ -z "$AGENT_HOST" ] && units+=(
	lane-report/lane-report.timer
	db-sweep/db-sweep.timer
)

say "==> units in $UNITS"
mkdirs "$UNITS"
changed=0
for unit in "${units[@]}"; do
	files=("$CHECKOUT/install/$unit")
	[ "${unit%.timer}" != "$unit" ] && files+=("$CHECKOUT/install/${unit%.timer}.service")
	for file in "${files[@]}"; do
		name=$(basename "$file")
		if ! cmp -s "$file" "$UNITS/$name"; then
			run cp "$file" "$UNITS/$name"
			changed=1
		fi
	done
done
[ "$changed" = 1 ] && run systemctl --user daemon-reload
for unit in "${units[@]}"; do
	name=$(basename "$unit")
	if ! systemctl --user is-enabled --quiet "$name" 2>/dev/null ||
		! systemctl --user is-active --quiet "$name" 2>/dev/null; then
		run systemctl --user enable --now "$name"
	fi
done

# ----- what next ---------------------------------------------------------------

say "==> next"
if [ -z "$KEEPER_URL" ]; then
	url=$(python3 - "$keeper_conf" "$CHECKOUT/lane-keeper.toml.example" <<'EOF'
import sys, tomllib
path = sys.argv[1]
try:
    raw = tomllib.load(open(path, "rb"))
except OSError:
    raw = tomllib.load(open(sys.argv[2], "rb"))
listen = raw.get("listen", {})
scheme = "https" if raw.get("tls") else "http"
print(f"{scheme}://{listen.get('host', '127.0.0.1')}:{listen.get('port', 8787)}/")
EOF
)
	say "  dashboard: $url"
	say "    any user name; the password is the reader token, in $(token_file reader)"
fi
say "  edit the pools and profiles: $lanes_conf$([ -z "$KEEPER_URL" ] && printf ' and %s' "$keeper_conf")"
say "  edit the repositories and harnesses: $lanes_conf"
if [ -z "$AGENT_HOST" ]; then
	say "  the database sweep needs REMOTE_PRUNE_REPO in $CONF/env: the checkout whose gates name the container"
fi
if [ -n "$AGENT_HOST" ]; then
	say "  on $AGENT_HOST:"
	say "    copy $(token_file reporter) there as ~/.config/agent-tools/lane-token, mode 600"
	say "    clone this repository and run: install/lanes/setup.sh --keeper-url <the keeper's URL>"
	say "    units there: lane-report.timer, db-sweep.timer"
	say "  the [harnesses] launch lines name its checkout as ~/agent-tools"
fi
if [ -n "$KEEPER_URL" ]; then
	say "  copy [pools], [profiles], [harnesses] and [repos] from the keeper host's lanes.toml"
	say "  units on the keeper host: lane-keeper.service, lane-dispatch.timer"
fi

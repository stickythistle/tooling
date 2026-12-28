#!/usr/bin/env bash
# Mutation sweep for the protection of a check-required addition.
#
# The mutated copy lives in a scratch directory, never in the working tree.
set -euo pipefail

REPO=${1:-$(cd "$(dirname "$0")/.." && pwd)}
SCRATCH=$(mktemp -d -t tooling-346-mutants-XXXXXX)
trap 'rm -rf "$SCRATCH"' EXIT

pass=0
fail=0

mutate() { # name file python-snippet
	local name="$1" file="$2" snippet="$3"
	local copy="$SCRATCH/$name"
	rm -rf "$copy"
	cp -a "$REPO" "$copy"
	python3 - "$copy/$file" "$snippet" <<'PY'
import sys
path, snippet = sys.argv[1], sys.argv[2]
old, new = snippet.split("|||")
text = open(path).read()
if old not in text:
    print(f"MUTATION TARGET NOT FOUND in {path}: {old!r}")
    sys.exit(3)
open(path, "w").write(text.replace(old, new))
PY
}

expect_fail() { # name suite
	local name="$1" suite="$2"
	local out
	if out=$(cd "$SCRATCH/$name" && timeout 300 python3 "tests/$suite" 2>&1); then
		echo "MUTANT SURVIVED: $name ($suite still passed)"
		fail=$((fail + 1))
		return 1
	fi
	echo "MUTANT KILLED: $name ($suite)"
	echo "$out" | grep -E "^(FAIL|  - |FAIL )" | head -4 | sed 's/^/    /'
	pass=$((pass + 1))
	return 0
}

echo "=== mutant 1: the finder stops reading the protected class ==="
# Without the lookup the shape is prose again: it counts towards the size
# limit, and a condense pass cuts the addition a check required.
mutate no_protected_lookup skills/condense-prose/find_prose.py \
'CLASSES = {
    entry["id"]: entry
    for entry in PROTECTED_DOC.get("class", [])
    if entry.get("id") and entry.get("shape")
}|||CLASSES = {}'
expect_fail no_protected_lookup test_clarify_prose.py || true
expect_fail no_protected_lookup test_find_prose.py || true

echo
echo "mutants killed: $pass, survived: $fail"
[ "$fail" -eq 0 ]

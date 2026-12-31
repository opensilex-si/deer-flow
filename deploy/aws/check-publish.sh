#!/usr/bin/env bash
# Run on the branch to publish, before pushing it.
#
#   PRIVATE_STRINGS=<file> check-publish.sh <base> [head]
#
# Refuses the design document, and any string of the list, in the new commits
# (messages and patches) or in the tree. The list holds one string per line,
# matched without case. Keep it outside the repository.
set -euo pipefail

base=${1:?usage: check-publish.sh <base> [head]}
head=${2:-HEAD}
design=docs/deploy/deerflow-aws-design.md

die() {
    echo "do not publish: $*" >&2
    exit 1
}

list=$(mktemp)
text=$(mktemp)
trap 'rm -f "$list" "$text"' EXIT
grep -v -e '^[[:space:]]*#' -e '^[[:space:]]*$' "${PRIVATE_STRINGS:?set PRIVATE_STRINGS to the file of private strings}" >"$list" ||
    die "the list of private strings is empty or unreadable"

# shellcheck disable=SC2015 # die runs when either is missing
git rev-parse --verify -q "$base^{commit}" >/dev/null && git rev-parse --verify -q "$head^{commit}" >/dev/null ||
    die "no such commit"

touched=$(git log -m --format= --name-only "$base..$head" -- ":(top)$design")
present=$(git ls-tree --name-only --full-tree "$head" -- "$design")
[ -z "$touched$present" ] || die "the design document is in the new commits or the tree"

# Messages and patches, without the author lines.
git log -m -p --text --format='%B' "$base..$head" >"$text"
! grep -qiaF -f "$list" "$text" || die "a private string is in the new commits"
status=0
git grep -q -a -i -F -f "$list" "$head" || status=$?
[ "$status" = 1 ] || die "a private string is in the tree, or the tree could not be searched"
echo "ok: $(git rev-list --count "$base..$head") new commits hold no design document and no listed string"

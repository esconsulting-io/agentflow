#!/usr/bin/env bash
# History guard: fail when a commit range brings in pre-rewrite history, a denied blob or a secret.
#
#   scripts/ci/history_guard.sh <base> <head>
#
# <base> is the commit the range starts after (a PR's base SHA, a push's `before`, or the merge base with main for a
# new branch). <head> is the commit to check. The clone must have full history with blobs (actions/checkout
# fetch-depth: 0, no filter).
#
# Checks, in order (each prints every problem it finds before the script exits non-zero):
#   1. lineage:  <head> has exactly one root (anchors.txt `root`) and descends from anchors.txt `anchor`, and every
#                commit <head> reaches is either the anchor, one of its ancestors (the prefix shared with the old
#                history) or one of its descendants. Old history shares the prefix but never descends from the anchor,
#                so this catches an old commit merged into a clean branch without needing a denylist entry.
#   2. denylist: no commit in denied-commits.txt is reachable from <head>. This names the old lineage in the error.
#   3. size:     the range has at most HISTORY_GUARD_MAX_COMMITS commits (default 300).
#   4. blobs:    no object in <base>..<head> is in denied-blobs.txt.
#   5. secrets:  gitleaks over every commit in <base>..<head>, merge commits included, not only the final tree. A
#                secret added in one commit and deleted in the next still fails. GITLEAKS must point to a verified
#                gitleaks binary (or gitleaks must be on PATH).
#
# HISTORY_GUARD_DIR overrides where anchors.txt, denied-commits.txt and denied-blobs.txt are read from, and
# GITLEAKS_CONFIG which gitleaks config is used. CI reads them, and this script, from origin/main so a pull request
# cannot edit its own guard. HISTORY_GUARD_LOCAL=1 (the pre-push hook) skips the secret scan when gitleaks is missing.
#
# The denylist is matched against the commits <head> reaches; no denied ID is ever looked up, so the guard cannot
# trigger a lazy fetch of an old object in a partial clone.
set -euo pipefail

base=${1:?usage: history_guard.sh <base> <head>}
head=${2:?usage: history_guard.sh <base> <head>}
dir=${HISTORY_GUARD_DIR:-.github/history-guard}
max_commits=${HISTORY_GUARD_MAX_COMMITS:-300}
failed=0

fail() {
  echo "::error title=History guard::$*"
  failed=1
}

head=$(git rev-parse --verify --quiet "${head}^{commit}") || { echo "history guard: $2 is not a commit" >&2; exit 2; }
base=$(git rev-parse --verify --quiet "${base}^{commit}") || { echo "history guard: $1 is not a commit" >&2; exit 2; }

want_root=$(awk '$1 == "root" {print $2}' "$dir/anchors.txt")
anchor=$(awk '$1 == "anchor" {print $2}' "$dir/anchors.txt")
if [ -z "$want_root" ] || [ -z "$anchor" ]; then
  echo "history guard: $dir/anchors.txt must name a root and an anchor" >&2
  exit 2
fi

reachable=$(mktemp)
clean=$(mktemp)
trap 'rm -f "$reachable" "$clean"' EXIT
git rev-list "$head" | sort > "$reachable"

# 1. Lineage.
roots=$(git rev-list --max-parents=0 "$head")
if [ "$roots" != "$want_root" ]; then
  fail "$head has root(s) $(echo "$roots" | tr '\n' ' ')but clean history has exactly one root, $want_root."
fi
if ! grep -qx "$anchor" "$reachable"; then
  fail "$head does not descend from $anchor, so it is built on pre-rewrite history. Port the change onto origin/main as a diff, never by pushing an old branch."
else
  { git rev-list "$anchor"; git rev-list --ancestry-path "$anchor..$head"; } | sort -u > "$clean"
  stray=$(comm -23 "$reachable" "$clean")
  if [ -n "$stray" ]; then
    fail "$head reaches $(echo "$stray" | wc -l | tr -d ' ') commit(s) that are not on the clean lineage (they neither descend from $anchor nor precede it), for example $(echo "$stray" | head -3 | tr '\n' ' ')- an old branch was merged in."
  fi
fi

# 2. Known-bad commits.
while read -r sha note; do
  case "$sha" in '' | '#'*) continue ;; esac
  if grep -qx "$sha" "$reachable"; then
    fail "$head reaches denied commit $sha ($note)."
  fi
done < "$dir/denied-commits.txt"

# Stop here on a lineage failure: the range would be thousands of commits and the rest only adds noise.
if [ "$failed" -ne 0 ]; then
  exit 1
fi

# 3. Range size.
count=$(git rev-list --count "$base..$head")
echo "History guard: $count commit(s) in $base..$head"
if [ "$count" -gt "$max_commits" ]; then
  fail "$base..$head has $count commits (limit $max_commits). Split it, or raise HISTORY_GUARD_MAX_COMMITS for this run after checking where the commits came from."
fi

# 4. Denied blobs.
hits=$(comm -12 \
  <(git rev-list --objects "$base..$head" | cut -c1-40 | sort -u) \
  <(grep -Ev '^(#|$)' "$dir/denied-blobs.txt" | sort -u))
if [ -n "$hits" ]; then
  while read -r blob; do
    fail "denied blob $blob is in $base..$head (content removed by the history rewrite)."
  done <<< "$hits"
fi

# 5. Secrets in every commit of the range. `-m` diffs merge commits against each parent: plain `git log -p` shows no
# diff for a merge, so a secret added while resolving a merge would pass.
GITLEAKS=${GITLEAKS:-$(command -v gitleaks || true)}
if [ -n "$GITLEAKS" ]; then
  config_args=()
  if [ -n "${GITLEAKS_CONFIG:-}" ]; then
    config_args=(--config "$GITLEAKS_CONFIG")
  fi
  if [ "$count" -eq 0 ]; then
    echo "History guard: no new commits, secret scan skipped."
  elif ! "$GITLEAKS" git --no-banner --redact --exit-code 1 "${config_args[@]}" --log-opts="-m $base..$head" .; then
    fail "gitleaks found a secret in a commit in $base..$head. Removing it in a later commit is not enough: rewrite the branch so no commit holds it, and rotate the secret."
  fi
elif [ -n "${HISTORY_GUARD_LOCAL:-}" ]; then
  echo "History guard: gitleaks not found, secret scan skipped (CI runs it)." >&2
else
  fail "GITLEAKS is not set and gitleaks is not on PATH."
fi

exit "$failed"

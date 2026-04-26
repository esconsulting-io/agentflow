#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ] || [ "$#" -gt 3 ]; then
  echo "Usage: $0 <owner/repo> <pr-number> [comment-id-to-keep]" >&2
  exit 2
fi

REPO="$1"
PR_NUMBER="$2"
KEEP_COMMENT_ID="${3:-}"
MARKER="<!-- synclinator-review -->"
API_ROOT="${GITHUB_API_URL:-https://api.github.com}"

if [ -z "${GITHUB_TOKEN:-}" ]; then
  echo "GITHUB_TOKEN is required." >&2
  exit 2
fi

tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

page=1
while :; do
  response="$tmpdir/comments-${page}.json"
  curl --fail --silent --show-error \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "${API_ROOT}/repos/${REPO}/issues/${PR_NUMBER}/comments?per_page=100&page=${page}" > "$response"

  count="$(jq 'length' "$response")"
  [ "$count" = "0" ] && break

  jq -r --arg marker "$MARKER" --arg keep "$KEEP_COMMENT_ID" '
    .[]
    | select((.body // "" | startswith($marker)) and (.user.type == "Bot") and ((.id | tostring) != $keep))
    | .id
  ' "$response" >> "$tmpdir/delete-ids.txt"
  page=$((page + 1))
done

if [ ! -s "$tmpdir/delete-ids.txt" ]; then
  echo "No stale Synclinator comments found."
  exit 0
fi

sort -n "$tmpdir/delete-ids.txt" | uniq | while read -r comment_id; do
  curl --fail --silent --show-error \
    -X DELETE \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "${API_ROOT}/repos/${REPO}/issues/comments/${comment_id}" >/dev/null
  echo "Deleted stale Synclinator comment ${comment_id}."
done

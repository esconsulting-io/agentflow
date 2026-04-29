#!/usr/bin/env bash
set -euo pipefail

MARKER="<!-- synclinator-review -->"
MAX_DIFF_CHARS=120000
MAX_FILE_CONTEXT_CHARS=80000
MAX_REPOSITORY_CONTEXT_CHARS=70000
MAX_PREVIOUS_COMMENT_CHARS=30000

usage() {
  echo "Usage: $0 --repo <owner/repo> --pr-number <number> --base-sha <sha> --fallback-base-sha <sha> --head-sha <sha> --prompt-file <path>" >&2
}

REPO=""
PR_NUMBER=""
BASE_SHA=""
FALLBACK_BASE_SHA=""
HEAD_SHA=""
PROMPT_FILE=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --pr-number) PR_NUMBER="$2"; shift 2 ;;
    --base-sha) BASE_SHA="$2"; shift 2 ;;
    --fallback-base-sha) FALLBACK_BASE_SHA="$2"; shift 2 ;;
    --head-sha) HEAD_SHA="$2"; shift 2 ;;
    --prompt-file) PROMPT_FILE="$2"; shift 2 ;;
    *) usage; exit 2 ;;
  esac
done

if [ -z "$REPO" ] || [ -z "$PR_NUMBER" ] || [ -z "$BASE_SHA" ] || [ -z "$FALLBACK_BASE_SHA" ] || [ -z "$HEAD_SHA" ] || [ -z "$PROMPT_FILE" ]; then
  usage
  exit 2
fi

if [ -z "${GITHUB_TOKEN:-}" ]; then
  echo "GITHUB_TOKEN is required." >&2
  exit 2
fi
CHAT_COMPLETIONS_URL="${SYNCLINATOR_CHAT_COMPLETIONS_URL:-}"
if [ -z "$CHAT_COMPLETIONS_URL" ]; then
  echo "SYNCLINATOR_CHAT_COMPLETIONS_URL is required." >&2
  exit 2
fi

API_ROOT="${GITHUB_API_URL:-https://api.github.com}"
MODEL="${SYNCLINATOR_MODEL:-openai/gpt-5.4}"
BYOK_ALIAS="${SYNCLINATOR_CF_AIG_BYOK_ALIAS:-}"
tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

commit_exists() {
  git cat-file -e "$1^{commit}" 2>/dev/null
}

is_cloudflare_gateway_url() {
  case "$CHAT_COMPLETIONS_URL" in
    https://gateway.ai.cloudflare.com/*|http://gateway.ai.cloudflare.com/*) return 0 ;;
    *) return 1 ;;
  esac
}

if is_cloudflare_gateway_url; then
  if [ -z "${SYNCLINATOR_PROVIDER_API_KEY:-}" ] && [ -z "${SYNCLINATOR_CF_AIG_TOKEN:-}" ]; then
    echo "Either SYNCLINATOR_PROVIDER_API_KEY or SYNCLINATOR_CF_AIG_TOKEN is required for Cloudflare AI Gateway." >&2
    exit 2
  fi
elif [ -z "${SYNCLINATOR_PROVIDER_API_KEY:-}" ]; then
  echo "SYNCLINATOR_PROVIDER_API_KEY is required for direct provider endpoints." >&2
  exit 2
fi

if commit_exists "$BASE_SHA"; then
  REVIEW_BASE_SHA="$BASE_SHA"
elif commit_exists "$FALLBACK_BASE_SHA"; then
  REVIEW_BASE_SHA="$FALLBACK_BASE_SHA"
else
  echo "Neither review base SHA nor fallback base SHA exists in the local git object database." >&2
  exit 1
fi

is_markdown_path() {
  case "$1" in
    *.md|*.mdx|*.markdown) return 0 ;;
    *) return 1 ;;
  esac
}

is_test_path() {
  local path="$1"
  local name
  name="$(basename "$path")"
  case "$path" in
    tests/*|*/tests/*|test/*|*/test/*|__tests__/*|*/__tests__/*|spec/*|*/spec/*|specs/*|*/specs/*) return 0 ;;
  esac
  case "$name" in
    test_*|*_test.py) return 0 ;;
    *) return 1 ;;
  esac
}

display_path_from_numstat_path() {
  local path="$1"
  if [[ "$path" == *" => "* ]]; then
    path="${path##* => }"
    path="${path#\{}"
    path="${path%\}}"
  fi
  printf '%s' "$path"
}

changed_lines=0
while IFS=$'\t' read -r added deleted raw_path; do
  [ -z "${raw_path:-}" ] && continue
  path="$(display_path_from_numstat_path "$raw_path")"
  if is_markdown_path "$path" || is_test_path "$path"; then
    continue
  fi
  if [ "$added" = "-" ] || [ "$deleted" = "-" ]; then
    continue
  fi
  changed_lines=$((changed_lines + added + deleted))
done < <(git diff --numstat --find-renames "$REVIEW_BASE_SHA" "$HEAD_SHA")

truncate_file() {
  local path="$1"
  local limit="$2"
  local size
  size="$(wc -c < "$path" | tr -d ' ')"
  if [ "$size" -le "$limit" ]; then
    cat "$path"
  else
    head -c "$limit" "$path"
    printf '\n\n[truncated %s characters]\n' "$((size - limit))"
  fi
}

fetch_existing_comment() {
  : > "$tmpdir/comments.jsonl"
  local page=1
  while :; do
    local page_path="$tmpdir/comments-${page}.json"
    curl --fail --silent --show-error \
      -H "Accept: application/vnd.github+json" \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      "${API_ROOT}/repos/${REPO}/issues/${PR_NUMBER}/comments?per_page=100&page=${page}" > "$page_path"

    local count
    count="$(jq 'length' "$page_path")"
    [ "$count" = "0" ] && break
    jq -c '.[]' "$page_path" >> "$tmpdir/comments.jsonl"
    page=$((page + 1))
  done

  if [ ! -s "$tmpdir/comments.jsonl" ]; then
    return 0
  fi

  jq -rs --arg marker "$MARKER" '
    map(select((.body // "" | startswith($marker)) and (.user.type == "Bot")))
    | sort_by(.id)
    | last // {}
  ' "$tmpdir/comments.jsonl" > "$tmpdir/existing-comment.json"
}

fetch_existing_comment
comment_id="$(jq -r '.id // empty' "$tmpdir/existing-comment.json" 2>/dev/null || true)"
jq -r '.body // ""' "$tmpdir/existing-comment.json" 2>/dev/null > "$tmpdir/previous-comment.md" || true

git diff --name-status --find-renames "$REVIEW_BASE_SHA" "$HEAD_SHA" > "$tmpdir/name-status.txt"
git diff --unified=80 --find-renames "$REVIEW_BASE_SHA" "$HEAD_SHA" > "$tmpdir/diff.patch"
truncate_file "$tmpdir/diff.patch" "$MAX_DIFF_CHARS" > "$tmpdir/diff-truncated.patch"
truncate_file "$tmpdir/previous-comment.md" "$MAX_PREVIOUS_COMMENT_CHARS" > "$tmpdir/previous-comment-truncated.md"

: > "$tmpdir/file-context.md"
remaining="$MAX_FILE_CONTEXT_CHARS"
while IFS= read -r path; do
  [ -z "$path" ] && continue
  is_markdown_path "$path" && continue
  if ! git cat-file -e "${HEAD_SHA}:${path}" 2>/dev/null; then
    continue
  fi
  blob_path="$tmpdir/blob"
  if ! git show "${HEAD_SHA}:${path}" > "$blob_path" 2>/dev/null; then
    continue
  fi
  if LC_ALL=C grep -q $'\000' "$blob_path"; then
    continue
  fi
  snippet_path="$tmpdir/snippet"
  {
    printf '\n\n### %s\n```text\n' "$path"
    cat "$blob_path"
    printf '\n```\n'
  } > "$snippet_path"
  snippet_size="$(wc -c < "$snippet_path" | tr -d ' ')"
  if [ "$snippet_size" -gt "$remaining" ]; then
    head -c "$remaining" "$snippet_path" >> "$tmpdir/file-context.md"
    remaining=0
  else
    cat "$snippet_path" >> "$tmpdir/file-context.md"
    remaining=$((remaining - snippet_size))
  fi
  [ "$remaining" -le 0 ] && break
done < <(git diff --name-only --diff-filter=ACMR "$REVIEW_BASE_SHA" "$HEAD_SHA")

: > "$tmpdir/repository-context.md"
for path in AGENTS.md .cursor/rules/00-project-overview.mdc .cursor/rules/01-code-conventions.mdc; do
  if [ -f "$path" ]; then
    {
      printf '\n\n### %s\n```markdown\n' "$path"
      cat "$path"
      printf '\n```\n'
    } >> "$tmpdir/repository-context.md"
  fi
done
{
  printf '\n\n### repository file map\n```text\n'
  git ls-tree -r --name-only "$HEAD_SHA"
  printf '\n```\n'
} >> "$tmpdir/repository-context.md"
truncate_file "$tmpdir/repository-context.md" "$MAX_REPOSITORY_CONTEXT_CHARS" > "$tmpdir/repository-context-truncated.md"

{
  printf 'Repository: %s\n' "$REPO"
  printf 'Pull request: #%s\n' "$PR_NUMBER"
  printf 'Reviewed git range: %s..%s\n' "$REVIEW_BASE_SHA" "$HEAD_SHA"
  printf 'Reviewable changed lines excluding tests and markdown: %s\n\n' "$changed_lines"
  printf 'Previous Synclinator comment:\n'
  cat "$tmpdir/previous-comment-truncated.md"
  printf '\n\nChanged files:\n'
  cat "$tmpdir/name-status.txt"
  printf '\n\nChanged file context:\n'
  if [ -s "$tmpdir/file-context.md" ]; then cat "$tmpdir/file-context.md"; else printf '(none)\n'; fi
  printf '\n\nRepository context:\n'
  cat "$tmpdir/repository-context-truncated.md"
  printf '\n\nDiff:\n'
  cat "$tmpdir/diff-truncated.patch"
} > "$tmpdir/review-context.md"

jq -n \
  --rawfile prompt "$PROMPT_FILE" \
  --rawfile review_context "$tmpdir/review-context.md" \
  --arg model "$MODEL" \
  '{
    model: $model,
    temperature: 0,
    messages: [
      {role: "system", content: $prompt},
      {role: "user", content: $review_context}
    ]
  }' > "$tmpdir/gateway-request.json"

headers=(-H "Content-Type: application/json")
if is_cloudflare_gateway_url; then
  if [ -n "$BYOK_ALIAS" ]; then
    headers+=(-H "cf-aig-byok-alias: ${BYOK_ALIAS}")
  elif [ -n "${SYNCLINATOR_PROVIDER_API_KEY:-}" ]; then
    headers+=(-H "Authorization: Bearer ${SYNCLINATOR_PROVIDER_API_KEY}")
  fi
  if [ -n "${SYNCLINATOR_CF_AIG_TOKEN:-}" ]; then
    headers+=(-H "cf-aig-authorization: Bearer ${SYNCLINATOR_CF_AIG_TOKEN}")
  fi
else
  headers+=(-H "Authorization: Bearer ${SYNCLINATOR_PROVIDER_API_KEY}")
fi

set +e
http_status="$(
  curl --silent --show-error \
    --write-out "%{http_code}" \
    --output "$tmpdir/gateway-response.json" \
    "${headers[@]}" \
    --data-binary "@$tmpdir/gateway-request.json" \
    "$CHAT_COMPLETIONS_URL"
)"
curl_status=$?
set -e

if [ "$curl_status" -ne 0 ]; then
  echo "Synclinator chat completions request failed before receiving a response." >&2
  exit "$curl_status"
fi

case "$http_status" in
  2*) ;;
  *)
    echo "Synclinator chat completions request failed with HTTP ${http_status}." >&2
    if [ -s "$tmpdir/gateway-response.json" ]; then
      jq -r '.error.message? // .message? // .error? // .' "$tmpdir/gateway-response.json" >&2 \
        || cat "$tmpdir/gateway-response.json" >&2
    fi
    exit 1
    ;;
esac

jq -r '.choices[0].message.content // empty' "$tmpdir/gateway-response.json" > "$tmpdir/review-content.raw"
if jq . "$tmpdir/review-content.raw" > "$tmpdir/review-result.json" 2>/dev/null; then
  :
else
  awk '
    /^```/ {
      if (in_fence) {
        exit
      }
      in_fence = 1
      next
    }
    in_fence {
      print
    }
  ' "$tmpdir/review-content.raw" > "$tmpdir/review-content-fenced.json"
  if ! jq . "$tmpdir/review-content-fenced.json" > "$tmpdir/review-result.json" 2>/dev/null; then
    echo "Synclinator response did not contain valid review JSON." >&2
    exit 1
  fi
fi

score="$(jq -r '.score' "$tmpdir/review-result.json")"
critical_count="$(jq '.critical | length' "$tmpdir/review-result.json")"
warning_count="$(jq '.warning | length' "$tmpdir/review-result.json")"

jq -r '
  def findings($items; $empty):
    if ($items | length) == 0 then $empty
    else
      $items
      | map("- **\(.title)**\n  - Location: `\(.location)`\n  - Impact: \(.impact)\n  - Recommendation: \(.recommendation)")
      | join("\n")
    end;

  "### Summary\n" + (.summary | rtrimstr("\n")) + "\n\n"
  + "### Critical\n" + findings(.critical; "No critical issues found.") + "\n\n"
  + "### Warning\n" + findings(.warning; "No warnings found.") + "\n\n"
  + "### Suggestion\n" + findings(.suggestion; "No suggestions.")
' "$tmpdir/review-result.json" > "$tmpdir/rendered-blocks.md"

auto_approved=false
if awk "BEGIN { exit !($score >= 4.0) }" \
  && [ "$changed_lines" -lt 500 ] \
  && [ "$critical_count" -eq 0 ] \
  && [ "$warning_count" -eq 0 ]; then
  auto_approved=true
fi

if [ "$critical_count" -gt 0 ]; then
  status="Blocked by Critical findings"
elif [ "$warning_count" -gt 0 ]; then
  status="Warnings require remediation before approval"
else
  status="Review completed"
fi

if [ "$auto_approved" = "true" ]; then
  approval="PR has been approved automatically."
elif [ "$changed_lines" -ge 500 ]; then
  approval="Manual approval is required because this PR exceeds the 500-line automatic approval limit."
else
  approval="PR was not approved automatically."
fi

{
  printf '%s\n' "$MARKER"
  printf '## Synclinator Review\n\n'
  printf '**Score:** %.1f/5\n' "$score"
  printf '**Status:** %s\n' "$status"
  printf '**Approval:** %s\n' "$approval"
  printf '**Reviewable changed lines:** %s/500 (tests and markdown excluded)\n' "$changed_lines"
  printf '**Reviewed range:** `%s..%s`\n\n' "${REVIEW_BASE_SHA:0:12}" "${HEAD_SHA:0:12}"
  cat "$tmpdir/rendered-blocks.md"
} > "$tmpdir/comment.md"

if [ -n "$comment_id" ]; then
  jq -n --rawfile body "$tmpdir/comment.md" '{body: $body}' > "$tmpdir/comment-payload.json"
  curl --fail --silent --show-error \
    -X PATCH \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Content-Type: application/json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    --data-binary "@$tmpdir/comment-payload.json" \
    "${API_ROOT}/repos/${REPO}/issues/comments/${comment_id}" > "$tmpdir/comment-response.json"
else
  jq -n --rawfile body "$tmpdir/comment.md" '{body: $body}' > "$tmpdir/comment-payload.json"
  curl --fail --silent --show-error \
    -X POST \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Content-Type: application/json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    --data-binary "@$tmpdir/comment-payload.json" \
    "${API_ROOT}/repos/${REPO}/issues/${PR_NUMBER}/comments" > "$tmpdir/comment-response.json"
fi

final_comment_id="$(jq -r '.id' "$tmpdir/comment-response.json")"

if [ "$auto_approved" = "true" ]; then
  jq -n '{event: "APPROVE", body: "Synclinator approved this PR automatically."}' > "$tmpdir/approval-payload.json"
  curl --fail --silent --show-error \
    -X POST \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Content-Type: application/json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    --data-binary "@$tmpdir/approval-payload.json" \
    "${API_ROOT}/repos/${REPO}/pulls/${PR_NUMBER}/reviews" >/dev/null
fi

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  {
    printf 'comment_id=%s\n' "$final_comment_id"
    printf 'auto_approved=%s\n' "$auto_approved"
    printf 'critical_count=%s\n' "$critical_count"
    printf 'warning_count=%s\n' "$warning_count"
    printf 'score=%.1f\n' "$score"
    printf 'reviewable_changed_lines=%s\n' "$changed_lines"
  } >> "$GITHUB_OUTPUT"
fi

if [ "$critical_count" -gt 0 ]; then
  echo "Synclinator found Critical issues; failing the workflow to block merge." >&2
  exit 1
fi

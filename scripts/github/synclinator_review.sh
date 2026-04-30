#!/usr/bin/env bash
set -euo pipefail

MARKER="<!-- synclinator-review -->"
STATE_PREFIX="<!-- synclinator-state-v1: "
STATE_SUFFIX=" -->"
MAX_DIFF_CHARS=90000
MAX_FILE_CONTEXT_CHARS=90000
MAX_FILE_CONTEXT_PER_FILE_CHARS=25000
MAX_REPOSITORY_CONTEXT_CHARS=30000
MAX_PREVIOUS_COMMENT_CHARS=12000

usage() {
  echo "Usage: $0 --repo <owner/repo> --pr-number <number> --base-sha <sha> --fallback-base-sha <sha> --head-sha <sha> --prompt-file <path> [--dry-run] [--review-result-file <path>] [--previous-comment-file <path>] [--dry-run-output <path>]" >&2
}

REPO=""
PR_NUMBER=""
BASE_SHA=""
FALLBACK_BASE_SHA=""
HEAD_SHA=""
PROMPT_FILE=""
DRY_RUN=false
REVIEW_RESULT_FILE=""
PREVIOUS_COMMENT_FILE=""
DRY_RUN_OUTPUT=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --pr-number) PR_NUMBER="$2"; shift 2 ;;
    --base-sha) BASE_SHA="$2"; shift 2 ;;
    --fallback-base-sha) FALLBACK_BASE_SHA="$2"; shift 2 ;;
    --head-sha) HEAD_SHA="$2"; shift 2 ;;
    --prompt-file) PROMPT_FILE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    --review-result-file) REVIEW_RESULT_FILE="$2"; shift 2 ;;
    --previous-comment-file) PREVIOUS_COMMENT_FILE="$2"; shift 2 ;;
    --dry-run-output) DRY_RUN_OUTPUT="$2"; shift 2 ;;
    *) usage; exit 2 ;;
  esac
done

if [ -z "$REPO" ] || [ -z "$PR_NUMBER" ] || [ -z "$BASE_SHA" ] || [ -z "$FALLBACK_BASE_SHA" ] || [ -z "$HEAD_SHA" ] || [ -z "$PROMPT_FILE" ]; then
  usage
  exit 2
fi

if [ "$DRY_RUN" != "true" ] && [ -z "${GITHUB_TOKEN:-}" ]; then
  echo "GITHUB_TOKEN is required." >&2
  exit 2
fi
CHAT_COMPLETIONS_URL="${SYNCLINATOR_CHAT_COMPLETIONS_URL:-}"
if [ -n "$REVIEW_RESULT_FILE" ] && [ ! -f "$REVIEW_RESULT_FILE" ]; then
  echo "Review result file does not exist: $REVIEW_RESULT_FILE" >&2
  exit 2
fi
if [ -n "$PREVIOUS_COMMENT_FILE" ] && [ ! -f "$PREVIOUS_COMMENT_FILE" ]; then
  echo "Previous comment file does not exist: $PREVIOUS_COMMENT_FILE" >&2
  exit 2
fi
if [ -z "$CHAT_COMPLETIONS_URL" ] && [ -z "$REVIEW_RESULT_FILE" ]; then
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

base64_decode_file() {
  local input_path="$1"
  local output_path="$2"

  if base64 --decode "$input_path" > "$output_path" 2>/dev/null; then
    return 0
  fi
  if base64 -d "$input_path" > "$output_path" 2>/dev/null; then
    return 0
  fi
  if base64 -D -i "$input_path" -o "$output_path" 2>/dev/null; then
    return 0
  fi
  return 1
}

is_cloudflare_gateway_url() {
  case "$CHAT_COMPLETIONS_URL" in
    https://gateway.ai.cloudflare.com/*|http://gateway.ai.cloudflare.com/*) return 0 ;;
    *) return 1 ;;
  esac
}

if [ -n "$REVIEW_RESULT_FILE" ]; then
  :
elif is_cloudflare_gateway_url; then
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

is_source_path() {
  local path="$1"
  if is_markdown_path "$path" || is_test_path "$path"; then
    return 1
  fi
  case "$path" in
    *.py|*.sh|*.yml|*.yaml|*.json|*.toml|*.sql|Dockerfile|Makefile|docker-compose*) return 0 ;;
    *) return 1 ;;
  esac
}

classify_path() {
  local path="$1"
  local lower
  lower="$(printf '%s' "$path" | tr '[:upper:]' '[:lower:]')"

  if is_test_path "$path"; then
    printf 'Tests'
  elif is_markdown_path "$path"; then
    printf 'Docs'
  elif [[ "$lower" == .github/* ]] || [[ "$lower" == *workflow* ]] || [[ "$lower" == *ci* ]]; then
    printf 'Docs/CI/Workflow'
  elif [[ "$lower" == migrations/* ]] || [[ "$lower" == *database* ]] || [[ "$lower" == *postgres* ]] || [[ "$lower" == *sql* ]]; then
    printf 'Data/Migrations/Persistence'
  elif [[ "$lower" == framework/llm/* ]] || [[ "$lower" == *llm* ]] || [[ "$lower" == *model_policy* ]] || [[ "$lower" == *budget* ]]; then
    printf 'LLM/Provider/Budget/Policy'
  elif [[ "$lower" == *auth* ]] || [[ "$lower" == *principal* ]] || [[ "$lower" == *permission* ]] || [[ "$lower" == *tenant* ]]; then
    printf 'Security/Auth/Authorization'
  elif [[ "$lower" == app/endpoints/* ]] || [[ "$lower" == app/asgi.py ]] || [[ "$lower" == *schema* ]]; then
    printf 'API Contracts'
  elif [[ "$lower" == *background* ]] || [[ "$lower" == *async* ]] || [[ "$lower" == *batch* ]] || [[ "$lower" == *sleep_time* ]]; then
    printf 'Background Tasks/Concurrency'
  else
    printf 'Code Quality/Maintainability'
  fi
}

risk_score_for() {
  local category="$1"
  local changed="$2"
  local score
  case "$category" in
    "Security/Auth/Authorization") score=80 ;;
    "Data/Migrations/Persistence") score=75 ;;
    "LLM/Provider/Budget/Policy") score=70 ;;
    "API Contracts") score=60 ;;
    "Background Tasks/Concurrency") score=55 ;;
    "Code Quality/Maintainability") score=40 ;;
    "Docs/CI/Workflow") score=30 ;;
    "Tests") score=20 ;;
    "Docs") score=10 ;;
    *) score=35 ;;
  esac
  if [ "$changed" -ge 200 ]; then
    score=$((score + 15))
  elif [ "$changed" -ge 50 ]; then
    score=$((score + 8))
  fi
  printf '%s' "$score"
}

risk_reason_for() {
  local category="$1"
  case "$category" in
    "Security/Auth/Authorization") printf 'auth, tenant, or principal boundary changed' ;;
    "Data/Migrations/Persistence") printf 'migration, database, or persistence behavior changed' ;;
    "LLM/Provider/Budget/Policy") printf 'LLM provider, model policy, or budget behavior changed' ;;
    "API Contracts") printf 'public endpoint or request/response behavior changed' ;;
    "Background Tasks/Concurrency") printf 'background task, async, batch, or concurrency behavior changed' ;;
    "Docs/CI/Workflow") printf 'workflow or CI behavior changed' ;;
    "Tests") printf 'test coverage changed' ;;
    "Docs") printf 'documentation changed' ;;
    *) printf 'application code changed' ;;
  esac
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

full_source_file_count=0
full_test_file_count=0
full_elevated_risk_file_count=0
while IFS=$'\t' read -r _added _deleted raw_path; do
  [ -z "${raw_path:-}" ] && continue
  path="$(display_path_from_numstat_path "$raw_path")"
  category="$(classify_path "$path")"

  if is_source_path "$path"; then
    full_source_file_count=$((full_source_file_count + 1))
  fi
  if is_test_path "$path"; then
    full_test_file_count=$((full_test_file_count + 1))
  fi
  case "$category" in
    "Security/Auth/Authorization"|"Data/Migrations/Persistence"|"API Contracts")
      full_elevated_risk_file_count=$((full_elevated_risk_file_count + 1))
      ;;
  esac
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

file_size_exceeds() {
  local path="$1"
  local limit="$2"
  local size
  size="$(wc -c < "$path" | tr -d ' ')"
  [ "$size" -gt "$limit" ]
}

contains_nul() {
  local path="$1"
  local original_size
  local without_nul_size
  original_size="$(wc -c < "$path" | tr -d ' ')"
  without_nul_size="$(LC_ALL=C tr -d '\000' < "$path" | wc -c | tr -d ' ')"
  [ "$without_nul_size" != "$original_size" ]
}

count_potential_secret_literals() {
  local input_path="$1"
  local known_secret_pattern
  local generic_secret_assignment_pattern
  local count

  known_secret_pattern='(sk-or-v1-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}'
  known_secret_pattern+='|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}'
  known_secret_pattern+='|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{20,}'
  known_secret_pattern+='|cfut_[A-Za-z0-9_-]{20,}|nvapi-[A-Za-z0-9_-]{20,}'
  known_secret_pattern+='|-----BEGIN (RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY-----)'
  generic_secret_assignment_pattern='(api[_-]?key|secret|token|password|private[_-]?key|access[_-]?key)'
  generic_secret_assignment_pattern+=".{0,40}(:=|=|:)[[:space:]]*[\"'][A-Za-z0-9_+=:-]{24,}[\"']"

  count="$(
    grep -E '^\+[^+]' "$input_path" \
      | grep -Eiv '(example|placeholder|dummy|fake|test|mock|sample|redacted|not[-_ ]?a[-_ ]?secret)' \
      | grep -Eic "${known_secret_pattern}|${generic_secret_assignment_pattern}" \
      || true
  )"
  printf '%s' "${count:-0}"
}

write_fallback_review_result() {
  local summary="$1"
  jq -n --arg summary "$summary" '{
    score: 3,
    summary: $summary,
    resolved_previous_finding_keys: [],
    critical: [],
    warning: [],
    suggestion: []
  }'
}

language_for_path() {
  local path="$1"
  local name
  name="$(basename "$path")"

  case "$name" in
    Dockerfile|Containerfile) printf 'dockerfile'; return ;;
    Makefile|GNUmakefile) printf 'makefile'; return ;;
  esac

  case "$path" in
    *.py|*.pyi) printf 'python' ;;
    *.js|*.mjs|*.cjs) printf 'javascript' ;;
    *.jsx) printf 'jsx' ;;
    *.ts|*.mts|*.cts) printf 'typescript' ;;
    *.tsx) printf 'tsx' ;;
    *.go) printf 'go' ;;
    *.rs) printf 'rust' ;;
    *.java) printf 'java' ;;
    *.kt|*.kts) printf 'kotlin' ;;
    *.swift) printf 'swift' ;;
    *.rb) printf 'ruby' ;;
    *.php) printf 'php' ;;
    *.cs) printf 'csharp' ;;
    *.c|*.h) printf 'c' ;;
    *.cc|*.cpp|*.cxx|*.hpp|*.hh|*.hxx) printf 'cpp' ;;
    *.sh|*.bash|*.zsh) printf 'bash' ;;
    *.ps1) printf 'powershell' ;;
    *.yml|*.yaml) printf 'yaml' ;;
    *.json|*.jsonc) printf 'json' ;;
    *.toml) printf 'toml' ;;
    *.ini|*.cfg|*.conf) printf 'ini' ;;
    *.sql) printf 'sql' ;;
    *.tf|*.tfvars) printf 'hcl' ;;
    *.graphql|*.gql) printf 'graphql' ;;
    *.proto) printf 'protobuf' ;;
    *.html|*.htm) printf 'html' ;;
    *.css) printf 'css' ;;
    *.scss) printf 'scss' ;;
    *.less) printf 'less' ;;
    *.xml) printf 'xml' ;;
    *.md|*.mdx|*.markdown) printf 'markdown' ;;
    *.vue) printf 'vue' ;;
    *.svelte) printf 'svelte' ;;
    *.dart) printf 'dart' ;;
    *.lua) printf 'lua' ;;
    *.r|*.R) printf 'r' ;;
    *.ex|*.exs) printf 'elixir' ;;
    *.erl|*.hrl) printf 'erlang' ;;
    *.clj|*.cljs|*.cljc) printf 'clojure' ;;
    *.pl|*.pm) printf 'perl' ;;
    *) printf 'text' ;;
  esac
}

find_evidence_line() {
  local source_path="$1"
  local evidence="$2"
  local token
  local lower_token
  local line
  local prefer_underscore

  for prefer_underscore in true false; do
    while IFS= read -r token; do
      [ -z "$token" ] && continue
      if [ "$prefer_underscore" = "true" ] && [[ "$token" != *_* ]]; then
        continue
      fi
      lower_token="$(printf '%s' "$token" | tr '[:upper:]' '[:lower:]')"
      case "$lower_token" in
        this|that|with|from|into|when|where|which|should|could|would|there|their|models|model|provider|endpoint|returns|raw|line|code|tenant|admins|submit|invalid|causing|calls|fail|policy|error|string|field|fields|default|public|helper|function|stored|test|impact|recommendation|evidence|render|renders|rendered|impacted|critical|warning|suggestion|alter|table|column|exists|jsonb|null)
          continue
          ;;
      esac
      if [[ "$token" != *_* && "$token" != *[A-Z]* && "${#token}" -lt 8 ]]; then
        continue
      fi

      line="$(git show "${HEAD_SHA}:${source_path}" | grep -nF -m 1 -- "$token" | cut -d: -f1 || true)"
      if [[ "$line" =~ ^[0-9]+$ ]]; then
        printf '%s' "$line"
        return 0
      fi
    done < <(printf '%s' "$evidence" | grep -Eo '[A-Za-z_][A-Za-z0-9_]{2,}' | awk '!seen[$0]++')
  done

  return 1
}

write_location_snippet() {
  local location="$1"
  local evidence="$2"
  local output_path="$3"
  local source_path
  local raw_line
  local line_number
  local total_lines
  local start_line
  local end_line

  if [[ "$location" != *:* ]]; then
    return 1
  fi

  source_path="${location%:*}"
  raw_line="${location##*:}"
  line_number="$(printf '%s' "$raw_line" | sed -E 's/^([0-9]+).*/\1/')"
  if ! [[ "$line_number" =~ ^[0-9]+$ ]] || [ "$line_number" -lt 1 ]; then
    return 1
  fi
  if ! git cat-file -e "${HEAD_SHA}:${source_path}" 2>/dev/null; then
    return 1
  fi

  line_number="$(find_evidence_line "$source_path" "$evidence" || true)"
  if [ -z "$line_number" ]; then
    line_number="$(printf '%s' "$raw_line" | sed -E 's/^([0-9]+).*/\1/')"
  fi
  if ! [[ "$line_number" =~ ^[0-9]+$ ]] || [ "$line_number" -lt 1 ]; then
    return 1
  fi

  total_lines="$(git show "${HEAD_SHA}:${source_path}" | wc -l | tr -d ' ')"
  if [ "$line_number" -gt "$total_lines" ]; then
    return 1
  fi

  start_line=$((line_number - 3))
  if [ "$start_line" -lt 1 ]; then
    start_line=1
  fi
  end_line=$((line_number + 3))
  if [ "$end_line" -gt "$total_lines" ]; then
    end_line="$total_lines"
  fi

  git show "${HEAD_SHA}:${source_path}" | sed -n "${start_line},${end_line}p" > "$output_path"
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

if [ "$DRY_RUN" = "true" ]; then
  if [ -n "$PREVIOUS_COMMENT_FILE" ]; then
    jq -n --rawfile body "$PREVIOUS_COMMENT_FILE" '{id: "dry-run", body: $body, user: {type: "Bot"}}' \
      > "$tmpdir/existing-comment.json"
  else
    printf '{}\n' > "$tmpdir/existing-comment.json"
  fi
else
  fetch_existing_comment
fi
comment_id="$(jq -r '.id // empty' "$tmpdir/existing-comment.json" 2>/dev/null || true)"
jq -r '.body // ""' "$tmpdir/existing-comment.json" 2>/dev/null > "$tmpdir/previous-comment.md" || true
sed '/^<!-- synclinator-state-v1: /d' "$tmpdir/previous-comment.md" > "$tmpdir/previous-comment-visible.md"

awk -v prefix="$STATE_PREFIX" -v suffix="$STATE_SUFFIX" '
  index($0, prefix) == 1 {
    line = substr($0, length(prefix) + 1)
    if (suffix != "" && substr(line, length(line) - length(suffix) + 1) == suffix) {
      line = substr(line, 1, length(line) - length(suffix))
    }
    print line
    exit
  }
' "$tmpdir/previous-comment.md" > "$tmpdir/previous-state.b64"

if [ -s "$tmpdir/previous-state.b64" ] \
  && base64_decode_file "$tmpdir/previous-state.b64" "$tmpdir/previous-state.raw" \
  && jq . "$tmpdir/previous-state.raw" > "$tmpdir/previous-state.json" 2>/dev/null; then
  :
else
  printf '{}\n' > "$tmpdir/previous-state.json"
fi

jq '
  [
    .open_findings[]?
    | select((.severity == "critical" or .severity == "warning") and ((.state_key? | type) == "string"))
  ]
' "$tmpdir/previous-state.json" > "$tmpdir/previous-open-findings.json"

previous_repository="$(jq -r '.repository // empty' "$tmpdir/previous-state.json")"
previous_pr_number="$(jq -r '.pr_number // empty' "$tmpdir/previous-state.json")"
previous_full_base="$(jq -r '.full_review_base_sha // empty' "$tmpdir/previous-state.json")"
previous_reviewed_head="$(jq -r '.reviewed_head_sha // empty' "$tmpdir/previous-state.json")"

REVIEW_START_SHA="$REVIEW_BASE_SHA"
review_mode="full"
reuse_previous_result=false
if [ "$previous_repository" = "$REPO" ] \
  && [ "$previous_pr_number" = "$PR_NUMBER" ] \
  && [ "$previous_full_base" = "$REVIEW_BASE_SHA" ] \
  && [ -n "$previous_reviewed_head" ] \
  && commit_exists "$previous_reviewed_head" \
  && git merge-base --is-ancestor "$previous_reviewed_head" "$HEAD_SHA"; then
  REVIEW_START_SHA="$previous_reviewed_head"
  if [ "$previous_reviewed_head" = "$HEAD_SHA" ] \
    && jq -e '
      (.review_result? | type) == "object"
      and ((.review_result.score? | type) == "number")
      and ((.review_result.critical? | type) == "array")
      and ((.review_result.warning? | type) == "array")
      and ((.review_result.suggestion? | type) == "array")
    ' "$tmpdir/previous-state.json" >/dev/null; then
    review_mode="unchanged"
    reuse_previous_result=true
  else
    review_mode="incremental"
  fi
elif [ -n "$previous_reviewed_head" ]; then
  review_mode="full_state_reset"
fi

review_changed_lines=0
while IFS=$'\t' read -r added deleted raw_path; do
  [ -z "${raw_path:-}" ] && continue
  path="$(display_path_from_numstat_path "$raw_path")"
  if is_markdown_path "$path" || is_test_path "$path"; then
    continue
  fi
  if [ "$added" = "-" ] || [ "$deleted" = "-" ]; then
    continue
  fi
  review_changed_lines=$((review_changed_lines + added + deleted))
done < <(git diff --numstat --find-renames "$REVIEW_START_SHA" "$HEAD_SHA")

git diff --name-status --find-renames "$REVIEW_START_SHA" "$HEAD_SHA" > "$tmpdir/name-status.txt"
git diff --numstat --find-renames "$REVIEW_START_SHA" "$HEAD_SHA" > "$tmpdir/numstat.txt"
git diff --unified=80 --find-renames "$REVIEW_START_SHA" "$HEAD_SHA" > "$tmpdir/diff.patch"
if file_size_exceeds "$tmpdir/diff.patch" "$MAX_DIFF_CHARS"; then
  diff_truncated=true
else
  diff_truncated=false
fi
truncate_file "$tmpdir/diff.patch" "$MAX_DIFF_CHARS" > "$tmpdir/diff-truncated.patch"
if file_size_exceeds "$tmpdir/previous-comment-visible.md" "$MAX_PREVIOUS_COMMENT_CHARS"; then
  previous_comment_truncated=true
else
  previous_comment_truncated=false
fi
truncate_file "$tmpdir/previous-comment-visible.md" "$MAX_PREVIOUS_COMMENT_CHARS" > "$tmpdir/previous-comment-truncated.md"

: > "$tmpdir/file-manifest.jsonl"
while IFS=$'\t' read -r added deleted raw_path; do
  [ -z "${raw_path:-}" ] && continue
  path="$(display_path_from_numstat_path "$raw_path")"
  binary=false
  added_count="$added"
  deleted_count="$deleted"
  if [ "$added" = "-" ] || [ "$deleted" = "-" ]; then
    binary=true
    added_count=0
    deleted_count=0
  fi
  total_changed=$((added_count + deleted_count))
  category="$(classify_path "$path")"
  risk_score="$(risk_score_for "$category" "$total_changed")"
  risk_reason="$(risk_reason_for "$category")"
  if is_markdown_path "$path"; then is_markdown=true; else is_markdown=false; fi
  if is_test_path "$path"; then is_test=true; else is_test=false; fi
  if is_source_path "$path"; then is_source=true; else is_source=false; fi

  jq -cn \
    --arg path "$path" \
    --arg category "$category" \
    --arg risk_reason "$risk_reason" \
    --argjson added "$added_count" \
    --argjson deleted "$deleted_count" \
    --argjson total_changed "$total_changed" \
    --argjson binary "$binary" \
    --argjson is_markdown "$is_markdown" \
    --argjson is_test "$is_test" \
    --argjson is_source "$is_source" \
    --argjson risk_score "$risk_score" \
    '{
      path: $path,
      added: $added,
      deleted: $deleted,
      total_changed: $total_changed,
      binary: $binary,
      is_markdown: $is_markdown,
      is_test: $is_test,
      is_source: $is_source,
      category: $category,
      risk_score: $risk_score,
      risk_reason: $risk_reason
    }' >> "$tmpdir/file-manifest.jsonl"
done < "$tmpdir/numstat.txt"
jq -s '.' "$tmpdir/file-manifest.jsonl" > "$tmpdir/file-manifest.json"

git diff --unified=0 --find-renames "$REVIEW_START_SHA" "$HEAD_SHA" > "$tmpdir/diff-zero.patch"
grep -E '^\+[^+]' "$tmpdir/diff-zero.patch" > "$tmpdir/added-lines.txt" || true
possible_secret_count="$(count_potential_secret_literals "$tmpdir/added-lines.txt")"
possible_secret_count="${possible_secret_count:-0}"

git diff --unified=0 --find-renames "$REVIEW_BASE_SHA" "$HEAD_SHA" > "$tmpdir/full-diff-zero.patch"
grep -E '^\+[^+]' "$tmpdir/full-diff-zero.patch" > "$tmpdir/full-added-lines.txt" || true
full_possible_secret_count="$(count_potential_secret_literals "$tmpdir/full-added-lines.txt")"
full_possible_secret_count="${full_possible_secret_count:-0}"

source_file_count="$(jq '[.[] | select(.is_source)] | length' "$tmpdir/file-manifest.json")"
test_file_count="$(jq '[.[] | select(.is_test)] | length' "$tmpdir/file-manifest.json")"
markdown_file_count="$(jq '[.[] | select(.is_markdown)] | length' "$tmpdir/file-manifest.json")"
migration_file_count="$(jq '[.[] | select(.path | startswith("migrations/"))] | length' "$tmpdir/file-manifest.json")"
workflow_file_count="$(jq '[.[] | select(.category == "Docs/CI/Workflow")] | length' "$tmpdir/file-manifest.json")"
auth_sensitive_file_count="$(jq '[.[] | select(.category == "Security/Auth/Authorization")] | length' "$tmpdir/file-manifest.json")"
llm_sensitive_file_count="$(jq '[.[] | select(.category == "LLM/Provider/Budget/Policy")] | length' "$tmpdir/file-manifest.json")"
api_contract_file_count="$(jq '[.[] | select(.category == "API Contracts")] | length' "$tmpdir/file-manifest.json")"

missing_downgrade_count=0
while IFS= read -r migration_path; do
  [ -z "$migration_path" ] && continue
  if ! git show "${HEAD_SHA}:${migration_path}" 2>/dev/null | grep -q 'def downgrade'; then
    missing_downgrade_count=$((missing_downgrade_count + 1))
  fi
done < <(jq -r '.[] | select(.path | startswith("migrations/")) | .path' "$tmpdir/file-manifest.json")

{
  printf '### Review Manifest\n\n'
  printf '#### Deterministic Signals\n\n'
  printf '| Signal | Value |\n'
  printf '|---|---:|\n'
  printf '| Review mode | `%s` |\n' "$review_mode"
  printf '| Full PR reviewable changed lines | `%s` |\n' "$changed_lines"
  printf '| Current review changed lines | `%s` |\n' "$review_changed_lines"
  printf '| Full PR source files changed | `%s` |\n' "$full_source_file_count"
  printf '| Full PR test files changed | `%s` |\n' "$full_test_file_count"
  printf '| Full PR elevated-risk files changed | `%s` |\n' "$full_elevated_risk_file_count"
  printf '| Source files changed in current review | `%s` |\n' "$source_file_count"
  printf '| Test files changed in current review | `%s` |\n' "$test_file_count"
  printf '| Markdown files changed in current review | `%s` |\n' "$markdown_file_count"
  printf '| Migration files changed in current review | `%s` |\n' "$migration_file_count"
  printf '| Current-review migrations missing `downgrade` | `%s` |\n' "$missing_downgrade_count"
  printf '| Workflow/CI files changed in current review | `%s` |\n' "$workflow_file_count"
  printf '| Auth/authorization-sensitive files changed in current review | `%s` |\n' "$auth_sensitive_file_count"
  printf '| LLM/provider/budget-sensitive files changed in current review | `%s` |\n' "$llm_sensitive_file_count"
  printf '| API contract files changed in current review | `%s` |\n' "$api_contract_file_count"
  printf '| Possible committed credential literals in full PR | `%s` |\n' "$full_possible_secret_count"
  printf '| Possible committed credential literals in current review | `%s` |\n\n' "$possible_secret_count"
  printf '#### Review Focus\n\n'
  if [ "$changed_lines" -ge 500 ]; then
    printf -- '- Large PR: automatic approval is disabled; prioritize high-confidence risks over style-only feedback.\n'
  fi
  if [ "$full_elevated_risk_file_count" -gt 0 ] && [ "$full_test_file_count" -eq 0 ]; then
    printf -- '- Elevated-risk files changed without test files in the full PR; manual review is required.\n'
  fi
  if [ "$review_mode" = "incremental" ]; then
    printf -- '- Incremental review: inspect only the new commit range while preserving unresolved prior Critical and Warning findings.\n'
  elif [ "$review_mode" = "unchanged" ]; then
    printf -- '- No new commits since the last Synclinator review; prior normalized findings are being reused.\n'
  elif [ "$review_mode" = "full_state_reset" ]; then
    printf -- '- Previous review state was not applicable to this head/base; the full pull request diff is being reviewed again.\n'
  fi
  if [ "$source_file_count" -gt 0 ] && [ "$test_file_count" -eq 0 ]; then
    printf -- '- Source changed without test files in this PR; inspect whether existing coverage is sufficient.\n'
  fi
  if [ "$migration_file_count" -gt 0 ]; then
    printf -- '- Migration changed; inspect data safety, reversibility, and model/schema compatibility.\n'
  fi
  if [ "$missing_downgrade_count" -gt 0 ]; then
    printf -- '- One or more migration files do not define `downgrade`; verify that is intentional.\n'
  fi
  if [ "$possible_secret_count" -gt 0 ]; then
    printf -- '- Potential committed credential literals detected; inspect before merge.\n'
  fi
  if [ "$auth_sensitive_file_count" -gt 0 ]; then
    printf -- '- Auth or tenant-boundary files changed; inspect access control and tenant isolation carefully.\n'
  fi
  if [ "$llm_sensitive_file_count" -gt 0 ]; then
    printf -- '- LLM provider, model policy, or budget files changed; inspect fallback, key resolution, and cost controls.\n'
  fi
  if [ "$api_contract_file_count" -gt 0 ]; then
    printf -- '- API contract files changed; inspect request validation, response compatibility, and error mapping.\n'
  fi
  printf '\n#### Risk-Ranked Changed Files\n\n'
  if [ "$(jq 'length' "$tmpdir/file-manifest.json")" -eq 0 ]; then
    printf 'No files changed in the current review range.\n'
  else
    printf '| Risk | Category | File | +/- | Reason |\n'
    printf '|---:|---|---|---:|---|\n'
    jq -r '
      sort_by(-.risk_score, .path)
      | .[:50]
      | .[]
      | "| `\(.risk_score)` | \(.category) | `\(.path)` | `+\(.added)/-\(.deleted)` | \(.risk_reason) |"
    ' "$tmpdir/file-manifest.json"
  fi
  printf '\n#### Category Counts\n\n'
  if [ "$(jq 'length' "$tmpdir/file-manifest.json")" -eq 0 ]; then
    printf 'No changed-file categories in the current review range.\n'
  else
    printf '| Category | Files |\n'
    printf '|---|---:|\n'
    jq -r '
      sort_by(.category)
      | group_by(.category)
      | map({category: .[0].category, count: length})
      | sort_by(-.count, .category)
      | .[]
      | "| \(.category) | `\(.count)` |"
    ' "$tmpdir/file-manifest.json"
  fi
} > "$tmpdir/review-manifest.md"

: > "$tmpdir/file-context.md"
remaining="$MAX_FILE_CONTEXT_CHARS"
file_context_truncated=false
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
  if contains_nul "$blob_path"; then
    continue
  fi
  if file_size_exceeds "$blob_path" "$MAX_FILE_CONTEXT_PER_FILE_CHARS"; then
    file_context_truncated=true
  fi
  snippet_path="$tmpdir/snippet"
  {
    printf '\n\n### %s\n```text\n' "$path"
    truncate_file "$blob_path" "$MAX_FILE_CONTEXT_PER_FILE_CHARS"
    printf '\n```\n'
  } > "$snippet_path"
  snippet_size="$(wc -c < "$snippet_path" | tr -d ' ')"
  if [ "$snippet_size" -gt "$remaining" ]; then
    file_context_truncated=true
    head -c "$remaining" "$snippet_path" >> "$tmpdir/file-context.md"
    remaining=0
  else
    cat "$snippet_path" >> "$tmpdir/file-context.md"
    remaining=$((remaining - snippet_size))
  fi
  [ "$remaining" -le 0 ] && break
done < <(jq -r 'sort_by(-.risk_score, .path) | .[] | select(.binary | not) | .path' "$tmpdir/file-manifest.json")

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
if file_size_exceeds "$tmpdir/repository-context.md" "$MAX_REPOSITORY_CONTEXT_CHARS"; then
  repository_context_truncated=true
else
  repository_context_truncated=false
fi
truncate_file "$tmpdir/repository-context.md" "$MAX_REPOSITORY_CONTEXT_CHARS" > "$tmpdir/repository-context-truncated.md"
if [ "$diff_truncated" = "true" ] || [ "$file_context_truncated" = "true" ]; then
  model_context_truncated=true
else
  model_context_truncated=false
fi
if [ "$model_context_truncated" = "true" ]; then
  {
    printf '\n#### Context Completeness\n\n'
    printf -- '- Review context was truncated; manual review is required because Synclinator did not inspect the full context.\n'
  } >> "$tmpdir/review-manifest.md"
fi

{
  printf 'Repository: %s\n' "$REPO"
  printf 'Pull request: #%s\n' "$PR_NUMBER"
  printf 'Full pull request git range: %s..%s\n' "$REVIEW_BASE_SHA" "$HEAD_SHA"
  printf 'Current review git range: %s..%s\n' "$REVIEW_START_SHA" "$HEAD_SHA"
  printf 'Review mode: %s\n' "$review_mode"
  printf 'Full PR reviewable changed lines excluding tests and markdown: %s\n' "$changed_lines"
  printf 'Current review changed lines excluding tests and markdown: %s\n\n' "$review_changed_lines"
  printf 'Review manifest:\n'
  cat "$tmpdir/review-manifest.md"
  printf '\n\n'
  printf 'Previous Synclinator state:\n'
  jq . "$tmpdir/previous-state.json"
  printf '\n\n'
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

review_integrity="complete"
if [ "$reuse_previous_result" = "true" ]; then
  jq '.review_result' "$tmpdir/previous-state.json" > "$tmpdir/review-result.json"
elif [ -n "$REVIEW_RESULT_FILE" ]; then
  if ! jq . "$REVIEW_RESULT_FILE" > "$tmpdir/review-result.json"; then
    echo "Review result file does not contain valid JSON: $REVIEW_RESULT_FILE" >&2
    exit 2
  fi
else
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
      echo "Synclinator response did not contain valid review JSON; posting a manual-review result." >&2
      review_integrity="invalid_json"
      write_fallback_review_result \
        "Manual review required: Synclinator received a model response that did not contain valid review JSON." \
        > "$tmpdir/review-result.json"
    fi
  fi
fi

if ! jq -e 'type == "object"' "$tmpdir/review-result.json" >/dev/null; then
  echo "Synclinator response was valid JSON but not a review object; posting a manual-review result." >&2
  review_integrity="invalid_shape"
  write_fallback_review_result \
    "Manual review required: Synclinator received a model response that was valid JSON but not a review object." \
    > "$tmpdir/review-result.json"
fi

if ! jq '
  def source_object:
    if type == "object" then
      .
    else
      {
        score: 3,
        summary: "Manual review required: Synclinator received a model response that was valid JSON but not a review object.",
        critical: [],
        warning: [],
        suggestion: [],
        resolved_previous_finding_keys: []
      }
    end;

  def severity_array($key):
    (
      if has($key) then .[$key]
      elif ((.findings? | type) == "object") and (.findings | has($key)) then .findings[$key]
      else []
      end
    )
    | if type == "array" then . else [] end;

  def score_number:
    if (.score? | type) == "number" then
      .score
    elif (.score? | type) == "string" then
      .score as $score_text
      | if ($score_text | test("/")) then
          try (
            $score_text
            | capture("(?<numerator>-?[0-9]+(\\.[0-9]+)?)\\s*/\\s*(?<denominator>[0-9]+(\\.[0-9]+)?)") as $ratio
            | if (($ratio.denominator | tonumber) == 0) then
                null
              else
                (($ratio.numerator | tonumber) * 5 / ($ratio.denominator | tonumber))
              end
          ) catch null
        elif ($score_text | test("%")) then
          try (($score_text | capture("(?<score>-?[0-9]+(\\.[0-9]+)?)").score | tonumber) / 20) catch null
        else
          try ($score_text | capture("(?<score>-?[0-9]+(\\.[0-9]+)?)").score | tonumber) catch null
        end
    else
      null
    end;

  def normalized_score:
    score_number as $score
    | if $score == null then 3
      elif $score < 1 then 1
      elif $score > 5 then 5
      else $score
      end;

  def nonempty_string($value; $fallback):
    if ($value | type) == "string" and (($value | gsub("\\s"; "") | length) > 0) then
      $value
    elif ($value | type) == "number" or ($value | type) == "boolean" then
      ($value | tostring)
    else
      $fallback
    end;

  def normalized_confidence($value):
    ($value // "medium" | tostring | ascii_downcase) as $confidence
    | if (["high", "medium", "low"] | index($confidence)) then $confidence else "medium" end;

  def finding_object:
    if type == "object" then
      .
    elif type == "string" and ((gsub("\\s"; "") | length) > 0) then
      {
        title: .,
        impact: "The model returned this finding without structured impact details.",
        recommendation: "Review the affected change manually.",
        location: "unknown",
        evidence: .
      }
    else
      empty
    end;

  def validated_findings($items; $severity):
    $items
    | map(
        finding_object
        | (nonempty_string(.title // .summary // .issue; "Untitled finding")) as $title
        | (nonempty_string(.impact // .risk; "The model did not provide impact details.")) as $impact
        | (nonempty_string(.recommendation // .remediation // .fix; "Review and address this finding manually.")) as $recommendation
        | (nonempty_string(.location // .file // .path; "unknown")) as $location
        | (nonempty_string(.category; "Code Quality/Maintainability")) as $category
        | {
          state_key: (.state_key // ([$severity, $category, $location, $title] | join(" | ")) | tostring),
          title: $title,
          impact: $impact,
          recommendation: $recommendation,
          location: $location,
          category: $category,
          confidence: normalized_confidence(.confidence),
          blocking: ($severity == "critical"),
          evidence: (nonempty_string(.evidence; ""))
        }
      );

  source_object
  |
  {
    score: normalized_score,
    summary: (.summary // "" | tostring),
    critical: validated_findings(severity_array("critical"); "critical"),
    warning: validated_findings(severity_array("warning"); "warning"),
    suggestion: validated_findings(severity_array("suggestion"); "suggestion"),
    resolved_previous_finding_keys: (
      .resolved_previous_finding_keys // []
      | if type == "array" then map(tostring) else [] end
    )
  }
  | .suggestion += (.warning | map(select(.confidence == "low") | .blocking = false))
  | .warning |= map(select(.confidence != "low"))
  | if (.summary | gsub("\\s"; "") | length) == 0 then
      .summary = "Synclinator completed the review. See severity sections for findings."
    else
      .
    end
' "$tmpdir/review-result.json" > "$tmpdir/review-result-normalized.json"; then
  echo "Synclinator response did not match the expected review schema." >&2
  exit 1
fi
mv "$tmpdir/review-result-normalized.json" "$tmpdir/review-result.json"

if [ "$reuse_previous_result" != "true" ]; then
  if ! jq --slurpfile previous "$tmpdir/previous-open-findings.json" '
    def keyset($items):
      reduce ($items // [])[] as $key ({}; .[$key] = true);

    ($previous[0] // []) as $previous_findings
    | ((.resolved_previous_finding_keys // []) | keyset(.)) as $resolved_set
    | (((.critical // []) + (.warning // [])) | map(.state_key) | keyset(.)) as $present_set
    | (
        $previous_findings
        | map(
            select(
              (($resolved_set[.state_key] // false) | not)
              and (($present_set[.state_key] // false) | not)
            )
          )
      ) as $carry_forward
    | .critical += ($carry_forward | map(select(.severity == "critical") | del(.severity)))
    | .warning += ($carry_forward | map(select(.severity == "warning") | del(.severity)))
  ' "$tmpdir/review-result.json" > "$tmpdir/review-result-carried.json"; then
    echo "Synclinator could not merge previous review state into the current result." >&2
    exit 1
  fi
  mv "$tmpdir/review-result-carried.json" "$tmpdir/review-result.json"
fi

model_score="$(jq -r '.score' "$tmpdir/review-result.json")"
score="$model_score"
critical_count="$(jq '.critical | length' "$tmpdir/review-result.json")"
warning_count="$(jq '.warning | length' "$tmpdir/review-result.json")"
suggestion_count="$(jq '.suggestion | length' "$tmpdir/review-result.json")"
high_warning_count="$(jq '[.warning[]? | select(.confidence == "high")] | length' "$tmpdir/review-result.json")"

score_floor=1
if [ "$critical_count" -gt 0 ]; then
  score_floor=1
elif [ "$warning_count" -ge 3 ]; then
  score_floor=2
elif [ "$warning_count" -gt 0 ]; then
  score_floor=3
elif [ "$suggestion_count" -gt 0 ]; then
  score_floor=4
else
  score_floor=4
fi

score_ceiling=5
: > "$tmpdir/score-reasons.txt"
add_score_ceiling() {
  local ceiling="$1"
  local reason="$2"
  if [ "$ceiling" -lt "$score_ceiling" ]; then
    score_ceiling="$ceiling"
  fi
  printf '%s\n' "$reason" >> "$tmpdir/score-reasons.txt"
}

if [ "$critical_count" -gt 0 ]; then
  add_score_ceiling 1 "Critical findings are present."
fi
if [ "$full_possible_secret_count" -gt 0 ]; then
  add_score_ceiling 3 "Potential committed credential literals require manual inspection."
fi
if [ "$warning_count" -ge 3 ]; then
  add_score_ceiling 2 "Multiple Warning findings are present."
elif [ "$warning_count" -gt 0 ]; then
  add_score_ceiling 3 "Warning findings are present."
fi
if [ "$review_integrity" != "complete" ]; then
  add_score_ceiling 3 "The model response required fallback normalization."
fi
if [ "$changed_lines" -ge 500 ]; then
  add_score_ceiling 3 "The full PR exceeds the 500-line automatic approval limit."
fi
if [ "$full_elevated_risk_file_count" -gt 0 ] && [ "$full_test_file_count" -eq 0 ]; then
  add_score_ceiling 3 "Elevated-risk files changed without test files in the full PR."
fi
if [ "$model_context_truncated" = "true" ]; then
  add_score_ceiling 3 "The model review context was truncated."
fi

if awk "BEGIN { exit !($score < $score_floor) }"; then
  score="$score_floor"
fi
if awk "BEGIN { exit !($score > $score_ceiling) }"; then
  score="$score_ceiling"
fi

jq \
  --argjson score "$score" \
  --argjson model_score "$model_score" \
  --argjson score_floor "$score_floor" \
  --argjson score_ceiling "$score_ceiling" \
  --argjson high_warning_count "$high_warning_count" \
  --arg review_integrity "$review_integrity" \
  --argjson model_context_truncated "$model_context_truncated" \
  --argjson diff_truncated "$diff_truncated" \
  --argjson file_context_truncated "$file_context_truncated" \
  --argjson repository_context_truncated "$repository_context_truncated" \
  --argjson previous_comment_truncated "$previous_comment_truncated" \
  --rawfile score_reasons "$tmpdir/score-reasons.txt" \
  '
  .score = $score
  | .model_score = $model_score
  | .score_floor = $score_floor
  | .score_ceiling = $score_ceiling
  | .high_warning_count = $high_warning_count
  | .review_integrity = $review_integrity
  | .model_context_truncated = $model_context_truncated
  | .score_reasons = ($score_reasons | split("\n") | map(select(length > 0)))
  ' "$tmpdir/review-result.json" > "$tmpdir/review-result-scored.json"
mv "$tmpdir/review-result-scored.json" "$tmpdir/review-result.json"

while IFS= read -r finding_ref; do
  severity="$(jq -r '.severity' <<< "$finding_ref")"
  index="$(jq -r '.index' <<< "$finding_ref")"
  location="$(jq -r '.location' <<< "$finding_ref")"
  evidence="$(jq -r '.evidence' <<< "$finding_ref")"
  source_path="${location%:*}"
  snippet_path="$tmpdir/finding-snippet-${severity}-${index}.txt"
  if write_location_snippet "$location" "$evidence" "$snippet_path" && [ -s "$snippet_path" ]; then
    jq \
      --arg severity "$severity" \
      --argjson index "$index" \
      --rawfile code_snippet "$snippet_path" \
      --arg code_language "$(language_for_path "$source_path")" \
      '.[$severity][$index].code_snippet = $code_snippet | .[$severity][$index].code_language = $code_language' \
      "$tmpdir/review-result.json" > "$tmpdir/review-result-with-snippet.json"
    mv "$tmpdir/review-result-with-snippet.json" "$tmpdir/review-result.json"
  fi
done < <(
  jq -c '
    ["critical", "warning", "suggestion"][] as $severity
    | .[$severity]
    | to_entries[]
    | {
        severity: $severity,
        index: .key,
        location: (.value.location // ""),
        evidence: (.value.evidence // "")
      }
  ' "$tmpdir/review-result.json"
)

jq -r '
  def finding_word($count):
    if $count == 1 then "finding" else "findings" end;

  def severity_icon($label):
    if $label == "Critical" then "🚨"
    elif $label == "Warning" then "⚠️"
    elif $label == "Suggestion" then "💡"
    else ""
    end;

  def finding_block($label; $finding; $index):
    "#### \(severity_icon($label)) \($label) \($index + 1): \($finding.title) (`\($finding.location)`)\n\n"
    + (
      if (($finding.evidence // "") | length) == 0 then
        ""
      else
        "- **Evidence:** \($finding.evidence)\n"
      end
    )
    + (
      if (($finding.code_snippet // "") | length) == 0 then
        ""
      else
        "- **Impacted code:**\n\n"
        + "````\($finding.code_language // "python")\n"
        + ($finding.code_snippet | rtrimstr("\n"))
        + "\n````\n\n"
      end
    )
    + "- **Impact:** \($finding.impact)\n"
    + "- **Recommendation:** \($finding.recommendation)\n";

  def severity_section($label; $items; $empty; $open):
    "<details" + (if $open then " open" else "" end) + ">\n"
    + "<summary><strong>\(severity_icon($label)) \($label)</strong> (\($items | length) \(finding_word($items | length)))</summary>\n\n"
    + (
      if ($items | length) == 0 then
        $empty + "\n"
      else
        $items
        | to_entries
        | map(finding_block($label; .value; .key))
        | join("\n---\n\n")
      end
    )
    + "\n</details>\n";

  "### Summary\n\n" + (.summary | rtrimstr("\n")) + "\n\n"
  + "---\n\n"
  + "### Findings\n\n"
  + severity_section("Critical"; .critical; "No critical issues found."; true) + "\n"
  + "---\n\n"
  + severity_section("Warning"; .warning; "No warnings found."; true) + "\n"
  + "---\n\n"
  + severity_section("Suggestion"; .suggestion; "No suggestions."; false)
' "$tmpdir/review-result.json" > "$tmpdir/rendered-blocks.md"

auto_approved=false
if awk "BEGIN { exit !($score >= 4.0) }" \
  && [ "$changed_lines" -lt 500 ] \
  && [ "$critical_count" -eq 0 ] \
  && [ "$warning_count" -eq 0 ]; then
  auto_approved=true
fi
if [ "$critical_count" -gt 0 ]; then
  approval_decision="Blocked by Critical findings"
elif [ "$auto_approved" = "true" ]; then
  approval_decision="Auto-approved"
elif [ "$changed_lines" -ge 500 ]; then
  approval_decision="Manual approval required (500+ reviewable lines)"
else
  approval_decision="Manual approval required"
fi

jq -n \
  --arg repository "$REPO" \
  --arg pr_number "$PR_NUMBER" \
  --arg model "$MODEL" \
  --arg full_review_base_sha "$REVIEW_BASE_SHA" \
  --arg current_review_base_sha "$REVIEW_START_SHA" \
  --arg reviewed_head_sha "$HEAD_SHA" \
  --arg review_mode "$review_mode" \
  --argjson total_reviewable_changed_lines "$changed_lines" \
  --argjson current_reviewable_changed_lines "$review_changed_lines" \
  --argjson auto_approved "$auto_approved" \
  --arg approval_decision "$approval_decision" \
  --argjson model_score "$model_score" \
  --argjson score_floor "$score_floor" \
  --argjson score_ceiling "$score_ceiling" \
  --argjson high_warning_count "$high_warning_count" \
  --argjson full_elevated_risk_file_count "$full_elevated_risk_file_count" \
  --argjson full_test_file_count "$full_test_file_count" \
  --argjson full_possible_secret_count "$full_possible_secret_count" \
  --arg review_integrity "$review_integrity" \
  --argjson model_context_truncated "$model_context_truncated" \
  --argjson diff_truncated "$diff_truncated" \
  --argjson file_context_truncated "$file_context_truncated" \
  --argjson repository_context_truncated "$repository_context_truncated" \
  --argjson previous_comment_truncated "$previous_comment_truncated" \
  --rawfile score_reasons "$tmpdir/score-reasons.txt" \
  --slurpfile review_result "$tmpdir/review-result.json" \
  '
  ($review_result[0]) as $review
  | {
      schema_version: 1,
      repository: $repository,
      pr_number: $pr_number,
      model: $model,
      full_review_base_sha: $full_review_base_sha,
      current_review_base_sha: $current_review_base_sha,
      reviewed_head_sha: $reviewed_head_sha,
      review_mode: $review_mode,
      total_reviewable_changed_lines: $total_reviewable_changed_lines,
      current_reviewable_changed_lines: $current_reviewable_changed_lines,
      score: $review.score,
      model_score: $model_score,
      score_floor: $score_floor,
      score_ceiling: $score_ceiling,
      critical_count: ($review.critical | length),
      warning_count: ($review.warning | length),
      high_warning_count: $high_warning_count,
      suggestion_count: ($review.suggestion | length),
      auto_approved: $auto_approved,
      approval_decision: $approval_decision,
      full_elevated_risk_file_count: $full_elevated_risk_file_count,
      full_test_file_count: $full_test_file_count,
      full_possible_secret_count: $full_possible_secret_count,
      review_integrity: $review_integrity,
      model_context_truncated: $model_context_truncated,
      diff_truncated: $diff_truncated,
      file_context_truncated: $file_context_truncated,
      repository_context_truncated: $repository_context_truncated,
      previous_comment_truncated: $previous_comment_truncated,
      score_reasons: ($score_reasons | split("\n") | map(select(length > 0))),
      resolved_previous_finding_keys: ($review.resolved_previous_finding_keys // []),
      review_result: $review,
      open_findings: (
        (($review.critical // []) | map(. + {severity: "critical"}))
        + (($review.warning // []) | map(. + {severity: "warning"}))
      )
    }
  ' > "$tmpdir/next-state.json"
state_payload="$(base64 < "$tmpdir/next-state.json" | tr -d '\n')"

{
  printf '%s\n' "$MARKER"
  printf '%s%s%s\n' "$STATE_PREFIX" "$state_payload" "$STATE_SUFFIX"
  printf '## Synclinator Review\n\n'
  printf '| Field | Result |\n'
  printf '|---|---|\n'
  printf '| Score | `%.1f/5` - %s |\n' "$score" "$approval_decision"
  printf '| Findings | 🚨 Critical: `%s`; ⚠️ Warning: `%s`; 💡 Suggestion: `%s` |\n\n' \
    "$critical_count" "$warning_count" "$suggestion_count"
  printf '<details>\n'
  printf '<summary><strong>Review metadata</strong></summary>\n\n'
  printf '%s `%s`\n' '- **Repository:**' "$REPO"
  printf '%s `#%s`\n' '- **Pull request:**' "$PR_NUMBER"
  printf '%s `%s`\n' '- **Approval decision:**' "$approval_decision"
  printf '%s `%.1f/5`\n' '- **Model-proposed score:**' "$model_score"
  printf '%s `%s`\n' '- **Deterministic score floor:**' "$score_floor"
  printf '%s `%s`\n' '- **Deterministic score ceiling:**' "$score_ceiling"
  printf '%s `%s`\n' '- **Review mode:**' "$review_mode"
  printf '%s `%s`\n' '- **Review integrity:**' "$review_integrity"
  printf '%s `%s`\n' '- **Model context truncated:**' "$model_context_truncated"
  printf '%s `%s`\n' '- **Diff truncated:**' "$diff_truncated"
  printf '%s `%s`\n' '- **Changed-file context truncated:**' "$file_context_truncated"
  printf '%s `%s`\n' '- **Repository context truncated:**' "$repository_context_truncated"
  printf '%s `%s`\n' '- **Previous comment truncated:**' "$previous_comment_truncated"
  if [ -s "$tmpdir/score-reasons.txt" ]; then
    printf '%s\n' '- **Deterministic score reasons:**'
    sed 's/^/  - /' "$tmpdir/score-reasons.txt"
  fi
  printf '%s\n' '- **Ranges:**'
  printf '%s `%s..%s`\n' '  - Full PR:' "$REVIEW_BASE_SHA" "$HEAD_SHA"
  printf '%s `%s..%s`\n' '  - Current review:' "$REVIEW_START_SHA" "$HEAD_SHA"
  printf '%s\n' '- **Line counts:**'
  printf '%s `%s`\n' '  - Full PR reviewable lines:' "$changed_lines"
  printf '%s `%s`\n' '  - Current review lines:' "$review_changed_lines"
  printf '%s\n\n' '  - Tests and markdown excluded: `true`'
  printf '%s\n\n' '---'
  cat "$tmpdir/review-manifest.md"
  printf '\n\n'
  printf '</details>\n\n'
  cat "$tmpdir/rendered-blocks.md"
} > "$tmpdir/comment.md"

if [ "$DRY_RUN" = "true" ]; then
  final_comment_id="${comment_id:-dry-run}"
  if [ -n "$DRY_RUN_OUTPUT" ]; then
    cp "$tmpdir/comment.md" "$DRY_RUN_OUTPUT"
  else
    cat "$tmpdir/comment.md"
  fi
elif [ -n "$comment_id" ]; then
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

if [ "$DRY_RUN" != "true" ]; then
  final_comment_id="$(jq -r '.id' "$tmpdir/comment-response.json")"
fi

if [ "$auto_approved" = "true" ] && [ "$DRY_RUN" != "true" ]; then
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
    printf 'suggestion_count=%s\n' "$suggestion_count"
    printf 'score=%.1f\n' "$score"
    printf 'model_score=%.1f\n' "$model_score"
    printf 'approval_decision=%s\n' "$approval_decision"
    printf 'reviewable_changed_lines=%s\n' "$changed_lines"
    printf 'current_review_changed_lines=%s\n' "$review_changed_lines"
    printf 'review_mode=%s\n' "$review_mode"
  } >> "$GITHUB_OUTPUT"
fi

if [ "$critical_count" -gt 0 ]; then
  echo "Synclinator found Critical issues; failing the workflow to block merge." >&2
  exit 1
fi

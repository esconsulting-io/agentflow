#!/usr/bin/env bash
# Run stack-* registered suites on several disposable stacks at once (the Bugspray dispatch, stack-e2e.yml).
#
#   scripts/run_stack_suites.sh <stack-suite-id>...
#
# One stack serves the suites in sequence; the suites share tenant-wide state (settings, budgets, the dev user's
# stream capacity), so they must not run concurrently against one stack. Instead this boots E2E_STACKS stacks
# (default 3) side by side, each with its own tenant database, Redis database, ports, object storage and state
# directory (tests/stack_e2e/.stack-<n>), splits the suites across them by measured duration, and runs each
# stack's share in sequence. Every suite still writes test-reports/<suite-id>/pytest-junit.xml through
# scripts/run_registered_suite.sh, so the Bugspray result is read exactly as before.
#
# Environment: what scripts/stack_e2e.sh and scripts/run_registered_suite.sh need (E2E_POSTGRES_URL, E2E_APP_DIR,
# SUITE_APP_DIR, ...). E2E_REDIS_URL names the Redis server; each stack takes its own database number on it,
# avoiding 0 and 1 (the other registered suites) and 3 (test_platform's throwaway API). In GitHub Actions the step
# summary gets each stack's boot and totals, and GITHUB_ENV gets E2E_APP_COMMIT. Exits non-zero if any suite failed
# or any stack failed to boot; every stack is torn down either way.
set -uo pipefail

HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUITE_DIR="$HARNESS_DIR/tests/stack_e2e"
suites=("$@")
if ((${#suites[@]} == 0)); then
  echo "usage: $0 <stack-suite-id>..." >&2
  exit 2
fi
stacks="${E2E_STACKS:-3}"
((stacks > ${#suites[@]})) && stacks=${#suites[@]}
redis_server="${E2E_REDIS_URL:-redis://127.0.0.1:6379/2}"
redis_server="${redis_server%/*}"
redis_databases=(2 4 5 6 7 8 9 10)
if ((stacks > ${#redis_databases[@]})); then
  echo "E2E_STACKS may be at most ${#redis_databases[@]}" >&2
  exit 2
fi
SECONDS=0
runs_dir="$SUITE_DIR/.stack-runs"
mkdir -p "$runs_dir"

weight() { # measured seconds per suite on one stack (Bugspray runs, December 2026); a new suite counts 20
  case "$1" in
    stack-knowledge) echo 80 ;;
    stack-control) echo 66 ;;
    stack-platform) echo 37 ;;
    stack-chat) echo 22 ;;
    stack-background) echo 16 ;;
    stack-files | stack-conversations) echo 13 ;;
    stack-agent-config) echo 11 ;;
    stack-settings) echo 8 ;;
    stack-tools) echo 7 ;;
    *) echo 20 ;;
  esac
}

# Longest suite first onto the least-loaded stack.
declare -a load groups
for ((i = 0; i < stacks; i++)); do load[i]=0; groups[i]=""; done
while read -r _ suite; do
  best=0
  for ((i = 1; i < stacks; i++)); do ((load[i] < load[best])) && best=$i; done
  load[best]=$((load[best] + $(weight "$suite")))
  groups[best]="${groups[best]} $suite"
done < <(for suite in "${suites[@]}"; do echo "$(weight "$suite") $suite"; done | sort -rn)

# Several stacks share one public site address (each fake internet listens on its own port there).
alias_added=""
if [[ -z "${E2E_PUBLIC_SITE_HOST:-}" && "$(uname)" == Linux ]] && sudo -n true 2>/dev/null; then
  export E2E_PUBLIC_SITE_HOST=11.22.33.44
  sudo -n ip addr add "$E2E_PUBLIC_SITE_HOST/32" dev lo && alias_added=$E2E_PUBLIC_SITE_HOST
fi

# A fresh CI checkout has no bytecode, and stacks booting together would each compile the same modules at once
# (three cold boots took 118s against 37s warm). Compile the app and harness checkouts and their environments once,
# in parallel, first (about 8s).
for dir in $(printf '%s\n' "${E2E_APP_DIR:-$HARNESS_DIR}" "$HARNESS_DIR" | sort -u); do
  (cd "$dir" && uv run --no-sync python -m compileall -q -j "${PREFLIGHT_CPUS:-0}" -x '(^|/)(\.git|node_modules|tests/stack_e2e/\.stack[^/]*)(/|$)' .) \
    >"$runs_dir/compile.log" 2>&1 || echo "[stack-suites] bytecode warm-up incomplete in $dir (see $runs_dir/compile.log); booting anyway"
done
echo "[stack-suites] bytecode compiled after ${SECONDS}s"

state_dir() { echo "$SUITE_DIR/.stack-$1"; }
stack() { # <n> <stack_e2e.sh args...>
  local n=$1
  shift
  E2E_STATE_DIR="$(state_dir "$n")" E2E_REDIS_URL="$redis_server/${redis_databases[n]}" "$HARNESS_DIR/scripts/stack_e2e.sh" "$@"
}
teardown() {
  for ((i = 0; i < stacks; i++)); do stack "$i" down >>"$runs_dir/down-$i.log" 2>&1 || cat "$runs_dir/down-$i.log" >&2; done
  [[ -z "$alias_added" ]] || sudo -n ip addr del "$alias_added/32" dev lo || true
}
trap teardown EXIT

# Boot every stack at once, a moment apart so their heaviest boot steps do not line up.
declare -a boot_pids
for ((i = 0; i < stacks; i++)); do
  ((i == 0)) || sleep 2
  stack "$i" up >"$runs_dir/boot-$i.log" 2>&1 &
  boot_pids[i]=$!
done
declare -a booted
for ((i = 0; i < stacks; i++)); do
  if wait "${boot_pids[i]}"; then booted[i]=1; else booted[i]=0; fi
done
echo "[stack-suites] $stacks stacks booted after ${SECONDS}s"

# Each stack runs its share in sequence; the stacks run side by side.
declare -a run_pids
for ((i = 0; i < stacks; i++)); do
  (
    for suite in ${groups[i]}; do
      if ((booted[i])); then
        start=$SECONDS
        E2E_STATE_DIR="$(state_dir "$i")" "$HARNESS_DIR/scripts/run_registered_suite.sh" "$suite" >"$runs_dir/$suite.log" 2>&1
        echo "$? $((SECONDS - start))" >"$runs_dir/$suite.status"
      else
        echo "Stack $i did not boot; see its boot log." >"$runs_dir/$suite.log"
        echo "1 0" >"$runs_dir/$suite.status"
      fi
    done
  ) &
  run_pids[i]=$!
done
for pid in "${run_pids[@]}"; do wait "$pid"; done
echo "[stack-suites] all suites finished after ${SECONDS}s"

status=0
for ((i = 0; i < stacks; i++)); do
  echo "::group::stack $i boot (${groups[i]# })"
  cat "$runs_dir/boot-$i.log"
  echo "::endgroup::"
  ((booted[i])) || { echo "::error::Stack $i failed to boot; its suites (${groups[i]# }) count as failed."; status=1; }
done
for suite in "${suites[@]}"; do
  read -r code seconds <"$runs_dir/$suite.status"
  echo "::group::$suite (${seconds}s)"
  cat "$runs_dir/$suite.log"
  echo "::endgroup::"
  ((code == 0)) || status=1
done

for ((i = 0; i < stacks; i++)); do
  [[ -z "${GITHUB_STEP_SUMMARY:-}" ]] || python3 "$HARNESS_DIR/scripts/stack_e2e_summary.py" "$(state_dir "$i")" >>"$GITHUB_STEP_SUMMARY" || true
done
[[ -z "${GITHUB_ENV:-}" ]] || grep -h '^E2E_APP_COMMIT=' "$(state_dir 0)/env" >>"$GITHUB_ENV" 2>/dev/null || true
exit "$status"

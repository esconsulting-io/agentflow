#!/bin/bash
# Eval loop: run -> judge -> report -> auto-PR on KEEP
#
# Usage: ./scripts/eval/eval_loop.sh <tag> [description]
# Exit:  0 = KEEP, 1 = DISCARD
#
# Requires: agentflow server running, scored_baseline.tsv exists

set -euo pipefail

TAG="${1:-experiment}"
DESC="${2:-$(git log -1 --format='%s' 2>/dev/null || echo "$TAG")}"
DATASET="core_workflows"
ARTIFACT_DIR="tmp/evals"
MODEL="${EVAL_MODEL:-}"
RESULTS="$ARTIFACT_DIR/results_${TAG}.tsv"
SCORED="$ARTIFACT_DIR/scored_${TAG}.tsv"
BASELINE="$ARTIFACT_DIR/scored_baseline.tsv"
COMBINED="$ARTIFACT_DIR/combined_${TAG}.tsv"
HISTORY="$ARTIFACT_DIR/history.tsv"
COMMIT=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")

mkdir -p "$ARTIFACT_DIR"
if [ ! -f "$BASELINE" ]; then
    echo "ERROR: Baseline not found at $BASELINE"
    echo "Run ./scripts/eval/eval_baseline.sh first"
    exit 1
fi

# Clean prior run artifacts for this tag
rm -f "$RESULTS" "${RESULTS%.tsv}.log" "$SCORED" "$COMBINED"

echo "=== Eval Loop: $TAG ($DESC) ==="
echo ""

# Step 1: Run eval against live server
echo "--- Step 1: Run ---"
RUN_ARGS=(--dataset "$DATASET" --tag "$TAG" --output "$RESULTS")
if [ -n "$MODEL" ]; then
  RUN_ARGS+=(--model "$MODEL")
fi
python3 -m scripts.eval.run "${RUN_ARGS[@]}"
RUN_EXIT=$?
if [ $RUN_EXIT -ne 0 ]; then
    echo "DISCARD — run failed (exit $RUN_EXIT)"
    exit 1
fi
echo ""

# Step 2: Judge responses
echo "--- Step 2: Judge ---"
python3 -m scripts.eval.judge --dataset "$DATASET" --results "$RESULTS" --output "$SCORED"
JUDGE_EXIT=$?
if [ $JUDGE_EXIT -ne 0 ]; then
    echo "DISCARD — judge failed (exit $JUDGE_EXIT)"
    exit 1
fi
echo ""

# Step 3: Merge baseline + experiment for comparison
head -1 "$BASELINE" > "$COMBINED"
tail -n+2 "$BASELINE" >> "$COMBINED"
tail -n+2 "$SCORED" >> "$COMBINED"

# Step 4: Report + verdict + history
echo "--- Step 3: Report ---"
REPORT_OUTPUT=$(python3 -m scripts.eval.report --results "$COMBINED" --compare baseline "$TAG" --history "$HISTORY" --commit "$COMMIT" --description "$DESC" 2>&1)
VERDICT=$?
echo "$REPORT_OUTPUT"

# Step 5: Cleanup temp files
rm -f "$RESULTS" "${RESULTS%.tsv}.log" "$SCORED" "$COMBINED"

# Step 6: On KEEP, push + open draft PR
if [ $VERDICT -eq 0 ]; then
    echo ""
    echo "--- Auto-PR ---"
    BRANCH=$(git branch --show-current 2>/dev/null || echo "")

    if [ -n "$BRANCH" ]; then
        git push -u origin "$BRANCH" 2>/dev/null || true

        EXISTING_PR=$(gh pr view "$BRANCH" --json number --jq '.number' 2>/dev/null || echo "")
        if [ -z "$EXISTING_PR" ]; then
            PR_BODY=$(cat <<EOF
## Experiment: $DESC

$REPORT_OUTPUT

### Experiment History
\`\`\`
$(cat "$HISTORY" 2>/dev/null || echo "No history yet")
\`\`\`
EOF
)
            gh pr create --draft \
                --title "eval: $DESC" \
                --body "$PR_BODY" 2>/dev/null || echo "PR creation skipped (gh not configured or branch already has PR)"
        else
            echo "PR #$EXISTING_PR already exists for $BRANCH — new commits pushed"
        fi
    fi
fi

exit $VERDICT

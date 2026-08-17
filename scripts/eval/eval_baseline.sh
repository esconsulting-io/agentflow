#!/bin/bash
# Capture the baseline that all experiments compare against.
# Run once at the start of an eval session.
#
# Usage: ./scripts/eval/eval_baseline.sh

set -euo pipefail

DATASET="core_workflows"
ARTIFACT_DIR="tmp/evals"
MODEL="${EVAL_MODEL:-}"
RESULTS="$ARTIFACT_DIR/results_baseline.tsv"
SCORED="$ARTIFACT_DIR/scored_baseline.tsv"
HISTORY="$ARTIFACT_DIR/history.tsv"
COMMIT=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")

mkdir -p "$ARTIFACT_DIR"
rm -f "$RESULTS" "${RESULTS%.tsv}.log" "$SCORED"

echo "=== Capturing Baseline ==="
echo ""

echo "--- Step 1: Run ---"
RUN_ARGS=(--dataset "$DATASET" --tag baseline --output "$RESULTS")
if [ -n "$MODEL" ]; then
  RUN_ARGS+=(--model "$MODEL")
fi
python3 -m scripts.eval.run "${RUN_ARGS[@]}"
echo ""

echo "--- Step 2: Judge ---"
python3 -m scripts.eval.judge --dataset "$DATASET" --results "$RESULTS" --output "$SCORED"
echo ""

echo "--- Step 3: Report ---"
python3 -m scripts.eval.report --results "$SCORED" --history "$HISTORY" --commit "$COMMIT" --description "initial baseline"
echo ""

echo "Baseline saved to $SCORED"
echo "Ready to run experiments with: ./scripts/eval/eval_loop.sh <tag>"

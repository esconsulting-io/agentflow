#!/bin/bash
# Capture the baseline that all experiments compare against.
# Run once at the start of an eval session.
#
# Usage: ./scripts/eval/eval_baseline.sh

set -euo pipefail

DATASET="eval_datasets/core_workflows.json"
RESULTS="eval_datasets/results_baseline.tsv"
SCORED="eval_datasets/scored_baseline.tsv"
HISTORY="eval_datasets/history.tsv"
COMMIT=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")

if [ ! -f "$DATASET" ]; then
    echo "ERROR: Dataset not found at $DATASET"
    exit 1
fi

rm -f "$RESULTS" "${RESULTS%.tsv}.log" "$SCORED"

echo "=== Capturing Baseline ==="
echo ""

echo "--- Step 1: Run ---"
python3 -m scripts.eval.run --dataset "$DATASET" --tag baseline --output "$RESULTS"
echo ""

echo "--- Step 2: Judge ---"
python3 -m scripts.eval.judge --dataset "$DATASET" --results "$RESULTS" --output "$SCORED"
echo ""

echo "--- Step 3: Report ---"
python3 -m scripts.eval.report --results "$SCORED" --history "$HISTORY" --commit "$COMMIT" --description "initial baseline"
echo ""

echo "Baseline saved to $SCORED"
echo "Ready to run experiments with: ./scripts/eval/eval_loop.sh <tag>"

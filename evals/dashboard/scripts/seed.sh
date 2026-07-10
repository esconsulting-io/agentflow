#!/usr/bin/env bash
# Seed the D1 database with eval datasets from the AgentFlow repo root.
# Usage: ./scripts/seed.sh [local|remote]
#
# Requires: wrangler CLI authenticated, D1 database created.
# Run `wrangler d1 create agentflow-evals-db` first if needed.

set -euo pipefail

MODE="${1:-local}"
DASHBOARD_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENTFLOW_DIR="${AGENTFLOW_DIR:-$(cd "$DASHBOARD_ROOT/../.." && pwd)}"
API_BASE="${API_BASE:-http://localhost:8787/api}"

echo "=== Seeding from $AGENTFLOW_DIR (mode: $MODE) ==="

if [ "$MODE" = "local" ]; then
  # Seed via D1 directly using wrangler
  echo "Applying schema..."
  npx wrangler d1 execute agentflow-evals-db --local --file=schema.sql

  echo "Schema applied. Start dev server and import via API:"
  echo "  npm run dev:worker"
  echo "  Then POST to /api/import"
  exit 0
fi

# Seed via API (requires running server)
for dataset in meta_benchmark core_workflows; do
  file="$AGENTFLOW_DIR/eval_datasets/${dataset}.json"
  if [ ! -f "$file" ]; then
    echo "  SKIP: $file not found"
    continue
  fi

  name=$(echo "$dataset" | tr '_' ' ' | sed 's/\b\(.\)/\u\1/g')
  echo "  Importing $dataset ($file)..."

  # Build the import payload
  payload=$(python3 -c "
import json, sys
with open('$file') as f:
    scenarios = json.load(f)
print(json.dumps({
    'dataset_id': '$dataset',
    'dataset_name': '$name',
    'scenarios': scenarios
}))
")

  curl -s -X POST "$API_BASE/import" \
    -H "Content-Type: application/json" \
    ${EVALS_API_TOKEN:+-H "Authorization: Bearer $EVALS_API_TOKEN"} \
    ${CF_ACCESS_CLIENT_ID:+-H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID"} \
    ${CF_ACCESS_CLIENT_SECRET:+-H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET"} \
    -d "$payload" | python3 -m json.tool

  echo ""
done

echo "=== Done ==="

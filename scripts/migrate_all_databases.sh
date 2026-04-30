#!/usr/bin/env bash
# Backward-compatible wrapper for the canonical tenant-aware migration runner.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

echo "scripts/migrate_all_databases.sh delegates to scripts/migrate_tenants.py."

if [ -n "${PYTHON_BIN:-}" ]; then
    read -r -a PYTHON_CMD <<< "$PYTHON_BIN"
    exec "${PYTHON_CMD[@]}" scripts/migrate_tenants.py
elif command -v uv >/dev/null 2>&1; then
    exec uv run --locked python scripts/migrate_tenants.py
elif [ -x ".venv/bin/python" ]; then
    exec .venv/bin/python scripts/migrate_tenants.py
elif [ -x "venv/bin/python" ]; then
    exec venv/bin/python scripts/migrate_tenants.py
else
    exec python scripts/migrate_tenants.py
fi

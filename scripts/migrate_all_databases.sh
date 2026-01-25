#!/bin/bash
# =============================================================================
# Multi-Tenant Database Migration Script
# Runs migrations on the main database and all tenant databases
# =============================================================================

set -e

# Configuration from environment
AURORA_ENDPOINT="${AURORA_ENDPOINT:-localhost}"
AURORA_USERNAME="${AURORA_USERNAME:-postgres}"
AURORA_PASSWORD="${AURORA_PASSWORD:-postgres}"
AURORA_PORT="${AURORA_PORT:-5432}"
MAIN_DATABASE="${POSTGRES_DB:-agentflow}"
TENANT_DATABASES="${TENANT_DATABASES:-syncly}"

echo "=============================================="
echo "AgentFlow Multi-Tenant Database Migration"
echo "=============================================="
echo "Host: $AURORA_ENDPOINT:$AURORA_PORT"
echo "Main DB: $MAIN_DATABASE"
echo "Tenant DBs: $TENANT_DATABASES"
echo "=============================================="

# Function to run migrations on a database
run_migration() {
    local db_name=$1
    echo ""
    echo ">>> Migrating database: $db_name"
    
    export DATABASE_URL="postgresql://${AURORA_USERNAME}:${AURORA_PASSWORD}@${AURORA_ENDPOINT}:${AURORA_PORT}/${db_name}"
    
    python scripts/db_migrate.py
    
    if [ $? -eq 0 ]; then
        echo ">>> SUCCESS: $db_name migrated"
    else
        echo ">>> WARNING: Migration failed for $db_name"
        return 1
    fi
}

# Track failures
failures=0

# Run migrations on main database
echo ""
echo "=== Migrating Main Database ==="
run_migration "$MAIN_DATABASE" || ((failures++))

# Run migrations on tenant databases
echo ""
echo "=== Migrating Tenant Databases ==="
for tenant in $TENANT_DATABASES; do
    run_migration "$tenant" || ((failures++))
done

# Summary
echo ""
echo "=============================================="
if [ $failures -eq 0 ]; then
    echo "All migrations completed successfully!"
    exit 0
else
    echo "WARNING: $failures migration(s) failed"
    exit 1
fi

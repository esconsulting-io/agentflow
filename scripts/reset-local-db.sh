#!/bin/bash
# =============================================================================
# Reset Local Database Script for AgentFlow
# Drops and recreates the database for a clean slate
# =============================================================================

set -e

echo "========================================="
echo "Reset Local Database for AgentFlow"
echo "========================================="

# Configuration variables (can be overridden via environment)
DB_NAME="${DB_NAME:-agentflow_${USER}}"
DB_USER="${DB_USER:-postgres}"
DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"

echo ""
echo "⚠️  WARNING: This will DELETE ALL DATA in the database!"
echo ""
echo "Database: $DB_NAME"
echo "Host: $DB_HOST:$DB_PORT"
echo ""

# Non-interactive mode (useful for automation): set AUTO_CONFIRM=yes
if [[ "${AUTO_CONFIRM:-}" != "yes" ]]; then
    read -p "Are you sure you want to continue? (type 'yes' to confirm): " -r
    echo
    if [[ ! $REPLY == "yes" ]]; then
        echo "❌ Operation cancelled"
        exit 0
    fi
else
    echo "AUTO_CONFIRM=yes: proceeding without prompt"
fi

echo ""
echo "Step 1: Dropping database '$DB_NAME'..."
psql -h $DB_HOST -p $DB_PORT -U $DB_USER -c "DROP DATABASE IF EXISTS $DB_NAME;" || {
    echo "❌ Failed to drop database"
    echo "   Make sure no connections are open to the database"
    exit 1
}
echo "✅ Database dropped"

echo ""
echo "Step 2: Running setup script..."
./scripts/local-postgres-setup.sh || {
    echo "❌ Setup failed"
    exit 1
}

echo ""
echo "========================================="
echo "✅ Database Reset Complete!"
echo "========================================="

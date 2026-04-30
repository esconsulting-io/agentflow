#!/bin/bash
# =============================================================================
# Create Tenant Databases Script
# This script creates tenant databases for multi-tenant architecture
# Runs during PostgreSQL container initialization
# =============================================================================

set -e

# Tenant databases to create (comma or whitespace separated)
# Preferred env var: TENANT_NAMES
# Legacy compatibility: TENANT_DATABASES
TENANT_NAMES="${TENANT_NAMES:-${TENANT_DATABASES:-}}"

echo "=== Creating tenant databases ==="

if [ -z "$TENANT_NAMES" ]; then
    echo "No tenant database list provided (set TENANT_NAMES or TENANT_DATABASES). Skipping tenant DB creation."
    exit 0
fi

TENANT_NAMES_NORMALIZED="$(printf '%s' "$TENANT_NAMES" | tr ',' ' ')"

for tenant in $TENANT_NAMES_NORMALIZED; do
    if [[ ! "$tenant" =~ ^[a-z0-9][a-z0-9_-]{0,62}$ ]]; then
        echo "Invalid tenant database name: $tenant"
        exit 1
    fi

    echo "Creating database: $tenant"
    
    # Check if database exists, create if not
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
        SELECT 'CREATE DATABASE "$tenant"'
        WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '$tenant')\gexec
EOSQL
    
    # Enable extensions on tenant database
    echo "Enabling extensions on: $tenant"
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$tenant" <<-EOSQL
        CREATE EXTENSION IF NOT EXISTS vector;
        CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
        CREATE EXTENSION IF NOT EXISTS pg_trgm;
EOSQL
    
    echo "Database $tenant ready"
done

echo "=== Tenant database creation complete ==="

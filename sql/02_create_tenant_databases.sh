#!/bin/bash
# =============================================================================
# Create Tenant Databases Script
# This script creates tenant databases for multi-tenant architecture
# Runs during PostgreSQL container initialization
# =============================================================================

set -e

# Default tenant databases to create (space-separated)
# Override with TENANT_DATABASES env var: "tenant1 tenant2 tenant3"
TENANT_DATABASES="${TENANT_DATABASES:-syncly}"

echo "=== Creating tenant databases ==="

for tenant in $TENANT_DATABASES; do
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

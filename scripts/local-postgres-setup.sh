#!/bin/bash
# =============================================================================
# Local PostgreSQL Setup Script for AgentFlow
# Sets up PostgreSQL with PGVector extension for local development
# =============================================================================

set -e

echo "========================================="
echo "Local PostgreSQL Setup for AgentFlow"
echo "========================================="

# Configuration variables (can be overridden via environment)
# Default database name includes username for multi-developer isolation
# Override with DB_NAME=agentflow to use shared database
DB_NAME="${DB_NAME:-agentflow_${USER}}"
DB_USER="${DB_USER:-postgres}"
DB_PASSWORD="${DB_PASSWORD:-postgres}"
DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"

echo ""
echo "Database Configuration:"
echo "  Database: $DB_NAME"
echo "  User: $DB_USER"
echo "  Host: $DB_HOST"
echo "  Port: $DB_PORT"
echo ""

# Step 1: Check if PostgreSQL is installed
echo "Step 1: Checking PostgreSQL installation..."
if ! command -v psql &> /dev/null; then
    echo "❌ PostgreSQL is not installed."
    echo ""
    echo "Please install PostgreSQL:"
    echo "  macOS:  brew install postgresql@15 pgvector"
    echo "  Linux:  sudo apt-get install postgresql-15 postgresql-15-pgvector"
    echo "  Docker: docker-compose --profile database up -d"
    exit 1
fi
echo "✅ PostgreSQL is installed"

# Step 2: Check if PostgreSQL is running
echo ""
echo "Step 2: Checking if PostgreSQL is running..."
if ! pg_isready -h $DB_HOST -p $DB_PORT &> /dev/null; then
    echo "❌ PostgreSQL is not running."
    echo ""
    echo "Please start PostgreSQL:"
    echo "  macOS:  brew services start postgresql@15"
    echo "  Linux:  sudo systemctl start postgresql"
    echo "  Docker: docker-compose --profile database up -d"
    exit 1
fi
echo "✅ PostgreSQL is running"

# Step 3: Create database if it doesn't exist
echo ""
echo "Step 3: Creating database '$DB_NAME'..."
# Try to create database (ignore error if it already exists)
psql -h $DB_HOST -p $DB_PORT -U $DB_USER -tc "SELECT 1 FROM pg_database WHERE datname = '$DB_NAME'" | grep -q 1 || \
psql -h $DB_HOST -p $DB_PORT -U $DB_USER -c "CREATE DATABASE $DB_NAME;" || echo "Database may already exist, continuing..."
echo "✅ Database '$DB_NAME' exists"

# Step 4: Enable PGVector extension
echo ""
echo "Step 4: Enabling PGVector extension..."
psql -h $DB_HOST -p $DB_PORT -U $DB_USER -d $DB_NAME -c "CREATE EXTENSION IF NOT EXISTS vector;" || {
    echo "❌ Failed to enable PGVector extension"
    echo ""
    echo "Please install pgvector:"
    echo "  macOS:  brew install pgvector"
    echo "  Linux:  sudo apt-get install postgresql-15-pgvector"
    exit 1
}
echo "✅ PGVector extension enabled"

# Step 5: Set DATABASE_URL in .env if not already set
echo ""
echo "Step 5: Configuring environment variables..."
DATABASE_URL="postgresql://$DB_USER:$DB_PASSWORD@$DB_HOST:$DB_PORT/$DB_NAME"
ENV_FILE=".env"

if [ -f "$ENV_FILE" ]; then
    # Check if DATABASE_URL already exists
    if grep -q "^DATABASE_URL=" "$ENV_FILE"; then
        # Check if it's commented out
        if grep -q "^#.*DATABASE_URL=" "$ENV_FILE"; then
            # Uncomment and update
            sed -i.bak "s|^#.*DATABASE_URL=.*|DATABASE_URL=$DATABASE_URL|" "$ENV_FILE"
            echo "✅ Updated DATABASE_URL in $ENV_FILE"
        else
            echo "⚠️  DATABASE_URL already exists in $ENV_FILE"
            echo "   Current value:"
            grep "^DATABASE_URL=" "$ENV_FILE"
            echo ""
            if [[ "${AUTO_CONFIRM:-}" == "yes" ]]; then
                sed -i.bak "s|^DATABASE_URL=.*|DATABASE_URL=$DATABASE_URL|" "$ENV_FILE"
                echo "AUTO_CONFIRM=yes: Updated DATABASE_URL in $ENV_FILE"
            else
                read -p "   Replace with new value? (y/N): " -n 1 -r
                echo
                if [[ $REPLY =~ ^[Yy]$ ]]; then
                    sed -i.bak "s|^DATABASE_URL=.*|DATABASE_URL=$DATABASE_URL|" "$ENV_FILE"
                    echo "✅ Updated DATABASE_URL in $ENV_FILE"
                else
                    echo "⚠️  Keeping existing DATABASE_URL"
                fi
            fi
        fi
    else
        # Add DATABASE_URL
        echo "" >> "$ENV_FILE"
        echo "# Database configuration (added by local-postgres-setup.sh)" >> "$ENV_FILE"
        echo "DATABASE_URL=$DATABASE_URL" >> "$ENV_FILE"
        echo "✅ Added DATABASE_URL to $ENV_FILE"
    fi
else
    echo "❌ $ENV_FILE not found"
    echo "   Creating from .env.sample..."
    if [ -f ".env.sample" ]; then
        cp .env.sample "$ENV_FILE"
        echo "" >> "$ENV_FILE"
        echo "# Database configuration (added by local-postgres-setup.sh)" >> "$ENV_FILE"
        echo "DATABASE_URL=$DATABASE_URL" >> "$ENV_FILE"
        echo "✅ Created $ENV_FILE with DATABASE_URL"
    else
        echo "❌ .env.sample not found. Please create .env manually with:"
        echo "   DATABASE_URL=$DATABASE_URL"
        exit 1
    fi
fi

# Step 6: Run migrations
echo ""
echo "Step 6: Running database migrations..."
if [ ! -f "agentflow_core/scripts/db_migrate.py" ]; then
    echo "❌ Migration script not found: agentflow_core/scripts/db_migrate.py"
    exit 1
fi

# Resolve Python interpreter from the uv-managed environment when available.
if command -v uv &> /dev/null; then
    PYTHON_CMD=(uv run --locked python)
elif [ -x ".venv/bin/python" ]; then
    PYTHON_CMD=(".venv/bin/python")
elif [ -x "venv/bin/python" ]; then
    PYTHON_CMD=("venv/bin/python")
else
    PYTHON_CMD=("python")
fi
echo "   Using Python interpreter: ${PYTHON_CMD[*]}"

# Set DATABASE_URL for this script execution
export DATABASE_URL="$DATABASE_URL"

# Run migrations
"${PYTHON_CMD[@]}" agentflow_core/scripts/db_migrate.py || {
    echo "❌ Database migration failed"
    echo "   Please check the error messages above"
    exit 1
}
echo "✅ Database migrations completed"

# Step 7: Verify setup
echo ""
echo "Step 7: Verifying database setup..."
"${PYTHON_CMD[@]}" agentflow_core/scripts/check_database.py || {
    echo "❌ Database verification failed"
    echo "   Please check the error messages above"
    exit 1
}

echo ""
echo "========================================="
echo "✅ Local PostgreSQL Setup Complete!"
echo "========================================="
echo ""
echo "Database Details:"
echo "  Connection String: $DATABASE_URL"
echo "  Database: $DB_NAME"
echo "  Host: $DB_HOST:$DB_PORT"
echo ""
echo "Next Steps:"
echo "  1. Start the application:"
echo "     uv run python -m uvicorn agentflow_core.main:app --reload"
echo ""
echo "  2. Access the API:"
echo "     http://localhost:8000/docs"
echo ""
echo "  3. Check health:"
echo "     curl http://localhost:8000/health"
echo ""
echo "Useful Commands:"
echo "  - Reset database: bash scripts/reset-local-db.sh"
echo "  - Database shell: psql $DATABASE_URL"
echo "  - Check status:   uv run python agentflow_core/scripts/check_database.py"
echo ""

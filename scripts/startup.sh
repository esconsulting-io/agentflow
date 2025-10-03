#!/bin/bash
# Startup script for AgentFlow on Fly.io
# Handles database migrations gracefully and starts the application

set -e

echo "Starting AgentFlow..."

# Check if DATABASE_URL is set
if [ -n "$DATABASE_URL" ]; then
    echo "Database configured, attempting migration..."

    # Try to run migrations, but don't fail if they error
    python scripts/migrate.py || {
        echo "Warning: Database migration failed or skipped"
        echo "The application will start anyway, but database features may not work properly"
        echo "To run migrations manually later, use: fly ssh console -a agentflow -C 'python scripts/migrate.py'"
    }
else
    echo "No DATABASE_URL configured, skipping database migrations"
fi

# Start the application
echo "Starting FastAPI server..."
exec python -m uvicorn main:app \
    --host 0.0.0.0 \
    --port ${PORT:-8000} \
    --workers 1 \
    --loop uvloop \
    --log-level ${LOG_LEVEL:-info}

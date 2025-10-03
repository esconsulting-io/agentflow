#!/bin/bash
# =============================================================================
# Fly.io PostgreSQL Setup Script for AgentFlow
# Sets up PostgreSQL with PGVector extension for production use
# =============================================================================

set -e

echo "========================================="
echo "Fly.io PostgreSQL Setup for AgentFlow"
echo "========================================="

# Configuration variables
DB_APP_NAME="${DB_APP_NAME:-agentflow-db}"
DB_REGION="${DB_REGION:-iad}"  # Change to your preferred region
DB_SIZE="${DB_SIZE:-shared-cpu-1x}"  # Options: shared-cpu-1x, dedicated-cpu-1x, etc.
DB_MEMORY="${DB_MEMORY:-256}"  # Memory in MB
DB_VOLUME_SIZE="${DB_VOLUME_SIZE:-10}"  # Volume size in GB

echo ""
echo "Database Configuration:"
echo "  App Name: $DB_APP_NAME"
echo "  Region: $DB_REGION"
echo "  Size: $DB_SIZE"
echo "  Memory: ${DB_MEMORY}MB"
echo "  Volume: ${DB_VOLUME_SIZE}GB"
echo ""

# Check if fly CLI is installed
if ! command -v fly &> /dev/null; then
    echo "Error: fly CLI is not installed. Please install it from https://fly.io/docs/hands-on/install-flyctl/"
    exit 1
fi

# Check if user is authenticated
if ! fly auth whoami &> /dev/null; then
    echo "Error: You are not authenticated with fly.io. Please run 'fly auth login' first."
    exit 1
fi

# Step 1: Create PostgreSQL cluster
echo "Creating PostgreSQL cluster..."
fly postgres create \
    --name "$DB_APP_NAME" \
    --region "$DB_REGION" \
    --vm-size "$DB_SIZE" \
    --volume-size "$DB_VOLUME_SIZE" \
    --initial-cluster-size 1 \
    --postgres-version 15

echo ""
echo "Waiting for database to be ready..."
sleep 10

# Step 2: Get connection details
echo "Getting database connection details..."
CONNECTION_URL=$(fly postgres connect -a "$DB_APP_NAME" --command "echo 'DATABASE_URL'" | grep postgres://)

if [ -z "$CONNECTION_URL" ]; then
    echo "Error: Could not retrieve database connection URL"
    exit 1
fi

# Step 3: Attach database to main app
echo ""
echo "Attaching database to main application..."
echo "Run this command after creating your main app:"
echo "  fly postgres attach $DB_APP_NAME -a agentflow"

# Step 4: Create initialization script for PGVector
cat > init_pgvector.sql << 'EOF'
-- Enable PGVector extension
CREATE EXTENSION IF NOT EXISTS vector;

-- Create schema for AgentFlow
CREATE SCHEMA IF NOT EXISTS agentflow;

-- Create embeddings table for knowledge base
CREATE TABLE IF NOT EXISTS agentflow.embeddings (
    id SERIAL PRIMARY KEY,
    document_id VARCHAR(255) NOT NULL,
    chunk_id VARCHAR(255) NOT NULL,
    content TEXT NOT NULL,
    embedding vector(1536),  -- OpenAI embeddings dimension
    metadata JSONB,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Create index for vector similarity search
CREATE INDEX IF NOT EXISTS embeddings_vector_idx
ON agentflow.embeddings
USING ivfflat (embedding vector_cosine_ops)
WITH (lists = 100);

-- Create index for metadata filtering
CREATE INDEX IF NOT EXISTS embeddings_metadata_idx
ON agentflow.embeddings
USING gin (metadata);

-- Create index for document_id for quick lookups
CREATE INDEX IF NOT EXISTS embeddings_document_idx
ON agentflow.embeddings (document_id);

-- Create table for document storage
CREATE TABLE IF NOT EXISTS agentflow.documents (
    id VARCHAR(255) PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    content TEXT,
    file_path VARCHAR(500),
    file_type VARCHAR(50),
    metadata JSONB,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Create table for agent configurations
CREATE TABLE IF NOT EXISTS agentflow.agent_configs (
    id SERIAL PRIMARY KEY,
    agent_name VARCHAR(100) UNIQUE NOT NULL,
    config JSONB NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Create table for agent execution logs
CREATE TABLE IF NOT EXISTS agentflow.execution_logs (
    id SERIAL PRIMARY KEY,
    agent_id VARCHAR(255) NOT NULL,
    session_id VARCHAR(255),
    event_type VARCHAR(50),
    payload JSONB,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Create index for execution logs queries
CREATE INDEX IF NOT EXISTS execution_logs_agent_idx
ON agentflow.execution_logs (agent_id, created_at DESC);

CREATE INDEX IF NOT EXISTS execution_logs_session_idx
ON agentflow.execution_logs (session_id, created_at DESC);

-- Grant permissions
GRANT ALL PRIVILEGES ON SCHEMA agentflow TO CURRENT_USER;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA agentflow TO CURRENT_USER;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA agentflow TO CURRENT_USER;

-- Function to update updated_at timestamp
CREATE OR REPLACE FUNCTION agentflow.update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Create triggers for updated_at
CREATE TRIGGER update_embeddings_updated_at
    BEFORE UPDATE ON agentflow.embeddings
    FOR EACH ROW
    EXECUTE FUNCTION agentflow.update_updated_at_column();

CREATE TRIGGER update_documents_updated_at
    BEFORE UPDATE ON agentflow.documents
    FOR EACH ROW
    EXECUTE FUNCTION agentflow.update_updated_at_column();

CREATE TRIGGER update_agent_configs_updated_at
    BEFORE UPDATE ON agentflow.agent_configs
    FOR EACH ROW
    EXECUTE FUNCTION agentflow.update_updated_at_column();
EOF

echo ""
echo "PGVector initialization script created: init_pgvector.sql"

# Step 5: Instructions for manual setup
echo ""
echo "========================================="
echo "Next Steps:"
echo "========================================="
echo ""
echo "1. Connect to your database and run the initialization script:"
echo "   fly postgres connect -a $DB_APP_NAME"
echo "   \\i init_pgvector.sql"
echo ""
echo "2. Create your main application (if not already created):"
echo "   fly launch --name agentflow"
echo ""
echo "3. Attach the database to your application:"
echo "   fly postgres attach $DB_APP_NAME -a agentflow"
echo ""
echo "4. Set additional environment variables:"
echo "   fly secrets set -a agentflow \\"
echo "     OPENAI_API_KEY=your_openai_key \\"
echo "     SALESFORCE_USERNAME=your_salesforce_username \\"
echo "     SALESFORCE_PASSWORD=your_salesforce_password \\"
echo "     SALESFORCE_SECURITY_TOKEN=your_security_token"
echo ""
echo "5. Deploy your application:"
echo "   fly deploy -a agentflow"
echo ""
echo "========================================="
echo "Database Connection Details:"
echo "========================================="
echo ""
echo "Your database will be available at:"
echo "  Internal URL: $DB_APP_NAME.internal:5432"
echo ""
echo "The DATABASE_URL will be automatically set when you attach the database."
echo ""
echo "To manually connect from your local machine:"
echo "  fly proxy 5432 -a $DB_APP_NAME"
echo "  Then connect to: localhost:5432"
echo ""
echo "========================================="

# Save configuration for reference
cat > fly-db-config.env << EOF
# Fly.io Database Configuration
DB_APP_NAME=$DB_APP_NAME
DB_REGION=$DB_REGION
DB_SIZE=$DB_SIZE
DB_MEMORY=$DB_MEMORY
DB_VOLUME_SIZE=$DB_VOLUME_SIZE

# Connection instructions
# 1. Proxy: fly proxy 5432 -a $DB_APP_NAME
# 2. Connect: psql -h localhost -p 5432 -U postgres
# 3. Or use: fly postgres connect -a $DB_APP_NAME
EOF

echo "Configuration saved to: fly-db-config.env"
echo ""
echo "Setup script completed successfully!"
